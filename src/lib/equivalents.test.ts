import { describe, expect, it } from 'vitest';
import type { V3Instance } from '../types';
import { findEquivalents, isBurstable, isLegacyOrSpecialised, matchLabel, sideBySidePicks } from './equivalents';

const vm = (provider: string, instanceType: string, vCPU: number, memoryGiB: number, price: number, over: Partial<V3Instance> = {}): V3Instance =>
  ({ provider, instanceType, vCPU, memoryGiB, priceUSD_hourly: price, architecture: 'x86_64', family: '', regions: [], ...over } as V3Instance);

describe('findEquivalents', () => {
  const src = vm('aws', 'm7i.large', 2, 8, 0.1);

  it('matches the instance being viewed, not its family', () => {
    const all = [src, vm('gcp', 'e2-standard-2', 2, 8, 0.067), vm('gcp', 'e2-standard-8', 8, 32, 0.27)];
    expect(findEquivalents(src, all).map((e) => e.instance.instanceType)).toEqual(['e2-standard-2']);
  });

  it('prefers the same architecture and CPU class', () => {
    const graviton = vm('aws', 'c7g.xlarge', 4, 8, 0.145, { architecture: 'arm64' });
    const all = [graviton, vm('azure', 'Standard_F4s_v2', 4, 8, 0.17), vm('azure', 'Standard_D4pls_v5', 4, 8, 0.13, { architecture: 'arm64' })];
    expect(findEquivalents(graviton, all)[0].instance.instanceType).toBe('Standard_D4pls_v5');
  });

  it('skips dedicated servers, guessed specs, other OSes, GPUs and other tenancies', () => {
    const all = [
      vm('ovh', '24sk40', 2, 8, 0.02, { type: 'dedicated-server' }),
      vm('azure', 'Standard_X2', 2, 8, 0.01, { specsSource: 'inferred' }),
      vm('gcp', 'win', 2, 8, 0.01, { operatingSystem: 'Windows' }),
      vm('gcp', 'gpu', 2, 8, 0.01, { gpu: { count: 1, type: 'NVIDIA L4', memoryGiB: 24 } }),
      vm('oci', 'ded', 2, 8, 0.01, { tenancy: 'dedicated' }),
    ];
    expect(findEquivalents(src, all)).toEqual([]);
  });

  it('a current size beats a legacy or confidential one at the same specs', () => {
    const all = [vm('azure', 'Standard_DC2as_v5', 2, 8, 0.05), vm('azure', 'Standard_D2s_v5', 2, 8, 0.096)];
    expect(findEquivalents(src, all)[0].instance.instanceType).toBe('Standard_D2s_v5');
  });

  it('drops matches that are too far apart', () => {
    expect(findEquivalents(src, [vm('gcp', 'big', 16, 64, 0.5)])).toEqual([]);
  });

  it('labels the match', () => {
    const [e] = findEquivalents(src, [vm('aws', 'x', 2, 8, 0.1), vm('linode', 'g6-standard-2', 2, 4, 0.036)]);
    expect(matchLabel(e)).toBe('Approximate, burstable');
  });
});

describe('classification helpers', () => {
  it('isBurstable', () => {
    expect(isBurstable({ provider: 'aws', instanceType: 't4g.nano' })).toBe(true);
    expect(isBurstable({ provider: 'azure', instanceType: 'Standard_B2pts_v2' })).toBe(true);
    expect(isBurstable({ provider: 'gcp', instanceType: 'e2-medium' })).toBe(true);
    expect(isBurstable({ provider: 'gcp', instanceType: 'e2-standard-2' })).toBe(false);
  });
  it('isLegacyOrSpecialised', () => {
    expect(isLegacyOrSpecialised({ provider: 'aws', instanceType: 'm4.large' })).toBe(true);
    expect(isLegacyOrSpecialised({ provider: 'aws', instanceType: 'm7i.large' })).toBe(false);
    expect(isLegacyOrSpecialised({ provider: 'oci', instanceType: 'VM.DenseIO.E4.Flex.1OCPU.8GB' })).toBe(true);
    expect(isLegacyOrSpecialised({ provider: 'azure', instanceType: 'Standard_D2s_v5' })).toBe(false);
  });
});

describe('sideBySidePicks', () => {
  it('puts hyperscalers first among equally close matches', () => {
    const src = vm('aws', 'm7i.large', 2, 8, 0.1);
    const eqs = findEquivalents(src, [
      vm('ovh', 'vps', 2, 8, 0.02), vm('kamatera', 'A2', 2, 8, 0.03), vm('gcp', 'e2-standard-2', 2, 8, 0.067),
      vm('azure', 'Standard_D2s_v5', 2, 8, 0.096), vm('hetzner', 'cx23', 2, 4, 0.01),
    ]);
    expect(sideBySidePicks(eqs, 3).map((e) => e.instance.provider)).toEqual(['gcp', 'azure', 'ovh']);
  });
});

import { describe, expect, it } from 'vitest';
import type { V3Instance } from '../types';
import { hasRegionFile, pickRegionalPrice, regionPriceKey, regionSlug } from './region-prices';

const inst = (over: Partial<V3Instance> = {}): V3Instance => ({
  provider: 'aws', instanceType: 'm5.large', priceUSD_hourly: 0.096, regions: ['us-east-1', 'eu-west-2', 'sa-east-1'],
  ...over,
} as V3Instance);

describe('region price helpers', () => {
  it('slugs and keys match the aggregator', () => {
    expect(regionSlug('Japan, JP')).toBe('japan--jp');
    expect(regionSlug('US-EAST-VA')).toBe('us-east-va');
    expect(regionPriceKey(inst())).toBe('m5.large|Linux|shared');
    expect(regionPriceKey(inst({ operatingSystem: 'Windows', tenancy: 'dedicated' }))).toBe('m5.large|Windows|dedicated');
  });

  it('knows which regions have files', () => {
    expect(hasRegionFile({ regionPrices: true, regions: ['a'] }, 'a')).toBe(true);
    expect(hasRegionFile({ regionPrices: true, regions: ['a'] }, 'b')).toBe(false);
    expect(hasRegionFile({ regionPrices: ['b'], regions: ['a', 'b'] }, 'a')).toBe(false);
    expect(hasRegionFile({ regions: ['a'] }, 'a')).toBe(false);
  });

  it('picks the cheapest selected region the instance is offered in', () => {
    const files: Record<string, Record<string, number>> = {
      'aws:eu-west-2': { 'm5.large|Linux|shared': 0.111 },
      'aws:sa-east-1': { 'm5.large|Linux|shared': 0.153 },
    };
    const fileFor = (p: string, r: string) => files[`${p}:${r}`];
    expect(pickRegionalPrice(inst(), ['eu-west-2', 'sa-east-1'], fileFor)).toEqual({ region: 'eu-west-2', hourly: 0.111 });
    expect(pickRegionalPrice(inst(), ['ap-south-1'], fileFor)).toBeNull();
  });

  it('falls back to the headline price for flat-priced providers or missing entries', () => {
    expect(pickRegionalPrice(inst(), ['us-east-1'], () => undefined)).toEqual({ region: 'us-east-1', hourly: 0.096 });
    expect(pickRegionalPrice(inst(), ['eu-west-2'], () => ({}))).toEqual({ region: 'eu-west-2', hourly: 0.096 });
  });
});

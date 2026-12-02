import { describe, expect, it } from 'vitest';
import { regionKind } from './regions';

describe('regionKind', () => {
  it.each([
    ['aws', 'us-gov-west-1', 'gov'],
    ['aws', 'eusc-de-east-1', 'sovereign'],
    ['aws', 'cn-northwest-1', 'china'],
    ['azure', 'usgovvirginia', 'gov'],
    ['azure', 'chinanorth3', 'china'],
    ['oci', 'eu-frankfurt-2', 'sovereign'],
    ['oci', 'eu-madrid-2', 'sovereign'],
  ])('%s %s → %s', (provider, region, kind) => {
    expect(regionKind(provider, region)).toBe(kind);
  });

  it.each([
    ['aws', 'us-east-1'],
    ['azure', 'eastus'],
    ['oci', 'eu-frankfurt-1'],
    ['vultr', 'us-gov-west-1'], // patterns are per provider
  ])('%s %s is a normal region', (provider, region) => {
    expect(regionKind(provider, region)).toBeNull();
  });
});

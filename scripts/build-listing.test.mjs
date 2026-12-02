import { mkdirSync, mkdtempSync, writeFileSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';
import { describe, expect, it } from 'vitest';
import { buildListing } from './build-listing.mjs';

function fixture() {
  const dir = mkdtempSync(join(tmpdir(), 'listing-'));
  mkdirSync(join(dir, 'families', 'aws'), { recursive: true });
  writeFileSync(join(dir, 'index.json'), JSON.stringify({ lastUpdated: '2026-12-02', providers: [{ id: 'aws' }, { id: 'gcp' }] }));
  writeFileSync(join(dir, 'families', 'aws', 'm7i.json'), JSON.stringify([
    {
      provider: 'aws', instanceType: 'm7i.large', family: 'm7i', architecture: 'x86_64', vCPU: 2, memoryGiB: 8,
      operatingSystem: 'Linux', tenancy: 'shared', priceUSD_hourly: 0.1008, priceUSD_monthly: 73.6, gpu: null,
      spotPriceUSD_hourly: 0.0421,
      generation: 'current', source: 'aws_pricing_api', lastUpdated: '2026-12-02',
      regions: ['us-east-1', 'eu-west-1'],
      commitments: [
        { term: '1yr', payment: 'no-upfront', product: 'reserved', effectiveHourlyUSD: 0.07, savingsVsOnDemandPct: 30 },
        { term: '1yr', payment: 'all-upfront', product: 'reserved', effectiveHourlyUSD: 0.065, savingsVsOnDemandPct: 35 },
        { term: '3yr', payment: 'no-upfront', product: 'savings-plan', effectiveHourlyUSD: 0.05, savingsVsOnDemandPct: 50 },
      ],
    },
    { provider: 'aws', instanceType: 'm7i.xlarge', family: 'm7i', vCPU: 4, memoryGiB: 16, priceUSD_hourly: 0.2, regions: ['eu-west-1'] },
  ]));
  return dir;
}

describe('buildListing', () => {
  const listing = buildListing(fixture());
  const aws = listing.providers.aws;

  it('stores regions once per provider and references them by index', () => {
    expect(aws.regions).toEqual(['us-east-1', 'eu-west-1']);
    expect(aws.instances.map((i) => i.r)).toEqual([[0, 1], [1]]);
  });

  it('keeps only table fields and drops nulls/noise', () => {
    const row = aws.instances[0];
    expect(row).not.toHaveProperty('gpu');
    expect(row).not.toHaveProperty('source');
    expect(row).not.toHaveProperty('generation');
    expect(row.priceUSD_hourly).toBe(0.1008);
  });

  it('reduces commitments to the best rate and saving per term', () => {
    expect(aws.instances[0].commitments).toEqual([
      { term: '1yr', effectiveHourlyUSD: 0.065, savingsVsOnDemandPct: 35 },
      { term: '3yr', effectiveHourlyUSD: 0.05, savingsVsOnDemandPct: 50 },
    ]);
    expect(aws.instances[1]).not.toHaveProperty('commitments');
  });

  it('carries the spot price only when the record has one', () => {
    expect(aws.instances[0].spotPriceUSD_hourly).toBe(0.0421);
    expect(aws.instances[1]).not.toHaveProperty('spotPriceUSD_hourly');
  });

  it('skips providers without family data', () => {
    expect(listing.providers).not.toHaveProperty('gcp');
  });
});

import { describe, expect, it } from 'vitest';
import type { V3Instance } from '../types';
import { formatAsOf, hasSpotFile, headlineSpot, isPricingTerm, pickRegionalSpot, spotSavingPct } from './spot';

const inst = (over: Partial<V3Instance> = {}): V3Instance => ({
  provider: 'aws', instanceType: 'm5.large', priceUSD_hourly: 0.096, spotPriceUSD_hourly: 0.0434,
  regions: ['us-east-1', 'eu-west-2', 'sa-east-1'],
  ...over,
} as V3Instance);

describe('spot helpers', () => {
  it('recognises pricing terms', () => {
    expect(isPricingTerm('spot')).toBe(true);
    expect(isPricingTerm('1yr')).toBe(true);
    expect(isPricingTerm('5yr')).toBe(false);
    expect(isPricingTerm(null)).toBe(false);
  });

  it('computes the saving vs on-demand', () => {
    expect(spotSavingPct(0.0434, 0.096)).toBe(55);
    expect(spotSavingPct(0.1, 0.1)).toBe(0);
    expect(spotSavingPct(undefined, 0.096)).toBeNull();
    expect(spotSavingPct(0.04, 0)).toBeNull();
  });

  it('uses the headline spot price', () => {
    expect(headlineSpot(inst())).toEqual({ hourly: 0.0434, onDemand: 0.096 });
    expect(headlineSpot(inst({ spotPriceUSD_hourly: undefined }))).toBeNull();
  });

  it('knows which regions have spot files', () => {
    expect(hasSpotFile({ spotRegionPrices: ['us-east-1'] }, 'us-east-1')).toBe(true);
    expect(hasSpotFile({ spotRegionPrices: ['us-east-1'] }, 'eu-west-2')).toBe(false);
    expect(hasSpotFile({ spotRegionPrices: true, regions: ['us-east-1'] }, 'us-east-1')).toBe(true);
    expect(hasSpotFile({ spotRegionPrices: true, regions: ['us-east-1'] }, 'eu-west-2')).toBe(false);
    expect(hasSpotFile({}, 'us-east-1')).toBe(false);
    expect(hasSpotFile(undefined, 'us-east-1')).toBe(false);
  });

  it('picks the cheapest selected region with spot capacity, compared with that region on-demand', () => {
    const spot: Record<string, Record<string, number>> = {
      'aws:eu-west-2': { 'm5.large|Linux|shared': 0.05 },
      'aws:sa-east-1': { 'm5.large|Linux|shared': 0.07 },
      'aws:us-east-1': {},
    };
    const od: Record<string, Record<string, number>> = { 'aws:eu-west-2': { 'm5.large|Linux|shared': 0.111 } };
    const spotFor = (p: string, r: string) => spot[`${p}:${r}`];
    const odFor = (p: string, r: string) => od[`${p}:${r}`];
    expect(pickRegionalSpot(inst(), ['eu-west-2', 'sa-east-1'], true, spotFor, odFor))
      .toEqual({ region: 'eu-west-2', hourly: 0.05, onDemand: 0.111 });
    // sa-east-1 has no on-demand file entry: headline on-demand is the fallback.
    expect(pickRegionalSpot(inst(), ['sa-east-1'], true, spotFor, odFor))
      .toEqual({ region: 'sa-east-1', hourly: 0.07, onDemand: 0.096 });
    // A region file without this instance means no spot there (no headline fallback).
    expect(pickRegionalSpot(inst(), ['us-east-1'], true, spotFor, odFor)).toBeNull();
    expect(pickRegionalSpot(inst(), ['ap-south-1'], true, spotFor, odFor)).toBeNull();
  });

  it('uses the headline spot price for providers without spot region files', () => {
    const none = () => undefined;
    expect(pickRegionalSpot(inst({ provider: 'vast' }), ['ap-south-1', 'eu-west-2'], false, none, none))
      .toEqual({ region: 'eu-west-2', hourly: 0.0434, onDemand: 0.096 });
    expect(pickRegionalSpot(inst({ provider: 'vast' }), ['ap-south-1'], false, none, none)).toBeNull();
    expect(pickRegionalSpot(inst({ spotPriceUSD_hourly: undefined }), ['eu-west-2'], false, none, none)).toBeNull();
  });

  it('formats the as-of date', () => {
    expect(formatAsOf('2026-12-02T19:49:45.713513+00:00')).toBe('Dec 2, 2026');
    expect(formatAsOf(undefined)).toBeNull();
    expect(formatAsOf('nope')).toBeNull();
  });
});

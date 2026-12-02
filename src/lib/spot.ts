/**
 * Spot (interruptible) prices.
 *
 * Records with a spot price carry spotPriceUSD_hourly: the spot price in the
 * same region as the headline on-demand price (AWS us-east-1 etc., Azure
 * eastus), so the saving is like-for-like. Providers with per-region spot
 * prices also publish data/regions-spot/{provider}/{region}.json, the same
 * "<type>|<os>|<tenancy>" → $/hr layout as the on-demand region files
 * (lib/region-prices), listed in index.json as spotRegionPrices.
 */
import type { V3Instance, V3ProviderEntry } from '../types/index';
import { regionPriceKey, type RegionPriceFile } from './region-prices';

export type PricingTerm = 'on-demand' | '1yr' | '3yr' | 'spot';

export const PRICING_TERMS: readonly PricingTerm[] = ['on-demand', '1yr', '3yr', 'spot'];

export function isPricingTerm(v: unknown): v is PricingTerm {
  return typeof v === 'string' && (PRICING_TERMS as readonly string[]).includes(v);
}

export interface SpotPick {
  /** Region the spot price is for; absent for the headline price. */
  region?: string;
  hourly: number;
  /** On-demand $/hr in the same region, for the saving. */
  onDemand: number;
}

/** % saved by spot vs on-demand, rounded; null when either price is missing. */
export function spotSavingPct(spot: number | undefined | null, onDemand: number | undefined | null): number | null {
  if (!(spot != null && spot > 0) || !(onDemand != null && onDemand > 0)) return null;
  return Math.round((1 - spot / onDemand) * 100);
}

/** Headline spot price (primary region), or null when the instance has none. */
export function headlineSpot(inst: Pick<V3Instance, 'spotPriceUSD_hourly' | 'priceUSD_hourly'>): SpotPick | null {
  const spot = inst.spotPriceUSD_hourly;
  if (!(spot != null && spot > 0)) return null;
  return { hourly: spot, onDemand: inst.priceUSD_hourly };
}

/** Whether the provider publishes a spot price file for this region. */
export function hasSpotFile(entry: Partial<Pick<V3ProviderEntry, 'spotRegionPrices' | 'regions'>> | undefined, region: string): boolean {
  const sp = entry?.spotRegionPrices;
  if (!sp) return false;
  if (sp === true) return (entry?.regions ?? []).includes(region);
  return sp.includes(region);
}

/**
 * Cheapest spot price across the selected regions the instance is offered in.
 *
 * Providers with spot region files (`hasFiles`): only regions whose file lists
 * this instance count — no file entry means no spot capacity there, never the
 * headline price. The saving compares with the on-demand price of the same
 * region (`odFileFor`, falling back to the headline on-demand price).
 * Providers without spot files charge one spot price everywhere: the headline.
 */
export function pickRegionalSpot(
  inst: V3Instance,
  selected: readonly string[],
  hasFiles: boolean,
  spotFileFor: (provider: string, region: string) => RegionPriceFile | undefined,
  odFileFor: (provider: string, region: string) => RegionPriceFile | undefined,
): SpotPick | null {
  const offered = inst.regions ?? [];
  if (!hasFiles) {
    const head = headlineSpot(inst);
    const region = selected.find((r) => offered.includes(r));
    return head && region ? { ...head, region } : null;
  }
  const key = regionPriceKey(inst);
  let best: SpotPick | null = null;
  for (const region of selected) {
    if (!offered.includes(region)) continue;
    const spot = spotFileFor(inst.provider, region)?.[key];
    if (!(spot != null && spot > 0)) continue;
    if (!best || spot < best.hourly) {
      best = { region, hourly: spot, onDemand: odFileFor(inst.provider, region)?.[key] ?? inst.priceUSD_hourly };
    }
  }
  return best;
}

/** "Dec 2, 2026" from an ISO timestamp (UTC date), or null. */
export function formatAsOf(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const d = new Date(iso);
  if (isNaN(d.getTime())) return null;
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
}

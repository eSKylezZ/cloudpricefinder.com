/**
 * Per-region on-demand prices.
 *
 * Family files carry one headline price per instance (the provider's primary
 * region). Providers that price regions differently also publish
 * data/regions/{provider}/{region}.json = { "<type>|<os>|<tenancy>": hourlyUSD },
 * written by aggregate.write_region_prices. Providers without those files
 * charge the same everywhere, so their headline price applies in every
 * region they list.
 */
import type { V3Instance, V3ProviderEntry } from '../types/index';

export type RegionPriceFile = Record<string, number>;

export interface RegionalPick {
  region: string;
  hourly: number;
}

/** Same slug rule as aggregate.safe_id. */
export function regionSlug(region: string): string {
  return region.replace(/[^a-zA-Z0-9._-]/g, '-').toLowerCase().replace(/^-+|-+$/g, '');
}

/** Same key as aggregate.region_price_key. */
export function regionPriceKey(inst: Pick<V3Instance, 'instanceType' | 'operatingSystem' | 'tenancy'>): string {
  return `${inst.instanceType}|${inst.operatingSystem || 'Linux'}|${inst.tenancy || 'shared'}`;
}

/** Whether the provider publishes a price file for this region. */
export function hasRegionFile(entry: Pick<V3ProviderEntry, 'regionPrices' | 'regions'> | undefined, region: string): boolean {
  const rp = entry?.regionPrices;
  if (!rp) return false;
  if (rp === true) return (entry?.regions ?? []).includes(region);
  return rp.includes(region);
}

/**
 * Cheapest on-demand price for an instance across the selected regions it is
 * offered in, or null when it isn't offered in any of them.
 *
 * `fileFor` returns the loaded price file for (provider, region), or undefined
 * when the provider has no file there (flat pricing → headline price). A file
 * that lacks this instance also falls back to the headline price.
 */
export function pickRegionalPrice(
  inst: V3Instance,
  selected: readonly string[],
  fileFor: (provider: string, region: string) => RegionPriceFile | undefined,
): RegionalPick | null {
  const offered = inst.regions ?? [];
  const key = regionPriceKey(inst);
  let best: RegionalPick | null = null;
  for (const region of selected) {
    if (!offered.includes(region)) continue;
    const price = fileFor(inst.provider, region)?.[key] ?? inst.priceUSD_hourly;
    if (!(price > 0)) continue;
    if (!best || price < best.hourly) best = { region, hourly: price };
  }
  return best;
}

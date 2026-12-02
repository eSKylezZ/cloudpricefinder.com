/**
 * Data loading utilities for CloudPriceFinder v3 frontend.
 *
 * v3 lazy-loading strategy:
 *  - loadIndex()              fetch /data/index.json once; cached
 *  - loadFamily(prov, fam)    fetch /data/families/{prov}/{fam}.json; cached per URL
 *  - loadInstance(prov, id)   fetch /data/instances/{prov}/{id}.json; cached per URL
 *
 * All functions use relative paths so Cloudflare Pages serves them as static files.
 * In-memory cache prevents duplicate network requests within the same page session.
 *
 * Build-time usage: loadIndex() is also called from index.astro (server-side Node context)
 * using the same function — Astro's fetch() polyfill makes this work at build time when
 * the data files exist locally.
 */

import type { V3Index, V3FamilyFile, V3InstanceFile, V3Location } from '../types';
import { regionSlug, type RegionPriceFile } from './region-prices';

// ---------------------------------------------------------------------------
// In-memory cache keyed by URL string
// ---------------------------------------------------------------------------
const _cache = new Map<string, unknown>();

async function _fetchJSON<T>(url: string): Promise<T> {
  if (_cache.has(url)) {
    return _cache.get(url) as T;
  }
  const res = await fetch(url);
  if (!res.ok) {
    throw new Error(`Failed to fetch ${url}: ${res.status} ${res.statusText}`);
  }
  const data = (await res.json()) as T;
  _cache.set(url, data);
  return data;
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

/**
 * Load the top-level index produced by aggregate.py.
 * Contains provider list, family list per provider, region list, vCPU/RAM buckets,
 * commitment terms supported, lastUpdated, instance counts.
 */
export async function loadIndex(): Promise<V3Index> {
  return _fetchJSON<V3Index>('/data/index.json');
}

/** On-demand hourly prices for one provider region (see lib/region-prices). */
export async function loadRegionPrices(provider: string, region: string): Promise<RegionPriceFile> {
  return _fetchJSON<RegionPriceFile>(`/data/regions/${provider}/${regionSlug(region)}.json`);
}

/** Spot hourly prices for one provider region (see lib/spot). */
export async function loadSpotPrices(provider: string, region: string): Promise<RegionPriceFile> {
  return _fetchJSON<RegionPriceFile>(`/data/regions-spot/${provider}/${regionSlug(region)}.json`);
}

/** Metro areas and the regions each provider has there (empty if not built). */
export async function loadLocations(): Promise<Record<string, V3Location>> {
  try {
    return (await _fetchJSON<{ locations: Record<string, V3Location> }>('/data/locations.json')).locations;
  } catch {
    return {};
  }
}

/**
 * Load all instances in a provider+family combination.
 * Returns an array of instance objects, each with commitments[].
 */
export async function loadFamily(provider: string, family: string): Promise<V3FamilyFile> {
  return _fetchJSON<V3FamilyFile>(`/data/families/${provider}/${family}.json`);
}

/**
 * Load full detail for a single instance (includes per-region pricing breakdown).
 * Mirrors aggregate.py's slug logic: base slug + optional OS suffix + optional tenancy suffix.
 * e.g. mac2.metal + macOS + host → mac2.metal-macos-host.json
 */
export async function loadInstance(
  provider: string,
  instanceType: string,
  os?: string,
  tenancy?: string,
): Promise<V3InstanceFile> {
  const safe = (s: string) => s.toLowerCase().replace(/[^a-z0-9._-]/g, '-').replace(/^-+|-+$/g, '');
  const parts = [safe(instanceType)];
  if (os && os !== 'Linux') parts.push(safe(os));
  if (tenancy && tenancy !== 'shared') parts.push(safe(tenancy));
  const slug = parts.join('-');
  return _fetchJSON<V3InstanceFile>(`/data/instances/${provider}/${slug}.json`);
}

/** Shape of /data/listing.json (built by scripts/build-listing.mjs). */
interface ListingFile {
  schemaVersion: number;
  providers: Record<string, { regions: string[]; instances: Array<Record<string, unknown> & { r?: number[] }> }>;
}

/**
 * Load every compute instance for the main table from the compact listing
 * (one ~0.4 MB compressed request instead of every family file). Region
 * indices are expanded back to names. Throws if the listing is unavailable,
 * so callers can fall back to loadFamilies().
 */
export async function loadListing(): Promise<V3FamilyFile> {
  const listing = await _fetchJSON<ListingFile>('/data/listing.json');
  if (listing.schemaVersion !== 1) throw new Error(`Unsupported listing schema ${listing.schemaVersion}`);
  const out: Record<string, unknown>[] = [];
  for (const { regions, instances } of Object.values(listing.providers)) {
    for (const { r, ...rest } of instances) {
      out.push({ ...rest, regions: (r ?? []).map((i) => regions[i]) });
    }
  }
  return out as unknown as V3FamilyFile;
}

/**
 * Load multiple family files in parallel for a given provider.
 * Returns a flat array of all instances across all requested families.
 */
export async function loadFamilies(
  provider: string,
  families: string[]
): Promise<V3FamilyFile> {
  const results = await Promise.all(families.map((f) => loadFamily(provider, f)));
  return results.flat() as V3FamilyFile;
}

/**
 * Load a single instance file for a specific OS variant using deterministic slugs
 * produced by aggregate.py (e.g. t3.xlarge-windows.json, t3.xlarge-rhel.json).
 * Returns null if the file doesn't exist (non-Linux OS not available in this provider).
 */
const OS_SLUG_SUFFIX: Record<string, string> = {
  Linux:   '',
  Windows: '-windows',
  RHEL:    '-rhel',
};

export async function loadInstanceForOS(
  provider: string,
  instanceType: string,
  os: string,
): Promise<V3InstanceFile | null> {
  const base = instanceType.toLowerCase().replace(/[^a-z0-9._-]/g, '-').replace(/^-+|-+$/g, '');
  const suffix = OS_SLUG_SUFFIX[os] ?? `-${os.toLowerCase().replace(/[^a-z0-9._-]/g, '-').replace(/^-+|-+$/g, '')}`;
  try {
    return await _fetchJSON<V3InstanceFile>(`/data/instances/${provider}/${base}${suffix}.json`);
  } catch {
    return null;
  }
}

/**
 * Clear the in-memory cache. Useful in tests or when data is stale.
 */
export function clearCache(): void {
  _cache.clear();
}

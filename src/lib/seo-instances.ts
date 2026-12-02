import { existsSync, readFileSync, readdirSync } from 'fs';
import { join } from 'path';
import type { V3Index, V3Instance } from '../types/index';
import { PROVIDERS, PROVIDER_IDS } from './providers';

const DATA_DIR = join(process.cwd(), 'data');
const FAMILIES_DIR = join(DATA_DIR, 'families');

/**
 * Registry providers that actually have published data. Providers whose
 * fetcher needs a token that isn't configured yet (e.g. DigitalOcean,
 * UpCloud) stay in the registry but get no pages, links or counts until data
 * exists. Build-time only (reads data/ from disk).
 */
export const ACTIVE_PROVIDERS = PROVIDERS.filter((p) => {
  const dir = join(FAMILIES_DIR, p.id);
  return existsSync(dir) && readdirSync(dir).some((f) => f.endsWith('.json'));
});

/**
 * Build-time loader for the static SEO pages.
 *
 * Only the comparable baseline is returned: Linux (or unspecified OS),
 * shared tenancy, cloud servers with a price. That matches the main table's
 * default filters, so a landing page never ranks a Windows/dedicated variant
 * or a licence-only line as "cheapest".
 */
export function loadProviderInstances(dataId: string): V3Instance[] {
  const dir = join(FAMILIES_DIR, dataId);
  if (!existsSync(dir)) return [];

  const instances: V3Instance[] = [];
  for (const file of readdirSync(dir).sort()) {
    if (!file.endsWith('.json')) continue;
    const arr = JSON.parse(readFileSync(join(dir, file), 'utf-8')) as V3Instance[];
    for (const inst of arr) {
      if (inst.type !== 'cloud-server' || !(inst.priceUSD_hourly > 0)) continue;
      if ((inst.operatingSystem ?? 'Linux') !== 'Linux') continue;
      if ((inst.tenancy ?? 'shared') !== 'shared') continue;
      instances.push(inst);
    }
  }
  return instances;
}

export function loadAllInstances(): V3Instance[] {
  return PROVIDER_IDS.flatMap(loadProviderInstances);
}

/**
 * A general-purpose VM with trustworthy specs: no GPU, not bare metal / Mac,
 * x86 or Arm as asked. Azure sizes whose vCPU/RAM were inferred from the size
 * name are excluded, as are Azure N-series (GPU) sizes, which carry no GPU
 * field in the price data.
 */
export function isGeneralPurpose(inst: V3Instance, arch: 'x86_64' | 'arm64' = 'x86_64'): boolean {
  if (inst.gpu) return false;
  if ((inst.architecture ?? 'x86_64') !== arch) return false;
  const t = inst.instanceType.toLowerCase();
  if (t.includes('metal') || t.startsWith('mac')) return false;
  if (inst.provider === 'azure') {
    if (inst.specsSource !== 'exact') return false;
    if (/^(standard_)?n[a-z]*\d/.test(t)) return false;
  }
  return inst.vCPU > 0 && inst.memoryGiB > 0;
}

/** Per-provider "data as of" dates from data/index.json. */
export function providerDataDates(): Record<string, string | null> {
  const index = JSON.parse(readFileSync(join(DATA_DIR, 'index.json'), 'utf-8')) as V3Index;
  return Object.fromEntries(index.providers.map((p) => [p.id, p.lastUpdated ?? null]));
}

/** "9 May 2026", plus whether it's older than `staleDays`. */
export function describeDate(iso: string | null | undefined, staleDays = 45): { text: string; stale: boolean } {
  if (!iso) return { text: 'unknown', stale: true };
  const d = new Date(iso);
  const text = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' }).format(d);
  return { text, stale: Date.now() - d.getTime() > staleDays * 86400_000 };
}

export function fmtPrice(price: number): string {
  if (price < 0.01) return `$${price.toFixed(5)}/hr`;
  return `$${price.toFixed(4)}/hr`;
}

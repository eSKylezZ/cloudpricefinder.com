/**
 * build-listing.mjs
 *
 * Builds data/listing.json: one compact file with exactly what the main
 * comparison table needs for every compute instance, so the home page makes
 * one request (~0.4 MB compressed) instead of fetching all ~313 family files
 * (~21 MB raw). Family and instance files are still used for detail views and
 * the compare page.
 *
 * Shape:
 *   {
 *     schemaVersion: 1,
 *     generatedFrom: "<index.json lastUpdated>",
 *     providers: {
 *       "<provider>": {
 *         regions: ["us-east-1", ...],          // lookup table
 *         instances: [{ ..., r: [0, 4, 17] }]   // r = indices into regions
 *       }
 *     }
 *   }
 *
 * Commitments are reduced to the best rate and best saving per term — all the
 * table, filters, badges and exports use. Full commitment detail stays in
 * data/instances/{provider}/{id}.json.
 *
 * Generated at build time (not committed) so it can never drift from the
 * family files. Usage: node scripts/build-listing.mjs [--data data] [--out dist/data/listing.json]
 */

import { existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from 'fs';
import { dirname, join, resolve } from 'path';
import { fileURLToPath } from 'url';

const FIELDS = [
  'provider', 'instanceType', 'family', 'architecture', 'vCPU', 'memoryGiB', 'gpu',
  'operatingSystem', 'tenancy', 'priceUSD_hourly', 'priceUSD_monthly',
  // Only on records with a spot price (AWS, Azure); absent otherwise.
  'spotPriceUSD_hourly',
];

function bestPerTerm(commitments) {
  const best = new Map();
  for (const c of commitments ?? []) {
    const b = best.get(c.term);
    if (!b) {
      best.set(c.term, { term: c.term, effectiveHourlyUSD: c.effectiveHourlyUSD, savingsVsOnDemandPct: c.savingsVsOnDemandPct });
    } else {
      b.effectiveHourlyUSD = Math.min(b.effectiveHourlyUSD, c.effectiveHourlyUSD);
      b.savingsVsOnDemandPct = Math.max(b.savingsVsOnDemandPct, c.savingsVsOnDemandPct);
    }
  }
  return [...best.values()];
}

/** Build the listing object from a data/ directory. */
export function buildListing(dataDir) {
  const familiesDir = join(dataDir, 'families');
  const index = JSON.parse(readFileSync(join(dataDir, 'index.json'), 'utf-8'));
  const providers = {};

  for (const provider of (index.providers ?? []).map((p) => p.id)) {
    const dir = join(familiesDir, provider);
    if (!existsSync(dir)) continue;
    const regionIds = new Map();
    const regions = [];
    const instances = [];
    for (const file of readdirSync(dir).filter((f) => f.endsWith('.json')).sort()) {
      for (const rec of JSON.parse(readFileSync(join(dir, file), 'utf-8'))) {
        const row = {};
        for (const k of FIELDS) if (rec[k] !== undefined && rec[k] !== null) row[k] = rec[k];
        // Only the exceptions, to keep the file small: dedicated (bare-metal)
        // servers and specs guessed from a size name. Absent = cloud server
        // with exact specs. Used by the "closest equivalents" matcher.
        if (rec.type && rec.type !== 'cloud-server') row.type = rec.type;
        if (rec.specsSource === 'inferred') row.specsSource = 'inferred';
        const commitments = bestPerTerm(rec.commitments);
        if (commitments.length) row.commitments = commitments;
        row.r = (rec.regions ?? []).map((reg) => {
          if (!regionIds.has(reg)) {
            regionIds.set(reg, regions.length);
            regions.push(reg);
          }
          return regionIds.get(reg);
        });
        instances.push(row);
      }
    }
    providers[provider] = { regions, instances };
  }
  return { schemaVersion: 1, generatedFrom: index.lastUpdated ?? null, providers };
}

// CLI
if (resolve(process.argv[1] ?? '') === fileURLToPath(import.meta.url)) {
  const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
  const args = process.argv.slice(2);
  const arg = (flag, dflt) => (args.includes(flag) ? args[args.indexOf(flag) + 1] : dflt);
  const dataDir = resolve(repoRoot, arg('--data', 'data'));
  const out = resolve(repoRoot, arg('--out', join('dist', 'data', 'listing.json')));

  if (!existsSync(join(dataDir, 'index.json'))) {
    console.warn(`[build-listing] ${dataDir}/index.json not found — skipping`);
    process.exit(0);
  }
  const listing = buildListing(dataDir);
  mkdirSync(dirname(out), { recursive: true });
  const body = JSON.stringify(listing);
  writeFileSync(out, body);
  const count = Object.values(listing.providers).reduce((n, p) => n + p.instances.length, 0);
  console.log(`[build-listing] ${count} instances → ${out} (${(body.length / 1024 / 1024).toFixed(1)} MB raw)`);
}

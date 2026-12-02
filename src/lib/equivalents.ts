/**
 * "Closest equivalent" instances on other providers, matched to the exact
 * instance being viewed (not its family's median).
 *
 * A candidate must be the same kind of machine: same OS, shared tenancy,
 * GPU only if the source has one, bare metal only if the source is bare
 * metal. Then, per provider, the closest by vCPU and RAM (log scale, so 2→4
 * vCPU counts the same as 8→16) wins, with small penalties for a different
 * CPU architecture or burstable-vs-dedicated CPU, and price breaking ties.
 */
import type { V3Instance } from '../types/index';

export interface Equivalent {
  instance: V3Instance;
  /** 0 = identical vCPU and RAM; 1 ≈ one dimension doubled or halved. */
  distance: number;
  archMatch: boolean;
  burstableMatch: boolean;
}

/** Furthest match worth suggesting (≈ 2× apart on one dimension, plus penalties). */
export const MAX_DISTANCE = 1.25;
const ARCH_PENALTY = 0.5;
const BURST_PENALTY = 0.25;
/** Enough to lose a tie to a current mainstream size, not to beat a closer match. */
const LEGACY_PENALTY = 0.1;

/** Shared-core / CPU-credit sizes, by provider naming. */
export function isBurstable(inst: Pick<V3Instance, 'provider' | 'instanceType'>): boolean {
  const t = inst.instanceType.toLowerCase();
  switch (inst.provider) {
    case 'aws': return /^t\d/.test(t);
    case 'azure': return /^standard_b\d/.test(t);
    case 'gcp': return /^(e2-(micro|small|medium)|f1-micro|g1-small)$/.test(t);
    case 'oci': return t.includes('micro') || t.includes('.e2.1.micro');
    case 'scaleway': return /^(stardust|dev1|play2)/.test(t);
    case 'vultr': return /^vc2-/.test(t);
    case 'hetzner': return /^cx|^cax|^cpx/.test(t) && !/ccx/.test(t);
    case 'linode': return t.startsWith('g6-nanode') || t.startsWith('g6-standard');
    default: return false;
  }
}

/** Dedicated / bare-metal servers only match each other. */
function isMetal(inst: V3Instance): boolean {
  return inst.type === 'dedicated-server'
    || /metal|^bm\.|bare/i.test(inst.instanceType) || /metal|bare/i.test(inst.family ?? '');
}

/**
 * Previous-generation or specialised sizes (confidential computing). Still
 * suggested when nothing else fits, but a current mainstream size wins a tie.
 */
export function isLegacyOrSpecialised(inst: Pick<V3Instance, 'provider' | 'instanceType'>): boolean {
  const t = inst.instanceType.toLowerCase();
  switch (inst.provider) {
    case 'aws': return /^(t1|t2|m1|m2|m3|m4|c1|c3|c4|r3|r4|i2|i3|d2|g2|g3|g4ad|p2|p3|x1|x1e|a1|z1d|h1)\./.test(t);
    case 'azure': return /^standard_(dc|ec)\d/.test(t) || /^standard_[a-z]+\d+[a-z-]*_v[12]$/.test(t) || /^(basic|standard)_a\d/.test(t);
    case 'gcp': return /^(n1-|f1-|g1-)/.test(t);
    case 'oci': return /^vm\.standard(2|\.b1|\.e2)\./.test(t) || /denseio|\.hpc/.test(t);
    default: return false;
  }
}

function comparable(src: V3Instance, c: V3Instance): boolean {
  if (c.provider === src.provider) return false;
  if ((c.type ?? 'cloud-server') !== 'cloud-server') return false;
  if ((c.tenancy ?? 'shared') !== 'shared') return false;
  if ((c.operatingSystem ?? 'Linux') !== (src.operatingSystem ?? 'Linux')) return false;
  if (!(c.priceUSD_hourly > 0) || !(c.vCPU > 0) || !(c.memoryGiB > 0)) return false;
  if (c.specsSource === 'inferred') return false; // guessed from the size name: can be badly off
  if (!!src.gpu !== !!c.gpu) return false;
  if (isMetal(src) !== isMetal(c)) return false;
  return true;
}

function distance(src: V3Instance, c: V3Instance): number {
  let d = Math.abs(Math.log2(c.vCPU / src.vCPU)) + Math.abs(Math.log2(c.memoryGiB / src.memoryGiB));
  if (src.gpu && c.gpu) {
    d += Math.abs(Math.log2(c.gpu.count / src.gpu.count));
    if (c.gpu.type.toLowerCase() !== src.gpu.type.toLowerCase()) d += 0.5;
  }
  if ((c.architecture ?? 'x86_64') !== (src.architecture ?? 'x86_64')) d += ARCH_PENALTY;
  if (isBurstable(c) !== isBurstable(src)) d += BURST_PENALTY;
  return d;
}

/** Best match per other provider, closest first (ties: current sizes, then cheaper). */
export function findEquivalents(src: V3Instance, all: readonly V3Instance[]): Equivalent[] {
  if (!(src.vCPU > 0) || !(src.memoryGiB > 0)) return [];
  const best = new Map<string, Equivalent & { score: number }>();
  for (const c of all) {
    if (!comparable(src, c)) continue;
    const d = distance(src, c);
    if (d > MAX_DISTANCE) continue;
    const score = d + (isLegacyOrSpecialised(c) ? LEGACY_PENALTY : 0);
    const cur = best.get(c.provider);
    if (!cur || score < cur.score - 1e-9 || (Math.abs(score - cur.score) < 1e-9 && c.priceUSD_hourly < cur.instance.priceUSD_hourly)) {
      best.set(c.provider, {
        score,
        instance: c,
        distance: d,
        archMatch: (c.architecture ?? 'x86_64') === (src.architecture ?? 'x86_64'),
        burstableMatch: isBurstable(c) === isBurstable(src),
      });
    }
  }
  return [...best.values()]
    .sort((a, b) => a.score - b.score || a.instance.priceUSD_hourly - b.instance.priceUSD_hourly)
    .map((e) => ({ instance: e.instance, distance: e.distance, archMatch: e.archMatch, burstableMatch: e.burstableMatch }));
}

const HYPERSCALERS = ['aws', 'azure', 'gcp', 'oci'];

/**
 * The few to put side by side: closest first; among equally close matches
 * (same quality bucket) the hyperscalers first, then cheaper.
 */
export function sideBySidePicks(equivalents: readonly Equivalent[], n: number): Equivalent[] {
  const bucket = (d: number) => (d < 0.01 ? 0 : d <= 0.6 ? 1 : 2);
  const rank = (p: string) => (HYPERSCALERS.includes(p) ? 0 : 1);
  return [...equivalents]
    .sort((a, b) => bucket(a.distance) - bucket(b.distance)
      || rank(a.instance.provider) - rank(b.instance.provider)
      || a.instance.priceUSD_hourly - b.instance.priceUSD_hourly)
    .slice(0, n);
}

export function matchLabel(e: Equivalent): string {
  const specs = e.instance;
  const notes: string[] = [];
  if (!e.archMatch) notes.push(specs.architecture === 'arm64' ? 'Arm' : 'x86');
  if (!e.burstableMatch) notes.push(isBurstable(specs) ? 'burstable' : 'dedicated CPU');
  const quality = e.distance < 0.01 ? 'Same specs' : e.distance <= 0.6 ? 'Close' : 'Approximate';
  return notes.length ? `${quality}, ${notes.join(', ')}` : quality;
}

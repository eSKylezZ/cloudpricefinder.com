/**
 * Network and cluster cost maths for the egress calculator and the
 * "real cost of a small Kubernetes cluster" page. Pure functions over the
 * shape written by scripts/fetch_network.py (data/network.json); safe to
 * import from client-side scripts (no Node APIs).
 *
 * All prices are USD per month. "GB" is a decimal gigabyte (10^9 bytes) and a
 * "TB" is 1000 GB, except where a provider's own figures are binary
 * (Google Cloud bills egress per GiB; Vultr's per-plan allowance in
 * network.json was derived from plan GB / 1024).
 */

export interface EgressTier {
  fromGB: number;
  toGB: number | null;
  pricePerGB: number;
}

export interface PerServerAllowance {
  /** Fixed allowance per server (Hetzner). */
  includedTB: number | null;
  /** Range when it depends on the plan (Linode, Vultr). */
  minTB: number | null;
  maxTB: number | null;
  byPlan: boolean;
  pooled: boolean | null;
}

export interface ProviderEgress {
  /** Tiers apply to the account's total monthly egress; free allowance is a $0 first tier. */
  tiers: EgressTier[];
  freeGBPerMonth: number;
  perServer: PerServerAllowance | null;
  unmetered: boolean;
  notes: string[];
  /** Unit of the tier bounds and prices. Added by normalizeNetwork (GiB for Google Cloud). */
  unit?: 'GB' | 'GiB';
  /** GB in one "TB" of the per-server allowance (1024 for Vultr). Added by normalizeNetwork. */
  allowanceTBinGB?: number;
}

export interface PriceTier {
  name: string;
  pricePerHour: number;
  priceMonthly: number;
  note?: string;
}

export interface ControlPlane {
  pricePerHour: number;
  priceMonthly: number;
  freeTier: string | null;
  tiers: PriceTier[];
  /** Monthly credit that covers one zonal/Autopilot cluster (GKE). */
  freeTierCreditMonthly?: number;
  notes: string[];
}

export interface LoadBalancerPrice {
  name: string;
  pricePerHour: number;
  priceMonthly: number;
  dataProcessing: { price: number; unit: string; note?: string } | null;
  notes: string[];
}

export interface Ipv4Price {
  pricePerHour: number;
  priceMonthly: number;
  includedWithServer: boolean;
  additional: { name: string; pricePerHour: number; priceMonthly: number } | null;
  notes: string[];
}

export interface ProviderNetwork {
  lastUpdated: string;
  stale: boolean;
  staleReason?: string;
  carriedOver?: boolean;
  region: string;
  regionLabel: string;
  originalCurrency: string;
  eurUsdRate?: number;
  egress: ProviderEgress;
  kubernetesControlPlane: ControlPlane | null;
  kubernetesControlPlaneNote?: string;
  loadBalancer: LoadBalancerPrice | null;
  ipv4: Ipv4Price | null;
  staticFacts?: Array<{ key: string; value: unknown; source: string; verified: string; note?: string }>;
  sources: string[];
}

export interface NetworkData {
  schemaVersion: number;
  generatedAt: string;
  currency: string;
  hoursPerMonth: number;
  providers: Record<string, ProviderNetwork>;
}

/** A provider entry with its id, ready for the calculators. */
export type ProviderNetworkEntry = ProviderNetwork & { id: string };

export const GB_PER_GIB = 2 ** 30 / 1e9; // 1.073741824
export const GB_PER_TB = 1000;

/** Providers whose egress tiers are priced per GiB. */
const GIB_TIER_PROVIDERS = new Set(['gcp']);
/** Providers whose per-server allowance TB figure is plan GB / 1024. */
const BINARY_ALLOWANCE_PROVIDERS = new Set(['vultr']);

/** Attach ids and unit hints to every provider entry of data/network.json. */
export function normalizeNetwork(data: NetworkData): ProviderNetworkEntry[] {
  return Object.entries(data.providers).map(([id, p]) => ({
    ...p,
    id,
    egress: {
      ...p.egress,
      unit: p.egress.unit ?? (GIB_TIER_PROVIDERS.has(id) ? 'GiB' : 'GB'),
      allowanceTBinGB: p.egress.allowanceTBinGB ?? (BINARY_ALLOWANCE_PROVIDERS.has(id) ? 1024 : GB_PER_TB),
    },
  }));
}

/** Cost of `quantity` units (in the tiers' own unit) across the tiers, plus how much fell in $0 tiers. */
export function applyTiers(tiers: EgressTier[], quantity: number): { cost: number; freeQty: number } {
  let cost = 0;
  let freeQty = 0;
  for (const t of tiers) {
    const upper = t.toGB ?? Infinity;
    const used = Math.max(0, Math.min(quantity, upper) - t.fromGB);
    if (used <= 0) continue;
    cost += used * t.pricePerGB;
    if (t.pricePerGB === 0) freeQty += used;
  }
  return { cost, freeQty };
}

export interface EgressOptions {
  /** Servers whose per-server allowance applies (default 1). */
  servers?: number;
  /** Override the per-server allowance (TB) — e.g. the actual plan's allowance. */
  perServerTB?: number | null;
}

export interface EgressResult {
  /** Monthly egress cost in USD (with the smallest plan's allowance when it depends on the plan). */
  cost: number;
  /** Best case when the per-server allowance depends on the plan (largest plan's allowance). */
  costBestCase: number | null;
  /** cost / total GB; 0 when no traffic. */
  effectivePerGB: number;
  /** GB covered by a free allowance (per-server allowance + $0 tiers). */
  freeUsedGB: number;
  /** Per-server allowance assumed in total, GB (0 when none). */
  allowanceGB: number;
  unmetered: boolean;
  dependsOnPlan: boolean;
  notes: string[];
}

function fmtTB(tb: number): string {
  return `${Number(tb.toFixed(2))} TB`;
}

/**
 * Monthly internet egress cost for `totalGB` decimal GB from one provider's
 * primary region. Per-server allowances are used before the paid tiers and
 * are assumed to cover traffic spread evenly across the servers.
 */
export function egressCost(net: ProviderNetwork, totalGB: number, opts: EgressOptions = {}): EgressResult {
  const eg = net.egress;
  const gb = Math.max(0, totalGB || 0);
  const servers = Math.max(1, Math.floor(opts.servers ?? 1));
  const notes: string[] = [];

  if (eg.unmetered) {
    return {
      cost: 0, costBestCase: null, effectivePerGB: 0, freeUsedGB: gb, allowanceGB: 0,
      unmetered: true, dependsOnPlan: false, notes: ['Not metered: egress is included in the server price.'],
    };
  }

  const unitGB = eg.unit === 'GiB' ? GB_PER_GIB : 1; // decimal GB per tier unit
  const tbGB = eg.allowanceTBinGB ?? GB_PER_TB;
  const ps = eg.perServer;

  const run = (perServerTB: number) => {
    const allowanceGB = perServerTB * tbGB * servers;
    const coveredGB = Math.min(gb, allowanceGB);
    const billableUnits = (gb - coveredGB) / unitGB;
    const { cost, freeQty } = applyTiers(eg.tiers, billableUnits);
    return { cost, allowanceGB, freeUsedGB: coveredGB + freeQty * unitGB };
  };

  let dependsOnPlan = false;
  let perServerTB = 0;
  let bestTB: number | null = null;
  if (opts.perServerTB != null) {
    perServerTB = opts.perServerTB;
  } else if (ps?.includedTB != null) {
    perServerTB = ps.includedTB;
    notes.push(`${fmtTB(ps.includedTB)} included per server (${fmtTB(ps.includedTB * servers * tbGB / GB_PER_TB)} for ${servers}).`);
  } else if (ps?.byPlan && ps.minTB != null) {
    dependsOnPlan = true;
    perServerTB = ps.minTB;
    bestTB = ps.maxTB ?? ps.minTB;
    notes.push(`Included transfer depends on the plan: ${fmtTB(ps.minTB)}–${fmtTB(bestTB)} per server${ps.pooled ? ', pooled across the account' : ''}. Cost assumes the smallest plan's allowance.`);
  }

  const main = run(perServerTB);
  const best = bestTB != null && bestTB !== perServerTB ? run(bestTB).cost : null;
  if (eg.unit === 'GiB') notes.push('Billed per GiB (1 GiB = 1.074 GB).');

  return {
    cost: main.cost,
    costBestCase: best,
    effectivePerGB: gb > 0 ? main.cost / gb : 0,
    freeUsedGB: main.freeUsedGB,
    allowanceGB: main.allowanceGB,
    unmetered: false,
    dependsOnPlan,
    notes,
  };
}

// ── Kubernetes cluster ─────────────────────────────────────────────────────

/** Tiers that aren't a plain production control plane (support extensions, multi-cloud, per-pod modes). */
const NON_BASELINE_TIER = /extended|long term|premium|enterprise|kosmos|autopilot/i;

export interface ControlPlaneChoice {
  name: string;
  /** Monthly cost after any structured free-tier credit. */
  monthly: number;
  listMonthly: number;
  note: string | null;
}

/**
 * The cheapest baseline control plane (`ha = false`) or the cheapest tier
 * with an uptime SLA / HA control plane (`ha = true`). GKE's free-tier credit
 * covers one zonal cluster, so the zonal tier is effectively free; regional
 * (HA) clusters can't use it. When a provider lists no paid tier, the HA
 * choice is the baseline with `note` saying so.
 */
export function pickControlPlane(cp: ControlPlane, ha: boolean): ControlPlaneChoice {
  const candidates = cp.tiers.filter((t) => !NON_BASELINE_TIER.test(t.name));
  const pool = candidates.length ? candidates : cp.tiers;
  const credit = cp.freeTierCreditMonthly ?? 0;
  const effective = (t: PriceTier) =>
    credit > 0 && /free-tier credit/i.test(t.note ?? '') ? Math.max(0, t.priceMonthly - credit) : t.priceMonthly;
  const byEffective = [...pool].sort((a, b) => effective(a) - effective(b));
  const basic = byEffective[0];
  const basicChoice: ControlPlaneChoice = {
    name: basic.name,
    monthly: effective(basic),
    listMonthly: basic.priceMonthly,
    note: effective(basic) < basic.priceMonthly ? 'covered by the free-tier credit (one such cluster per billing account)' : null,
  };
  if (!ha) return basicChoice;
  const paid = pool.filter((t) => t.priceMonthly > 0 && !/zonal/i.test(t.name)).sort((a, b) => a.priceMonthly - b.priceMonthly);
  if (!paid.length) return { ...basicChoice, note: 'no separate HA/SLA tier listed' };
  const t = paid[0];
  return { name: t.name, monthly: t.priceMonthly, listMonthly: t.priceMonthly, note: t.note ?? null };
}

export interface ClusterInputs {
  nodes: number;
  egressGB: number;
  loadBalancers: number;
  /** Public IPv4 addresses beyond those included with the nodes (load balancers, extras). */
  ipv4: number;
  haControlPlane: boolean;
}

export interface NodePrice {
  instanceType: string;
  vCPU: number;
  memoryGiB: number;
  /** USD per node per month. */
  monthly: number;
}

export interface ClusterBreakdown {
  controlPlane: ControlPlaneChoice;
  nodes: number;
  loadBalancers: number;
  /** Load-balancer usage fees estimated from the egress volume (0 when none / unknown). */
  lbProcessing: number;
  ipv4: number;
  egress: EgressResult;
  total: number;
  notes: string[];
}

/**
 * Estimated monthly load-balancer usage fee when all `egressGB` leaves through
 * the load balancer(s). LCU-priced (AWS): an LCU-hour covers 1 GB processed, so
 * the processed-bytes dimension alone needs egressGB LCU-hours (a lower bound:
 * connections or rules can dominate). Mbps-hour (OCI): the minimum 10 Mbps
 * shape for every hour of every load balancer.
 */
export function lbProcessingCost(lb: LoadBalancerPrice, egressGB: number, count: number, hoursPerMonth: number): number {
  const dp = lb.dataProcessing;
  if (!dp || count <= 0) return 0;
  const unit = dp.unit.toLowerCase();
  if (unit === 'gb' || unit === 'lcu-hour' || unit === 'nlcu-hour') return egressGB * dp.price;
  if (unit === 'gib') return (egressGB / GB_PER_GIB) * dp.price;
  if (unit === 'mbps-hour') return 10 * hoursPerMonth * dp.price * count;
  return 0;
}

/** Price of one public IPv4 that isn't a node's own address. */
export function extraIpv4Monthly(ip: Ipv4Price | null): number {
  if (!ip) return 0;
  return ip.additional?.priceMonthly ?? ip.priceMonthly;
}

/** Monthly cost of a small managed Kubernetes cluster on one provider. */
export function clusterCost(inputs: ClusterInputs, net: ProviderNetwork, node: NodePrice, hoursPerMonth = 730.44): ClusterBreakdown {
  if (!net.kubernetesControlPlane) throw new Error('provider has no managed Kubernetes control plane');
  const nodes = Math.max(0, Math.floor(inputs.nodes));
  const lbs = Math.max(0, Math.floor(inputs.loadBalancers));
  const ips = Math.max(0, Math.floor(inputs.ipv4));
  const notes: string[] = [];

  const controlPlane = pickControlPlane(net.kubernetesControlPlane, inputs.haControlPlane);
  const nodeCost = nodes * node.monthly;
  const lbCost = net.loadBalancer ? lbs * net.loadBalancer.priceMonthly : 0;
  const lbProcessing = net.loadBalancer ? lbProcessingCost(net.loadBalancer, inputs.egressGB, lbs, hoursPerMonth) : 0;
  const ipCost = ips * extraIpv4Monthly(net.ipv4);
  const egress = egressCost(net, inputs.egressGB, { servers: Math.max(1, nodes) });

  if (net.ipv4 && !net.ipv4.includedWithServer) notes.push('Nodes are assumed to have no public IPv4 (private nodes).');
  const total = controlPlane.monthly + nodeCost + lbCost + lbProcessing + ipCost + egress.cost;
  return { controlPlane, nodes: nodeCost, loadBalancers: lbCost, lbProcessing, ipv4: ipCost, egress, total, notes };
}

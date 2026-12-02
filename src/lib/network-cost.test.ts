import { readFileSync } from 'fs';
import { join } from 'path';
import { describe, expect, it } from 'vitest';
import {
  applyTiers,
  clusterCost,
  egressCost,
  extraIpv4Monthly,
  GB_PER_GIB,
  lbProcessingCost,
  normalizeNetwork,
  pickControlPlane,
  type ControlPlane,
  type NetworkData,
  type ProviderNetwork,
} from './network-cost';

const net = (egress: Partial<ProviderNetwork['egress']>, over: Partial<ProviderNetwork> = {}): ProviderNetwork => ({
  lastUpdated: '2026-12-02T00:00:00Z',
  stale: false,
  region: 'r',
  regionLabel: 'R',
  originalCurrency: 'USD',
  egress: { tiers: [], freeGBPerMonth: 0, perServer: null, unmetered: false, notes: [], ...egress },
  kubernetesControlPlane: null,
  loadBalancer: null,
  ipv4: null,
  sources: [],
  ...over,
});

const AWS_TIERS = [
  { fromGB: 0, toGB: 100, pricePerGB: 0 },
  { fromGB: 100, toGB: 10340, pricePerGB: 0.09 },
  { fromGB: 10340, toGB: 51300, pricePerGB: 0.085 },
  { fromGB: 51300, toGB: 153700, pricePerGB: 0.07 },
  { fromGB: 153700, toGB: null, pricePerGB: 0.05 },
];
const aws = net({ tiers: AWS_TIERS, freeGBPerMonth: 100 });

describe('applyTiers', () => {
  it('sums each tier slice and the free quantity', () => {
    expect(applyTiers(AWS_TIERS, 50)).toEqual({ cost: 0, freeQty: 50 });
    const r = applyTiers(AWS_TIERS, 1000);
    expect(r.cost).toBeCloseTo(900 * 0.09, 6);
    expect(r.freeQty).toBe(100);
  });
});

describe('egressCost', () => {
  it('AWS: 100 GB free, then $0.09 for the first 10 TB, then $0.085', () => {
    expect(egressCost(aws, 100).cost).toBe(0);
    const oneTB = egressCost(aws, 1000);
    expect(oneTB.cost).toBeCloseTo(81, 6);
    expect(oneTB.effectivePerGB).toBeCloseTo(0.081, 6);
    expect(oneTB.freeUsedGB).toBe(100);
    const fifty = egressCost(aws, 50_000);
    expect(fifty.cost).toBeCloseTo(10240 * 0.09 + (50_000 - 10340) * 0.085, 6);
    // 200 TB reaches the last tier
    const big = egressCost(aws, 200_000);
    expect(big.cost).toBeCloseTo(10240 * 0.09 + 40960 * 0.085 + 102400 * 0.07 + 46300 * 0.05, 4);
  });

  it('Azure tiers use their own break points', () => {
    const azure = net({
      tiers: [
        { fromGB: 0, toGB: 100, pricePerGB: 0 },
        { fromGB: 100, toGB: 10335, pricePerGB: 0.087 },
        { fromGB: 10335, toGB: 51295, pricePerGB: 0.083 },
        { fromGB: 51295, toGB: null, pricePerGB: 0.07 },
      ],
    });
    expect(egressCost(azure, 1000).cost).toBeCloseTo(900 * 0.087, 6);
    expect(egressCost(azure, 20_000).cost).toBeCloseTo(10235 * 0.087 + 9665 * 0.083, 6);
  });

  it('OCI: first 10 TB free, then $0.0085/GB', () => {
    const oci = net({ tiers: [{ fromGB: 0, toGB: 10240, pricePerGB: 0 }, { fromGB: 10240, toGB: null, pricePerGB: 0.0085 }] });
    expect(egressCost(oci, 10_000).cost).toBe(0);
    expect(egressCost(oci, 50_000).cost).toBeCloseTo(39760 * 0.0085, 6);
    expect(egressCost(oci, 50_000).freeUsedGB).toBe(10240);
  });

  it('Hetzner: 20 TB per server, then EUR 1/TB converted', () => {
    const hetzner = net({
      tiers: [{ fromGB: 0, toGB: null, pricePerGB: 0.001088 }],
      perServer: { includedTB: 20, minTB: null, maxTB: null, byPlan: false, pooled: false },
    });
    expect(egressCost(hetzner, 20_000).cost).toBe(0);
    expect(egressCost(hetzner, 50_000).cost).toBeCloseTo(30_000 * 0.001088, 6);
    expect(egressCost(hetzner, 50_000, { servers: 3 }).cost).toBe(0);
    expect(egressCost(hetzner, 100_000, { servers: 3 }).cost).toBeCloseTo(40_000 * 0.001088, 6);
    expect(egressCost(hetzner, 100_000, { servers: 3 }).freeUsedGB).toBe(60_000);
  });

  it('per-plan allowance: smallest plan by default, largest as best case', () => {
    const linode = net({
      tiers: [{ fromGB: 0, toGB: null, pricePerGB: 0.005 }],
      perServer: { includedTB: null, minTB: 1, maxTB: 20, byPlan: true, pooled: true },
    });
    const r = egressCost(linode, 5000, { servers: 2 });
    expect(r.dependsOnPlan).toBe(true);
    expect(r.cost).toBeCloseTo(3000 * 0.005, 6);
    expect(r.costBestCase).toBe(0);
    expect(egressCost(linode, 5000, { servers: 2, perServerTB: 2 }).cost).toBeCloseTo(1000 * 0.005, 6);
  });

  it('Vultr allowance TB is binary (plan GB / 1024)', () => {
    const [vultr] = normalizeNetwork({
      schemaVersion: 1, generatedAt: '', currency: 'USD', hoursPerMonth: 730.44,
      providers: {
        vultr: net({
          tiers: [{ fromGB: 0, toGB: null, pricePerGB: 0.01 }],
          perServer: { includedTB: null, minTB: 0.5, maxTB: 60, byPlan: true, pooled: null },
        }),
      },
    });
    expect(egressCost(vultr, 1000).cost).toBeCloseTo(488 * 0.01, 6);
  });

  it('unmetered providers cost nothing', () => {
    const r = egressCost(net({ tiers: [{ fromGB: 0, toGB: null, pricePerGB: 0 }], unmetered: true }), 100_000);
    expect(r).toMatchObject({ cost: 0, effectivePerGB: 0, unmetered: true, freeUsedGB: 100_000 });
  });

  it('GiB tiers: decimal GB are converted before the tiers apply', () => {
    const [gcp] = normalizeNetwork({
      schemaVersion: 1, generatedAt: '', currency: 'USD', hoursPerMonth: 730.44,
      providers: {
        gcp: net({
          tiers: [
            { fromGB: 0, toGB: 1, pricePerGB: 0 },
            { fromGB: 1, toGB: 1024, pricePerGB: 0.12 },
            { fromGB: 1024, toGB: 10240, pricePerGB: 0.11 },
            { fromGB: 10240, toGB: null, pricePerGB: 0.08 },
          ],
        }),
      },
    });
    expect(gcp.egress.unit).toBe('GiB');
    const gib = 1000 / GB_PER_GIB; // 931.3 GiB
    const r = egressCost(gcp, 1000);
    expect(r.cost).toBeCloseTo((gib - 1) * 0.12, 6);
    expect(r.freeUsedGB).toBeCloseTo(GB_PER_GIB, 6);
    expect(r.notes.join(' ')).toMatch(/GiB/);
  });

  it('handles zero and negative input', () => {
    expect(egressCost(aws, 0)).toMatchObject({ cost: 0, effectivePerGB: 0 });
    expect(egressCost(aws, -5).cost).toBe(0);
  });
});

describe('pickControlPlane', () => {
  const eks: ControlPlane = {
    pricePerHour: 0.1, priceMonthly: 73.04, freeTier: null, notes: [],
    tiers: [
      { name: 'EKS standard support', pricePerHour: 0.1, priceMonthly: 73.04 },
      { name: 'EKS extended support', pricePerHour: 0.6, priceMonthly: 438.26 },
    ],
  };
  const gke: ControlPlane = {
    pricePerHour: 0.1, priceMonthly: 73.04, freeTier: 'credit', notes: [], freeTierCreditMonthly: 74.4,
    tiers: [
      { name: 'Zonal Standard cluster', pricePerHour: 0.1, priceMonthly: 73.04, note: 'covered by the free-tier credit for one cluster' },
      { name: 'Regional Standard cluster', pricePerHour: 0.1, priceMonthly: 73.04 },
      { name: 'Autopilot cluster', pricePerHour: 0.1, priceMonthly: 73.04 },
    ],
  };
  const aks: ControlPlane = {
    pricePerHour: 0, priceMonthly: 0, freeTier: 'free', notes: [],
    tiers: [
      { name: 'Free', pricePerHour: 0, priceMonthly: 0 },
      { name: 'Standard', pricePerHour: 0.1, priceMonthly: 73.04, note: 'Uptime SLA' },
      { name: 'Premium', pricePerHour: 0.6, priceMonthly: 438.26 },
    ],
  };
  const vke: ControlPlane = { pricePerHour: 0, priceMonthly: 0, freeTier: 'free', notes: [], tiers: [{ name: 'VKE', pricePerHour: 0, priceMonthly: 0 }] };

  it('EKS has one baseline tier for both choices; extended support is ignored', () => {
    expect(pickControlPlane(eks, false)).toMatchObject({ name: 'EKS standard support', monthly: 73.04 });
    expect(pickControlPlane(eks, true)).toMatchObject({ name: 'EKS standard support', monthly: 73.04 });
  });
  it('GKE: zonal is free with the credit; HA means a regional cluster', () => {
    expect(pickControlPlane(gke, false)).toMatchObject({ name: 'Zonal Standard cluster', monthly: 0, listMonthly: 73.04 });
    expect(pickControlPlane(gke, true)).toMatchObject({ name: 'Regional Standard cluster', monthly: 73.04 });
  });
  it('AKS: Free vs Standard (SLA), never Premium', () => {
    expect(pickControlPlane(aks, false)).toMatchObject({ name: 'Free', monthly: 0 });
    expect(pickControlPlane(aks, true)).toMatchObject({ name: 'Standard', monthly: 73.04 });
  });
  it('no paid tier: HA falls back to the free one with a note', () => {
    expect(pickControlPlane(vke, true)).toMatchObject({ name: 'VKE', monthly: 0, note: 'no separate HA/SLA tier listed' });
  });
});

describe('load balancer and IPv4 helpers', () => {
  const lb = (price: number, unit: string) => ({ name: 'LB', pricePerHour: 0.02, priceMonthly: 14.6, dataProcessing: { price, unit }, notes: [] });
  it('estimates usage fees from egress volume', () => {
    expect(lbProcessingCost(lb(0.008, 'LCU-hour'), 1000, 1, 730.44)).toBeCloseTo(8, 6);
    expect(lbProcessingCost(lb(0.005, 'GB'), 1000, 1, 730.44)).toBeCloseTo(5, 6);
    expect(lbProcessingCost(lb(0.008, 'GiB'), 1000, 1, 730.44)).toBeCloseTo((1000 / GB_PER_GIB) * 0.008, 6);
    expect(lbProcessingCost(lb(0.0001, 'Mbps-hour'), 1000, 2, 730.44)).toBeCloseTo(10 * 730.44 * 0.0001 * 2, 6);
    expect(lbProcessingCost(lb(0.008, 'GB'), 1000, 0, 730.44)).toBe(0);
  });
  it('extra IPv4 uses the additional (floating) IP price when the server IP is included', () => {
    expect(extraIpv4Monthly({ pricePerHour: 0, priceMonthly: 0, includedWithServer: true, additional: { name: 'Floating IP', pricePerHour: 0.003, priceMonthly: 2.14 }, notes: [] })).toBe(2.14);
    expect(extraIpv4Monthly({ pricePerHour: 0.005, priceMonthly: 3.65, includedWithServer: false, additional: null, notes: [] })).toBe(3.65);
    expect(extraIpv4Monthly(null)).toBe(0);
  });
});

describe('clusterCost', () => {
  const awsFull: ProviderNetwork = {
    ...aws,
    kubernetesControlPlane: {
      pricePerHour: 0.1, priceMonthly: 73.04, freeTier: null, notes: [],
      tiers: [{ name: 'EKS standard support', pricePerHour: 0.1, priceMonthly: 73.04 }],
    },
    loadBalancer: { name: 'ALB', pricePerHour: 0.0225, priceMonthly: 16.43, dataProcessing: { price: 0.008, unit: 'LCU-hour' }, notes: [] },
    ipv4: { pricePerHour: 0.005, priceMonthly: 3.65, includedWithServer: false, additional: null, notes: [] },
  };
  const node = { instanceType: 'm7a.large', vCPU: 2, memoryGiB: 8, monthly: 84.39 };

  it('adds control plane, nodes, LB (+usage), IPv4 and egress', () => {
    const r = clusterCost({ nodes: 3, egressGB: 1000, loadBalancers: 1, ipv4: 1, haControlPlane: false }, awsFull, node);
    expect(r.controlPlane.monthly).toBe(73.04);
    expect(r.nodes).toBeCloseTo(253.17, 6);
    expect(r.loadBalancers).toBe(16.43);
    expect(r.lbProcessing).toBeCloseTo(8, 6);
    expect(r.ipv4).toBe(3.65);
    expect(r.egress.cost).toBeCloseTo(81, 6);
    expect(r.total).toBeCloseTo(73.04 + 253.17 + 16.43 + 8 + 3.65 + 81, 6);
  });

  it('per-server egress allowances scale with the node count', () => {
    const linode: ProviderNetwork = {
      ...net({ tiers: [{ fromGB: 0, toGB: null, pricePerGB: 0.005 }], perServer: { includedTB: null, minTB: 1, maxTB: 20, byPlan: true, pooled: true } }),
      kubernetesControlPlane: {
        pricePerHour: 0, priceMonthly: 0, freeTier: 'free', notes: [],
        tiers: [{ name: 'LKE Standard', pricePerHour: 0, priceMonthly: 0 }, { name: 'LKE High Availability', pricePerHour: 0.09, priceMonthly: 60 }],
      },
      loadBalancer: { name: 'NodeBalancer', pricePerHour: 0.015, priceMonthly: 10, dataProcessing: null, notes: [] },
      ipv4: { pricePerHour: 0, priceMonthly: 0, includedWithServer: true, additional: null, notes: [] },
    };
    const r = clusterCost({ nodes: 3, egressGB: 5000, loadBalancers: 1, ipv4: 1, haControlPlane: true }, linode, { ...node, monthly: 48 });
    expect(r.controlPlane).toMatchObject({ name: 'LKE High Availability', monthly: 60 });
    expect(r.egress.cost).toBeCloseTo(2000 * 0.005, 6);
    expect(r.total).toBeCloseTo(60 + 144 + 10 + 0 + 10, 6);
  });

  it('rejects providers without managed Kubernetes', () => {
    expect(() => clusterCost({ nodes: 3, egressGB: 0, loadBalancers: 0, ipv4: 0, haControlPlane: false }, aws, node)).toThrow();
  });
});

describe('published data/network.json', () => {
  const data = JSON.parse(readFileSync(join(process.cwd(), 'data', 'network.json'), 'utf-8')) as NetworkData;
  const providers = normalizeNetwork(data);
  it('every provider entry computes a finite egress cost', () => {
    for (const p of providers) {
      for (const gb of [0, 1000, 50_000]) {
        const r = egressCost(p, gb, { servers: 3 });
        expect(Number.isFinite(r.cost), p.id).toBe(true);
        expect(r.cost, p.id).toBeGreaterThanOrEqual(0);
      }
    }
  });
  it('every managed-Kubernetes provider yields a control-plane choice', () => {
    for (const p of providers.filter((x) => x.kubernetesControlPlane)) {
      for (const ha of [false, true]) {
        const c = pickControlPlane(p.kubernetesControlPlane!, ha);
        expect(c.monthly, p.id).toBeGreaterThanOrEqual(0);
      }
    }
  });
});

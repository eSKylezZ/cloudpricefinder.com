/**
 * Labels for regions that aren't open to every customer, shown next to the
 * region code in the filter. Government regions need an approved account,
 * sovereign regions are run by a separate EU entity, and China regions are
 * operated by local partners and billed in CNY (converted to USD here).
 */
export type RegionKind = 'gov' | 'sovereign' | 'china';

export const REGION_KIND_LABEL: Record<RegionKind, string> = {
  gov: 'US Gov',
  sovereign: 'Sovereign',
  china: 'China',
};

export const REGION_KIND_TITLE: Record<RegionKind, string> = {
  gov: 'US government region: needs an approved government account',
  sovereign: 'EU sovereign cloud: operated separately inside the EU',
  china: 'China region: run by a local partner, needs a separate account',
};

/** Exact sovereign region codes that don't follow a naming pattern. */
const SOVEREIGN: Record<string, readonly string[]> = {
  oci: ['eu-frankfurt-2', 'eu-madrid-2'],
};

export function regionKind(provider: string, region: string): RegionKind | null {
  const r = region.toLowerCase();
  if (SOVEREIGN[provider]?.includes(r)) return 'sovereign';
  switch (provider) {
    case 'aws':
      if (r.startsWith('us-gov-')) return 'gov';
      if (r.startsWith('eusc-')) return 'sovereign';
      if (r.startsWith('cn-')) return 'china';
      return null;
    case 'azure':
      if (r.startsWith('usgov') || r.startsWith('usdod') || r.startsWith('usnat') || r.startsWith('ussec')) return 'gov';
      if (r.startsWith('china')) return 'china';
      return null;
    default:
      return null;
  }
}

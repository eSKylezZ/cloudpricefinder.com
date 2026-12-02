/**
 * Single source of truth for provider metadata used across pages and components.
 *
 * Add a provider here (and to the `Provider` union in types/cloud.ts) and the
 * SEO landing pages, GPU/ARM pages, compare page and table badges pick it up.
 */

export interface ProviderMeta {
  /** Data id — matches the directory name under data/families/. */
  id: string;
  /** URL slug for /providers/{slug}/. */
  slug: string;
  /** Short label for badges and tables. */
  label: string;
  /** Full display name for headings and prose. */
  displayName: string;
  /** Tailwind classes for the provider badge. */
  badge: string;
}

export const PROVIDERS: readonly ProviderMeta[] = [
  { id: 'aws', slug: 'aws', label: 'AWS', displayName: 'AWS', badge: 'bg-amber-100 text-amber-800' },
  { id: 'azure', slug: 'azure', label: 'Azure', displayName: 'Azure', badge: 'bg-blue-100 text-blue-800' },
  { id: 'gcp', slug: 'gcp', label: 'GCP', displayName: 'Google Cloud', badge: 'bg-green-100 text-green-800' },
  { id: 'oci', slug: 'oracle-cloud', label: 'OCI', displayName: 'Oracle Cloud', badge: 'bg-red-100 text-red-700' },
  { id: 'ovh', slug: 'ovh', label: 'OVH', displayName: 'OVHcloud', badge: 'bg-indigo-100 text-indigo-800' },
  { id: 'scaleway', slug: 'scaleway', label: 'Scaleway', displayName: 'Scaleway', badge: 'bg-purple-100 text-purple-800' },
  { id: 'vultr', slug: 'vultr', label: 'Vultr', displayName: 'Vultr', badge: 'bg-cyan-100 text-cyan-800' },
  { id: 'vast', slug: 'vast-ai', label: 'Vast.ai', displayName: 'Vast.ai', badge: 'bg-pink-100 text-pink-800' },
];

export const PROVIDER_IDS: readonly string[] = PROVIDERS.map((p) => p.id);

const BY_ID = new Map(PROVIDERS.map((p) => [p.id, p]));

export function isKnownProvider(id: string): boolean {
  return BY_ID.has(id);
}

export function providerLabel(id: string): string {
  return BY_ID.get(id)?.label ?? id.toUpperCase();
}

export function providerDisplayName(id: string): string {
  return BY_ID.get(id)?.displayName ?? id.toUpperCase();
}

export function providerBadge(id: string): string {
  return BY_ID.get(id)?.badge ?? 'bg-gray-100 text-gray-700';
}

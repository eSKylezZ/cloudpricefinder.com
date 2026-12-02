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
  { id: 'linode', slug: 'akamai-linode', label: 'Linode', displayName: 'Akamai (Linode)', badge: 'bg-teal-100 text-teal-800' },
  { id: 'cherry', slug: 'cherry-servers', label: 'Cherry', displayName: 'Cherry Servers', badge: 'bg-rose-100 text-rose-800' },
  { id: 'verda', slug: 'verda', label: 'Verda', displayName: 'Verda (DataCrunch)', badge: 'bg-lime-100 text-lime-800' },
  { id: 'ibm', slug: 'ibm-cloud', label: 'IBM', displayName: 'IBM Cloud', badge: 'bg-slate-200 text-slate-800' },
  { id: 'kamatera', slug: 'kamatera', label: 'Kamatera', displayName: 'Kamatera', badge: 'bg-sky-100 text-sky-800' },
  { id: 'netcup', slug: 'netcup', label: 'netcup', displayName: 'netcup', badge: 'bg-green-100 text-green-800' },
  { id: 'contabo', slug: 'contabo', label: 'Contabo', displayName: 'Contabo', badge: 'bg-yellow-100 text-yellow-800' },
  { id: 'hetzner', slug: 'hetzner', label: 'Hetzner', displayName: 'Hetzner', badge: 'bg-red-100 text-red-800' },
  { id: 'digitalocean', slug: 'digitalocean', label: 'DigitalOcean', displayName: 'DigitalOcean', badge: 'bg-blue-100 text-blue-800' },
  { id: 'upcloud', slug: 'upcloud', label: 'UpCloud', displayName: 'UpCloud', badge: 'bg-violet-100 text-violet-800' },
  { id: 'civo', slug: 'civo', label: 'Civo', displayName: 'Civo', badge: 'bg-emerald-100 text-emerald-800' },
];

export const PROVIDER_IDS: readonly string[] = PROVIDERS.map((p) => p.id);

/**
 * First-party AI/LLM API vendors. They appear only in the AI products tab —
 * kept out of PROVIDERS so they get no compute landing pages.
 */
export const AI_VENDORS: readonly ProviderMeta[] = [
  { id: 'anthropic', slug: 'anthropic', label: 'Anthropic', displayName: 'Anthropic', badge: 'bg-orange-100 text-orange-800' },
  { id: 'openai', slug: 'openai', label: 'OpenAI', displayName: 'OpenAI', badge: 'bg-emerald-100 text-emerald-800' },
  { id: 'google', slug: 'google', label: 'Google AI', displayName: 'Google Gemini API', badge: 'bg-sky-100 text-sky-800' },
  { id: 'xai', slug: 'xai', label: 'xAI', displayName: 'xAI', badge: 'bg-zinc-200 text-zinc-800' },
  { id: 'deepseek', slug: 'deepseek', label: 'DeepSeek', displayName: 'DeepSeek', badge: 'bg-violet-100 text-violet-800' },
];

const BY_ID = new Map([...PROVIDERS, ...AI_VENDORS].map((p) => [p.id, p]));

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

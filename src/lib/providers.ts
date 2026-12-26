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
  /**
   * Tailwind classes for the provider badge, including its dark: pair. Each
   * badge is at least 4.5:1 in both themes and visibly distinct from the
   * others: pale -100 tints, deeper -200 tints and solid fills alternate so
   * neighbouring hues (blue/indigo, cyan/teal, red/rose…) don't collide.
   */
  badge: string;
}

export const PROVIDERS: readonly ProviderMeta[] = [
  { id: 'aws', slug: 'aws', label: 'AWS', displayName: 'AWS', badge: 'bg-orange-100 text-orange-900 dark:bg-orange-400/20 dark:text-orange-300' },
  { id: 'azure', slug: 'azure', label: 'Azure', displayName: 'Azure', badge: 'bg-blue-100 text-blue-800 dark:bg-blue-400/20 dark:text-blue-300' },
  { id: 'gcp', slug: 'gcp', label: 'GCP', displayName: 'Google Cloud', badge: 'bg-green-100 text-green-800 dark:bg-green-400/20 dark:text-green-300' },
  { id: 'oci', slug: 'oracle-cloud', label: 'OCI', displayName: 'Oracle Cloud', badge: 'bg-red-100 text-red-800 dark:bg-red-400/20 dark:text-red-300' },
  { id: 'ovh', slug: 'ovh', label: 'OVH', displayName: 'OVHcloud', badge: 'bg-indigo-800 text-white dark:bg-indigo-600' },
  { id: 'scaleway', slug: 'scaleway', label: 'Scaleway', displayName: 'Scaleway', badge: 'bg-purple-200 text-purple-900 dark:bg-purple-400/30 dark:text-purple-300' },
  { id: 'vultr', slug: 'vultr', label: 'Vultr', displayName: 'Vultr', badge: 'bg-cyan-100 text-cyan-900 dark:bg-cyan-400/20 dark:text-cyan-300' },
  { id: 'vast', slug: 'vast-ai', label: 'Vast.ai', displayName: 'Vast.ai', badge: 'bg-pink-200 text-pink-900 dark:bg-pink-400/30 dark:text-pink-300' },
  { id: 'noderings', slug: 'noderings', label: 'NodeRings', displayName: 'NodeRings (marketplace)', badge: 'bg-pink-700 text-white' },
  { id: 'linode', slug: 'akamai-linode', label: 'Linode', displayName: 'Akamai (Linode)', badge: 'bg-teal-200 text-teal-900 dark:bg-teal-300 dark:text-teal-950' },
  { id: 'cherry', slug: 'cherry-servers', label: 'Cherry', displayName: 'Cherry Servers', badge: 'bg-fuchsia-700 text-white' },
  { id: 'verda', slug: 'verda', label: 'Verda', displayName: 'Verda (DataCrunch)', badge: 'bg-lime-200 text-lime-900 dark:bg-lime-400/30 dark:text-lime-300' },
  { id: 'ibm', slug: 'ibm-cloud', label: 'IBM', displayName: 'IBM Cloud', badge: 'bg-slate-700 text-slate-50 dark:bg-slate-400 dark:text-slate-950' },
  { id: 'kamatera', slug: 'kamatera', label: 'Kamatera', displayName: 'Kamatera', badge: 'bg-sky-700 text-white' },
  { id: 'contabo', slug: 'contabo', label: 'Contabo', displayName: 'Contabo', badge: 'bg-yellow-200 text-yellow-900 dark:bg-yellow-400/30 dark:text-yellow-300' },
  { id: 'apidly', slug: 'apidly-cloud', label: 'Apidly', displayName: 'Apidly Cloud', badge: 'bg-emerald-200 text-emerald-900 dark:bg-emerald-400/30 dark:text-emerald-300' },
  { id: 'hetzner', slug: 'hetzner', label: 'Hetzner', displayName: 'Hetzner', badge: 'bg-red-700 text-white' },
];

export const PROVIDER_IDS: readonly string[] = PROVIDERS.map((p) => p.id);

/**
 * First-party AI/LLM API vendors. They appear only in the AI products tab —
 * kept out of PROVIDERS so they get no compute landing pages.
 */
export const AI_VENDORS: readonly ProviderMeta[] = [
  { id: 'anthropic', slug: 'anthropic', label: 'Anthropic', displayName: 'Anthropic', badge: 'bg-amber-700 text-white' },
  { id: 'openai', slug: 'openai', label: 'OpenAI', displayName: 'OpenAI', badge: 'bg-emerald-700 text-white' },
  { id: 'google', slug: 'google', label: 'Google AI', displayName: 'Google Gemini API', badge: 'bg-blue-700 text-white' },
  { id: 'xai', slug: 'xai', label: 'xAI', displayName: 'xAI', badge: 'bg-zinc-900 text-zinc-50 dark:bg-zinc-100 dark:text-zinc-900' },
  { id: 'deepseek', slug: 'deepseek', label: 'DeepSeek', displayName: 'DeepSeek', badge: 'bg-violet-700 text-white' },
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

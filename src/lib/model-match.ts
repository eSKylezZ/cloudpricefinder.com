/**
 * "Same model, many hosts": match LLM price records from different hosts
 * (Bedrock, Vertex AI, Azure, OCI, OVHcloud, Scaleway, Verda, first-party
 * vendor APIs…) to one canonical model, then pick one price per host.
 *
 * Every host spells models its own way — "Llama 3.3 70B", "Meta-Llama-3_3-
 * 70B-Instruct", "meta.llama3-3-70b-instruct-v1:0", "gpt-oss-120B", "GPT-5
 * 5.4" (Azure for gpt-5.4) — so `canonicalModelKey` reduces a name to its
 * identifying tokens: model line, version, size and variant words. Anything
 * that changes the model (version, size, Flash vs Flash-Lite, Thinking,
 * Safeguard, Mini/Nano/Pro…) stays in the key; only packaging noise (vendor
 * prefixes, separators, "instruct"/"it" tuning suffixes, Bedrock "-v1:0",
 * snapshot date stamps, "preview") is dropped.
 *
 * Pure functions only — the page reads data/products at build time.
 */

/** The subset of a data/products/<provider>/ai.json record used here. */
export interface AiModelRecord {
  provider: string;
  type?: string;
  instanceType: string;
  modelName?: string | null;
  family?: string | null;
  pricePerMInputTokens?: number | null;
  pricePerMOutputTokens?: number | null;
  pricePerMCachedInputTokens?: number | null;
  contextWindowK?: number | null;
  regions?: string[];
  pricingModel?: string;
  lastUpdated?: string;
}

/**
 * - `standard`: a normal on-demand token price.
 * - `cached-input`: Azure lists the cached-input price as its own row ("GPT 5.1 cd").
 * - `excluded`: priority / provisioned / long-context-only rows, or rows that
 *   aren't a single model (Bedrock "Global CRIS" lines).
 */
export type RecordRole = 'standard' | 'cached-input' | 'excluded';

export interface ModelKey {
  /** Stable canonical key, e.g. "llama-3-3-70b". Empty when the name is unusable. */
  key: string;
  /** Cleaned human-readable name from this record. */
  displayName: string;
  /** Snapshot date stamp found in the name ("0528", "2507"), if any. */
  snapshot: string | null;
  role: RecordRole;
}

/** Vendor / org prefixes that some hosts put in front of the model name. */
const VENDOR_PREFIXES = new Set([
  'meta', 'openai', 'anthropic', 'google', 'mistralai', 'nvidia', 'microsoft', 'xai', 'zai',
  'zhipu', 'zhipuai', 'thudm', 'moonshot', 'moonshotai', 'alibaba', 'amazon', 'ibm',
]);

/** Packaging words that never change which model it is. */
const NOISE_TOKENS = new Set(['instruct', 'it', 'hf', 'fp8', 'bf16', 'preview', 'shortco']);

/** Rows that are not the standard on-demand price for a single model. */
const EXCLUDE_TOKENS = new Set(['pp', 'priority', 'longco', 'cris', 'provisioned', 'ptu', 'batch']);

/** Azure's separate cached-input rows end in one of these. */
const CACHED_TOKENS = new Set(['cd', 'cchd', 'ccchd', 'cached']);

/** "0528" (MMDD), "2507" (YYMM), "20250514", "05052026". */
function isDateStamp(tok: string): boolean {
  if (/^\d{8}$/.test(tok) || /^\d{6}$/.test(tok)) return true;
  if (!/^\d{4}$/.test(tok)) return false;
  const a = Number(tok.slice(0, 2));
  const b = Number(tok.slice(2));
  const mmdd = a >= 1 && a <= 12 && b >= 1 && b <= 31;
  const yymm = a >= 23 && a <= 30 && b >= 1 && b <= 12;
  return mmdd || yymm;
}

/** Human-readable name: no emoji, aliases in parentheses, or comma-joined lists. */
export function cleanDisplayName(raw: string): string {
  let s = raw.replace(/[^\x20-\x7e]/g, '');
  s = s.split(',')[0];
  s = s.replace(/\(([^)]*)\)/g, (_m, inner: string) => (/^\s*\d+(\.\d+)?\s*[bmk]\s*$/i.test(inner) ? inner : ''));
  // Azure prefixes every GPT-5.x deployment with "GPT-5 " ("GPT-5 5.4" = gpt-5.4).
  s = s.replace(/^gpt-5 (?=5(\.\d+)?\b)/i, 'GPT-');
  return s.replace(/\s+/g, ' ').trim();
}

export function canonicalModelKey(record: Pick<AiModelRecord, 'modelName' | 'instanceType'>): ModelKey {
  const raw = (record.modelName || record.instanceType || '').trim();
  const displayName = cleanDisplayName(raw);
  let s = displayName.toLowerCase();

  // Bedrock / Hugging Face style ids: "us.meta.llama3-3-70b-instruct-v1:0", "meta-llama/Llama-3.3-70B".
  s = s.replace(/^[^/\s]+\//, '');
  s = s.replace(/^(us|eu|apac|ap|global|jp|au|ca|us-gov)\.(?=[a-z])/, '');
  s = s.replace(/-v\d+(:\d+)?$/, '').replace(/:\d+$/, '');
  s = s.replace(/^([a-z0-9-]+)\.(?=[a-z])/, (m, vendor: string) => (VENDOR_PREFIXES.has(vendor) ? '' : m));

  // "3.0" == "3" (Ministral 3B 3.0, Gemini 2.0 Flash / gemini-2-0-flash).
  s = s.replace(/(\d)\.0(?![\d.a-z])/g, '$1').replace(/(\d)-0(?=$|[-\s])/g, '$1');

  // Glued words: "qwen3" -> "qwen 3", "gpt4o" -> "gpt 4o", "v4.1flash" -> "v4.1 flash".
  s = s.replace(/\b([a-z]{3,})(\d)/g, '$1 $2').replace(/(\d)([a-z]{3,})/g, '$1 $2');
  // Moonshot: "Kimi K3.1" == "Kimi 3.1".
  s = s.replace(/\bkimi[\s-]+k(?=\d)/g, 'kimi ');

  let tokens = s.split(/[^a-z0-9]+/).filter(Boolean);

  let role: RecordRole = 'standard';
  if (tokens.some((t) => EXCLUDE_TOKENS.has(t))) role = 'excluded';
  else if (tokens.length > 1 && CACHED_TOKENS.has(tokens[tokens.length - 1])) {
    role = 'cached-input';
    tokens = tokens.slice(0, -1);
  }

  let snapshot: string | null = null;
  tokens = tokens.filter((t, i) => {
    if (i > 0 && isDateStamp(t)) {
      snapshot ??= t;
      return false;
    }
    if (NOISE_TOKENS.has(t)) return false;
    // "Llama 2 Chat" == "Llama 2", but "chat-latest" is its own model.
    if (t === 'chat' && tokens[i + 1] !== 'latest') return false;
    return true;
  });

  while (tokens.length > 1 && VENDOR_PREFIXES.has(tokens[0])) tokens.shift();
  if (tokens[0] === 'z' && tokens[1] === 'ai' && tokens.length > 2) tokens = tokens.slice(2);

  // Active-parameter tokens ("A22B") are implied by the total size ("235B").
  if (tokens.some((t) => /^\d+b$/.test(t))) tokens = tokens.filter((t) => !/^a\d+b$/.test(t));
  // Llama 4 Maverick / Scout are named variants; "17B" / "16E" is redundant.
  if (tokens.includes('maverick') || tokens.includes('scout')) tokens = tokens.filter((t) => !/^\d+[be]$/.test(t));

  return { key: tokens.join('-'), displayName, snapshot, role };
}

// ── Display names ──────────────────────────────────────────────────────────

/** Brand spellings for words that hosts often write in lowercase or ALL CAPS. */
const WORD_CASE: Record<string, string> = {
  deepseek: 'DeepSeek', minimax: 'MiniMax', glm: 'GLM', gpt: 'GPT', grok: 'Grok', llama: 'Llama', gemma: 'Gemma',
  gemini: 'Gemini', qwen: 'Qwen', kimi: 'Kimi', mistral: 'Mistral', ministral: 'Ministral', magistral: 'Magistral',
  devstral: 'Devstral', codestral: 'Codestral', pixtral: 'Pixtral', mixtral: 'Mixtral', claude: 'Claude',
  nemotron: 'Nemotron', phi: 'Phi', er: 'ER', vl: 'VL', moe: 'MoE', oss: 'oss',
};

/** OpenAI writes its size words in lowercase: "GPT-5.4 mini", "GPT-5 pro". */
const OPENAI_LOWER = new Set(['mini', 'nano', 'pro']);

/**
 * One consistent, human-readable spelling of a model name, whichever host it
 * came from: "deepseek-v4-flash-0731" -> "DeepSeek V4 Flash",
 * "Qwen3 235b-a22b-instruct-2507" -> "Qwen3 235B A22B", "gpt-5.4-mini" ->
 * "GPT-5.4 mini", "Meta-Llama-3_3-70B-Instruct" -> "Llama 3.3 70B".
 *
 * Follows each maker's own style (OpenAI "gpt-oss-120b" / "o3-pro", Qwen's
 * glued "Qwen3.6", Moonshot "Kimi K3.1", Google "Flash-Lite"). Packaging
 * noise and snapshot date stamps are dropped; the stamp is returned so a
 * caller can add it back when two models would otherwise share a name.
 */
export function formatModelName(raw: string): { name: string; snapshot: string | null } {
  let s = cleanDisplayName(raw);
  s = s.replace(/^[^/\s]+\//, '');
  s = s.replace(/^(us|eu|apac|ap|global|jp|au|ca|us-gov)\.(?=[a-z])/i, '');
  s = s.replace(/-v\d+(:\d+)?$/i, '').replace(/:\d+$/, '');
  s = s.replace(/^([a-z0-9-]+)\.(?=[a-z])/i, (m, vendor: string) => (VENDOR_PREFIXES.has(vendor.toLowerCase()) ? '' : m));
  s = s.replace(/(\d)_(\d)/g, '$1.$2'); // "Llama-3_3" -> "Llama-3.3"
  s = s.replace(/(\d)([a-z]{3,})/gi, '$1 $2'); // "V4.1Flash" -> "V4.1 Flash"

  // Split glued word + version ("qwen3.6", "Grok4", "nemotron3"); Qwen is re-glued below.
  let tokens = s
    .split(/[\s_-]+/)
    .filter(Boolean)
    .flatMap((t) => {
      const m = /^([a-z]{3,})(\d[\d.]*)$/i.exec(t);
      return m ? [m[1], m[2]] : [t];
    });

  let snapshot: string | null = null;
  tokens = tokens.filter((t, i) => {
    const lower = t.toLowerCase();
    if (i > 0 && isDateStamp(t)) {
      snapshot ??= t;
      return false;
    }
    if (NOISE_TOKENS.has(lower)) return false;
    if (lower === 'chat' && tokens[i + 1]?.toLowerCase() !== 'latest') return false;
    return true;
  });
  while (tokens.length > 1 && VENDOR_PREFIXES.has(tokens[0].toLowerCase())) tokens.shift();
  const lowers = tokens.map((t) => t.toLowerCase());
  if (lowers.includes('maverick') || lowers.includes('scout')) tokens = tokens.filter((t) => !/^\d+[be]$/i.test(t));
  if (!tokens.length) return { name: cleanDisplayName(raw), snapshot };

  const first = tokens[0].toLowerCase();
  // OpenAI open-weight and o-series ids are written in lowercase with hyphens.
  if ((first === 'gpt' && tokens[1]?.toLowerCase() === 'oss') || /^o\d+$/.test(first)) {
    return { name: tokens.map((t) => t.toLowerCase()).join('-'), snapshot };
  }

  const isGpt = first === 'gpt' && /^\d/.test(tokens[1] ?? '');
  const cased = tokens.map((t) => {
    const lower = t.toLowerCase();
    if (WORD_CASE[lower]) return WORD_CASE[lower];
    if (/^\d+(\.\d+)?[bmkt]$/i.test(t)) return t.toUpperCase(); // 24b -> 24B
    if (/^[ae]\d+(\.\d+)?b$/i.test(t)) return t.toUpperCase(); // a22b -> A22B, e2b -> E2B
    if (/^[a-z]\d+(\.\d+)*$/i.test(t)) return t.toUpperCase(); // v4 -> V4, k3.1 -> K3.1, m2 -> M2
    if (isGpt && OPENAI_LOWER.has(lower)) return lower;
    if (/^[a-z]{2,}$/.test(t)) return t.charAt(0).toUpperCase() + t.slice(1);
    return t;
  });

  const out: string[] = [];
  for (let i = 0; i < cased.length; i++) {
    const t = cased[i];
    const next = cased[i + 1];
    if (i === 0 && isGpt) {
      out.push(`GPT-${next}`); // "GPT-5.4", "GPT-4o"
      i++;
    } else if (t === 'Qwen' && next && /^\d/.test(next)) {
      out.push(`Qwen${next}`); // "Qwen3.6"
      i++;
    } else if (t === 'Kimi' && next && /^\d/.test(next)) {
      out.push('Kimi', `K${next}`); // "Kimi 3.1" -> "Kimi K3.1"
      i++;
    } else if (t === 'Flash' && next === 'Lite') {
      out.push('Flash-Lite');
      i++;
    } else {
      out.push(t);
    }
  }
  return { name: out.join(' '), snapshot };
}

// ── Hosts ──────────────────────────────────────────────────────────────────

const HOST_NAMES: Record<string, string> = {
  aws: 'AWS Bedrock',
  gcp: 'Vertex AI',
  azure: 'Azure OpenAI',
  oci: 'OCI Generative AI',
  ovh: 'OVHcloud AI Endpoints',
  scaleway: 'Scaleway Generative APIs',
  verda: 'Verda Inference',
  hetzner: 'Hetzner Inference API',
  anthropic: 'Anthropic API',
  openai: 'OpenAI API',
  google: 'Google Gemini API',
  xai: 'xAI API',
  deepseek: 'DeepSeek API',
};

/** Product name of a provider's model-serving API ("AWS Bedrock", "Anthropic API"). */
export function hostName(provider: string): string {
  return HOST_NAMES[provider] ?? `${provider.charAt(0).toUpperCase()}${provider.slice(1)} API`;
}

/** Whose name to show for a model: first-party vendors, then the cleanest host spellings. */
const FIRST_PARTY = new Set(['anthropic', 'openai', 'google', 'xai', 'deepseek']);
const NAME_PREFERENCE = ['anthropic', 'openai', 'google', 'xai', 'deepseek', 'gcp', 'oci', 'verda', 'aws', 'scaleway', 'ovh', 'hetzner', 'azure'];

// ── Vendors (page grouping) ────────────────────────────────────────────────

const VENDOR_RULES: Array<[RegExp, string]> = [
  [/^claude-/, 'Anthropic Claude'],
  [/^gpt-oss-/, 'OpenAI open-weight'],
  [/^(gpt|o\d|codex|chatgpt)(-|$)/, 'OpenAI'],
  [/^gemini-/, 'Google Gemini'],
  [/^gemma-/, 'Google Gemma'],
  [/^llama-/, 'Meta Llama'],
  [/^(deepseek|mai-ds)-/, 'DeepSeek'],
  [/^grok-/, 'xAI Grok'],
  [/^qwen-/, 'Qwen'],
  [/^(mistral|ministral|magistral|devstral|codestral|voxtral|pixtral|mixtral)(-|$)/, 'Mistral'],
  [/^glm-/, 'Zhipu GLM'],
  [/^kimi-/, 'Moonshot Kimi'],
  [/^minimax-/, 'MiniMax'],
  [/^nemotron-/, 'NVIDIA Nemotron'],
  [/^phi-/, 'Microsoft Phi'],
];

/** Display order of vendor groups on the page. */
export const VENDOR_ORDER = [
  'Anthropic Claude', 'OpenAI', 'OpenAI open-weight', 'Google Gemini', 'Google Gemma', 'Meta Llama',
  'DeepSeek', 'xAI Grok', 'Qwen', 'Mistral', 'Zhipu GLM', 'Moonshot Kimi', 'MiniMax', 'NVIDIA Nemotron',
  'Microsoft Phi', 'Other',
];

export function modelVendor(key: string): string {
  return VENDOR_RULES.find(([re]) => re.test(key))?.[1] ?? 'Other';
}

/** Short maker name for filters: "Anthropic Claude" -> "Anthropic", "Zhipu GLM" -> "GLM". */
const VENDOR_MAKER: Record<string, string> = {
  'Anthropic Claude': 'Anthropic', OpenAI: 'OpenAI', 'OpenAI open-weight': 'OpenAI', 'Google Gemini': 'Google',
  'Google Gemma': 'Google', 'Meta Llama': 'Meta', DeepSeek: 'DeepSeek', 'xAI Grok': 'xAI', Qwen: 'Qwen',
  Mistral: 'Mistral', 'Zhipu GLM': 'GLM', 'Moonshot Kimi': 'Kimi', MiniMax: 'MiniMax', 'NVIDIA Nemotron': 'NVIDIA',
  'Microsoft Phi': 'Microsoft',
};

export function vendorMaker(vendor: string): string {
  return VENDOR_MAKER[vendor] ?? 'Other';
}

// ── Grouping ───────────────────────────────────────────────────────────────

/** Blended $/M tokens assuming 3 input tokens per output token. */
export const BLEND_INPUT_RATIO = 3;
export function blendedPrice(input: number, output: number): number {
  return (BLEND_INPUT_RATIO * input + output) / (BLEND_INPUT_RATIO + 1);
}

export interface HostOffer {
  provider: string;
  host: string;
  /** The host's own name for the model. */
  name: string;
  input: number;
  output: number;
  cached: number | null;
  blended: number;
  contextK: number | null;
  /** Percent above the cheapest host's blended price (0 for the cheapest). */
  vsCheapestPct: number;
  lastUpdated: string | null;
}

export interface ModelGroup {
  key: string;
  displayName: string;
  vendor: string;
  /** Short maker name ("Anthropic", "GLM"), see `vendorMaker`. */
  maker: string;
  /** Sorted cheapest first (blended price). */
  offers: HostOffer[];
}

interface Candidate {
  rec: AiModelRecord;
  mk: ModelKey;
  blended: number;
}

const median = (xs: number[]): number => {
  const s = [...xs].sort((a, b) => a - b);
  const m = s.length >> 1;
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
};

/**
 * One price per host, chosen from that host's rows for the model:
 *
 * 1. Only standard on-demand rows (priority, provisioned, long-context-only
 *    and Bedrock CRIS rows are excluded; Azure "cd" rows feed the cached price).
 * 2. If the host lists several snapshots (Azure "DeepSeek V4 Flash" and
 *    "… 0731"), keep the snapshot most other hosts carry.
 * 3. Bedrock publishes several unlabeled rows per model (regional prices plus
 *    discounted Flex-style tiers). With 3+ rows, rows under 60% of the median
 *    are treated as a discounted tier and skipped.
 * 4. Of what's left, the cheapest blended price wins — e.g. Azure Global over
 *    Data Zone / Regional deployments.
 */
function pickForHost(cands: Candidate[], snapshotVotes: Map<string, number>): Candidate {
  let pool = cands;
  const snaps = new Set(pool.map((c) => c.mk.snapshot ?? ''));
  if (snaps.size > 1) {
    const best = Math.max(...[...snaps].map((s) => snapshotVotes.get(s) ?? 0));
    pool = pool.filter((c) => (snapshotVotes.get(c.mk.snapshot ?? '') ?? 0) === best);
  }
  if (pool.length >= 3) {
    const floor = 0.6 * median(pool.map((c) => c.blended));
    pool = pool.filter((c) => c.blended >= floor);
  }
  return [...pool].sort(
    (a, b) => a.blended - b.blended || (b.rec.regions?.length ?? 0) - (a.rec.regions?.length ?? 0),
  )[0];
}

/**
 * Group AI price records by canonical model and keep models served by at
 * least `minHosts` different providers.
 */
export function groupModelsByHost(records: AiModelRecord[], minHosts = 2): ModelGroup[] {
  const standard = new Map<string, Map<string, Candidate[]>>();
  const cachedRows = new Map<string, number>();

  for (const rec of records) {
    if (rec.type && rec.type !== 'ai-model') continue;
    if (rec.pricingModel && rec.pricingModel !== 'on-demand') continue;
    const mk = canonicalModelKey(rec);
    if (!mk.key || mk.role === 'excluded') continue;
    const input = rec.pricePerMInputTokens;
    if (mk.role === 'cached-input') {
      if (input != null && input > 0) {
        const id = `${mk.key}|${rec.provider}`;
        cachedRows.set(id, Math.min(cachedRows.get(id) ?? Infinity, input));
      }
      continue;
    }
    const output = rec.pricePerMOutputTokens;
    // Token-priced chat models only: embeddings/OCR (no output price) don't compare.
    if (input == null || output == null || !(input > 0) || !(output > 0)) continue;
    const byHost = standard.get(mk.key) ?? new Map<string, Candidate[]>();
    standard.set(mk.key, byHost);
    const list = byHost.get(rec.provider) ?? [];
    list.push({ rec, mk, blended: blendedPrice(input, output) });
    byHost.set(rec.provider, list);
  }

  const groups: ModelGroup[] = [];
  const snapshots = new Map<ModelGroup, string | null>();
  for (const [key, byHost] of standard) {
    if (byHost.size < minHosts) continue;

    const snapshotVotes = new Map<string, number>();
    for (const cands of byHost.values()) {
      for (const s of new Set(cands.map((c) => c.mk.snapshot ?? ''))) snapshotVotes.set(s, (snapshotVotes.get(s) ?? 0) + 1);
    }

    const picks = [...byHost.entries()].map(([provider, cands]) => ({ provider, c: pickForHost(cands, snapshotVotes) }));
    const cheapest = Math.min(...picks.map((p) => p.c.blended));
    const offers: HostOffer[] = picks
      .map(({ provider, c }) => ({
        provider,
        host: hostName(provider),
        name: c.mk.displayName,
        input: c.rec.pricePerMInputTokens!,
        output: c.rec.pricePerMOutputTokens!,
        cached: c.rec.pricePerMCachedInputTokens ?? cachedRows.get(`${key}|${provider}`) ?? null,
        blended: c.blended,
        contextK: c.rec.contextWindowK ?? null,
        vsCheapestPct: cheapest > 0 ? (c.blended / cheapest - 1) * 100 : 0,
        lastUpdated: c.rec.lastUpdated ?? null,
      }))
      .sort((a, b) => a.blended - b.blended || a.host.localeCompare(b.host));

    // Start from the vendor's own spelling; otherwise prefer a readable "Title
    // Case" name over a lowercase id ("Qwen3 Next 80B A3B" over
    // "qwen3-next-80b-a3b"), then normalise it with `formatModelName`.
    const rank = (o: HostOffer) => {
      const i = NAME_PREFERENCE.indexOf(o.provider);
      const pref = i === -1 ? NAME_PREFERENCE.length : i;
      const unreadable = (/\s/.test(o.name) ? 0 : 1) + (/[A-Z]/.test(o.name) ? 0 : 1);
      // Azure names are billing-meter labels ("gpt 4o mini 0718"): last resort.
      if (FIRST_PARTY.has(o.provider)) return pref;
      return (o.provider === 'azure' ? 400 : 100 * (1 + unreadable)) + pref;
    };
    const namer = [...offers].sort((a, b) => rank(a) - rank(b))[0];
    const { name: displayName, snapshot } = formatModelName(namer.name);
    const vendor = modelVendor(key);
    const group: ModelGroup = { key, displayName, vendor, maker: vendorMaker(vendor), offers };
    groups.push(group);
    snapshots.set(group, snapshot);
  }

  // Date stamps only where two different models would otherwise share a name.
  const nameCount = new Map<string, number>();
  for (const g of groups) nameCount.set(g.displayName, (nameCount.get(g.displayName) ?? 0) + 1);
  for (const g of groups) {
    const snap = snapshots.get(g);
    if ((nameCount.get(g.displayName) ?? 0) > 1 && snap) g.displayName = `${g.displayName} ${snap}`;
  }

  return groups.sort((a, b) => {
    const va = VENDOR_ORDER.indexOf(a.vendor);
    const vb = VENDOR_ORDER.indexOf(b.vendor);
    return va - vb || b.offers.length - a.offers.length || a.displayName.localeCompare(b.displayName, 'en', { numeric: true });
  });
}

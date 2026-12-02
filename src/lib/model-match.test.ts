import { describe, expect, it } from 'vitest';
import { blendedPrice, canonicalModelKey, formatModelName, groupModelsByHost, hostName, modelVendor, vendorMaker, type AiModelRecord } from './model-match';

const key = (modelName: string, instanceType = '') => canonicalModelKey({ modelName, instanceType }).key;

const rec = (provider: string, modelName: string, input: number, output: number, over: Partial<AiModelRecord> = {}): AiModelRecord => ({
  provider,
  type: 'ai-model',
  instanceType: modelName.toLowerCase(),
  modelName,
  pricePerMInputTokens: input,
  pricePerMOutputTokens: output,
  regions: ['global'],
  pricingModel: 'on-demand',
  ...over,
});

describe('canonicalModelKey — same model, different spellings', () => {
  it('Llama 3.3 70B across hosts and Bedrock ids', () => {
    const k = 'llama-3-3-70b';
    expect(key('Llama 3.3 70B')).toBe(k); // Vertex AI / Azure
    expect(key('Meta-Llama-3_3-70B-Instruct')).toBe(k); // OVHcloud
    expect(key('llama-3.3-70b-instruct')).toBe(k); // Scaleway
    expect(key('Llama 3.3 70B Instruct')).toBe(k);
    expect(key('', 'meta.llama3-3-70b-instruct-v1:0')).toBe(k); // Bedrock model id
    expect(key('', 'us.meta.llama3-3-70b-instruct-v1:0')).toBe(k); // Bedrock cross-region profile
    expect(key('meta-llama/Llama-3.3-70B-Instruct')).toBe(k); // Hugging Face id
  });

  it('gpt-oss with any separator or case', () => {
    expect(key('gpt-oss-120b')).toBe('gpt-oss-120b');
    expect(key('GPT OSS 120B')).toBe('gpt-oss-120b');
    expect(key('gpt-oss-120B')).toBe('gpt-oss-120b'); // Azure
  });

  it('Claude names and ids', () => {
    expect(key('Claude Sonnet 5.5')).toBe('claude-sonnet-5-5');
    expect(key('', 'claude-sonnet-5-5')).toBe('claude-sonnet-5-5');
    expect(key('', 'anthropic.claude-sonnet-5-5-v1:0')).toBe('claude-sonnet-5-5');
  });

  it("Azure's \"GPT-5 5.x\" deployment names and OpenAI's context-length suffix", () => {
    expect(key('GPT-5 5.4')).toBe('gpt-5-4');
    expect(key('gpt-5.4 (<272K context length)')).toBe('gpt-5-4');
    expect(key('GPT-5 5.4 mini')).toBe('gpt-5-4-mini');
    expect(key('GPT-5 5.5 ShortCo')).toBe(key('gpt-5.5 (<272K context length)'));
    expect(key('gpt 4.1 mini')).toBe(key('gpt-4.1-mini'));
  });

  it('glued words and version formats (3.3 / 3-3 / 3_3, qwen3, 1flash)', () => {
    expect(key('Qwen3.5-397B-A17B')).toBe(key('qwen3.5-397b-a17b'));
    expect(key('Qwen3.5-397B-A17B')).toBe('qwen-3-5-397b');
    expect(key('nemotron3-nano-30b')).toBe(key('NVIDIA Nemotron 3 Nano 30B A3B'));
    expect(key('DeepSeek V4.1Flash 1017')).toBe(key('DeepSeek-V4.1-Flash-1017'));
    expect(key('Grok4 Fast')).toBe('grok-4-fast');
    expect(key('Ministral 3B 3.0')).toBe(key('Ministral 3B 3'));
    expect(key('', 'gemini-2-0-flash')).toBe(key('Gemini 2.0 Flash'));
  });

  it('drops tuning suffixes, active-param counts and date stamps', () => {
    expect(key('gemma-4-26b-a4b-it')).toBe(key('Gemma 4 26B A4B'));
    expect(key('Qwen3 235b-a22b-instruct-2507')).toBe(key('Qwen3 235B A22B 2507'));
    expect(key('Mistral-Small-3.2-24B-Instruct-2506')).toBe('mistral-small-3-2-24b');
    expect(key('gpt 4o mini 0718')).toBe(key('gpt-4o-mini'));
    expect(key('DeepSeek R1 0528')).toBe(key('DeepSeek R1'));
    expect(canonicalModelKey({ modelName: 'DeepSeek R1 0528', instanceType: '' }).snapshot).toBe('0528');
  });

  it('cleans display aliases (emoji, parenthesised nicknames, comma lists)', () => {
    expect(key('Gemini 3.1 Flash Image (Nano Banana 2) 🍌')).toBe(key('Gemini 3.1 Flash Image'));
    expect(key('Gemini 3.8 Live, Gemini 3.8 Live Extended Thinking, and Gemini 3.1 Flash Live Preview')).toBe('gemini-3-8-live');
    expect(key('Gemini 3.1 Pro Preview')).toBe(key('Gemini 3.1 Pro'));
    expect(key('Llama 2 Chat (13B)')).toBe('llama-2-13b');
  });

  it('Kimi K3.1 == Kimi 3.1; Llama 4 Maverick 17B == Llama 4 Maverick', () => {
    expect(key('Kimi K3.1 Pro')).toBe(key('Kimi 3.1 Pro'));
    expect(key('Llama 4 Maverick 17B')).toBe(key('Llama 4 Maverick'));
  });
});

describe('canonicalModelKey — different models stay apart', () => {
  it.each([
    ['Llama 3.1 70B', 'Llama 3.3 70B'],
    ['Llama 3.1 405B', 'Llama 3.1 70B'],
    ['gpt-oss-20b', 'gpt-oss-120b'],
    ['GPT OSS Safeguard 20B', 'gpt-oss-20b'],
    ['Gemini 2.5 Flash', 'Gemini 2.5 Flash-Lite'],
    ['Gemini 2.5 Flash', 'Gemini 2.5 Flash Live'],
    ['Gemini 3.1 Flash Image', 'Gemini 3.1 Flash-Lite Image'],
    ['Gemini 3 Flash', 'Gemini 3.1 Flash-Lite'],
    ['Claude Sonnet 4', 'Claude Sonnet 4.5'],
    ['Claude Sonnet 4.5', 'Claude Sonnet 5.5'],
    ['Claude Opus 5', 'Claude Opus 5.5'],
    ['gpt-5.4', 'gpt-5.4-mini'],
    ['gpt-5.4-mini', 'gpt-5.4-nano'],
    ['gpt-5', 'GPT-5 chat-latest 05052026'],
    ['Qwen3-Next-80b-A3B-Instruct', 'Qwen3-Next-80b-A3B-Thinking'],
    ['Qwen3.6-27B', 'qwen3.6-35b-a3b'],
    ['Gemma 4', 'Gemma 4 26B A4B'],
    ['Gemma 4 E2B', 'Gemma 4 31B'],
    ['DeepSeek V4.1-1017', 'DeepSeek V4.1-Flash'],
    ['deepseek-v4-flash-0731', 'deepseek-v4.1-flash-1017'],
    ['GLM 4.7', 'GLM 4.7 Flash'],
    ['Kimi K2 Thinking', 'Kimi K2.5'],
    ['Grok 4.2', 'grok-4.20-0309-reasoning'],
    ['grok-4.20-0309-reasoning', 'grok-4.20-0309-non-reasoning'],
    ['Minimax M2', 'Minimax M2.1'],
    ['DeepSeek V3.2', 'DeepSeek V3.2 SP'],
  ])('%s ≠ %s', (a, b) => {
    expect(key(a)).not.toBe(key(b));
  });
});

describe('canonicalModelKey — record roles', () => {
  const role = (name: string) => canonicalModelKey({ modelName: name, instanceType: '' }).role;
  it('flags Azure cached-input rows and strips the marker', () => {
    expect(role('GPT 5.1 cd')).toBe('cached-input');
    expect(key('GPT 5.1 cd')).toBe(key('gpt-5.1'));
    expect(role('gpt-5-codex-ccchd')).toBe('cached-input');
  });
  it('excludes priority, long-context and Bedrock CRIS rows', () => {
    expect(role('GPT-5 5.4 pp')).toBe('excluded');
    expect(role('GPT-5 5.4 longco')).toBe('excluded');
    expect(role('Grok 4.7 Priority')).toBe('excluded');
    expect(role('Global CRIS')).toBe('excluded');
    expect(role('gpt-oss-120b')).toBe('standard');
  });
});

describe('formatModelName — one consistent spelling', () => {
  const name = (raw: string) => formatModelName(raw).name;
  it.each([
    ['gpt-5.4', 'GPT-5.4'],
    ['gpt-5.4-mini', 'GPT-5.4 mini'],
    ['GPT-5.4 mini', 'GPT-5.4 mini'],
    ['gpt 4o mini 0718', 'GPT-4o mini'],
    ['gpt-5-pro', 'GPT-5 pro'],
    ['GPT-5.5 ShortCo', 'GPT-5.5'],
    ['o3', 'o3'],
    ['o3-pro', 'o3-pro'],
    ['gpt-oss-120B', 'gpt-oss-120b'],
    ['grok-4.3', 'Grok 4.3'],
    ['Grok 4.2', 'Grok 4.2'],
    ['deepseek-v4-flash-0731', 'DeepSeek V4 Flash'],
    ['deepseek-v4-pro', 'DeepSeek V4 Pro'],
    ['DeepSeek V4.1Flash 1017', 'DeepSeek V4.1 Flash'],
    ['DeepSeek R1 0528', 'DeepSeek R1'],
    ['DeepSeek v3.2', 'DeepSeek V3.2'],
    ['Qwen3 235b-a22b-instruct-2507', 'Qwen3 235B A22B'],
    ['Qwen3 coder-480b-a35b-instruct', 'Qwen3 Coder 480B A35B'],
    ['qwen3.6-35b-a3b', 'Qwen3.6 35B A3B'],
    ['Qwen3-Next-80b-A3B-Instruct', 'Qwen3 Next 80B A3B'],
    ['Mistral-Small-3.2-24B-Instruct-2506', 'Mistral Small 3.2 24B'],
    ['Meta-Llama-3_3-70B-Instruct', 'Llama 3.3 70B'],
    ['Llama 4 Maverick 17B Instruct', 'Llama 4 Maverick'],
    ['gemma-4-26b-a4b-it', 'Gemma 4 26B A4B'],
    ['Gemini 2.5 Flash Lite', 'Gemini 2.5 Flash-Lite'],
    ['Gemini 3 Flash Preview', 'Gemini 3 Flash'],
    ['GLM-4.7', 'GLM 4.7'],
    ['glm-5.3', 'GLM 5.3'],
    ['Kimi 3.1 Pro', 'Kimi K3.1 Pro'],
    ['Kimi K2 Thinking', 'Kimi K2 Thinking'],
    ['Minimax M2', 'MiniMax M2'],
    ['Claude Opus 5.5', 'Claude Opus 5.5'],
  ])('%s -> %s', (raw, expected) => {
    expect(name(raw)).toBe(expected);
  });

  it('returns the dropped snapshot stamp', () => {
    expect(formatModelName('DeepSeek R1 0528').snapshot).toBe('0528');
    expect(formatModelName('DeepSeek R1').snapshot).toBeNull();
  });
});

describe('groupModelsByHost', () => {
  it('normalises display names whichever host spelling is picked', () => {
    const groups = groupModelsByHost([
      rec('scaleway', 'deepseek-v4-flash-0731', 0.43, 0.87),
      rec('azure', 'DeepSeek V4 Flash 0731', 0.44, 1.32),
      rec('gcp', 'Qwen3 235b-a22b-instruct-2507', 0.22, 0.88),
      rec('scaleway', 'qwen3-235b-a22b-instruct-2507', 0.2, 0.8),
      rec('aws', 'Grok 4.3', 3, 15),
      rec('xai', 'grok-4.3', 3, 15),
    ]);
    const names = Object.fromEntries(groups.map((g) => [g.key, g.displayName]));
    expect(names['deepseek-v4-flash']).toBe('DeepSeek V4 Flash');
    expect(names['qwen-3-235b']).toBe('Qwen3 235B A22B');
    expect(names['grok-4-3']).toBe('Grok 4.3');
    expect(groups.find((g) => g.key === 'grok-4-3')?.maker).toBe('xAI');
  });

  it('keeps only models on 2+ hosts and sorts offers cheapest first', () => {
    const groups = groupModelsByHost([
      rec('gcp', 'gpt-oss-120b', 0.09, 0.36),
      rec('scaleway', 'gpt-oss-120b', 0.163221, 0.652884),
      rec('oci', 'gpt-oss-120b', 0.15, 0.6),
      rec('gcp', 'Gemma 4', 0.15, 0.6),
    ]);
    expect(groups.map((g) => g.key)).toEqual(['gpt-oss-120b']);
    const offers = groups[0].offers;
    expect(offers.map((o) => o.provider)).toEqual(['gcp', 'oci', 'scaleway']);
    expect(offers[0].vsCheapestPct).toBe(0);
    expect(offers[1].vsCheapestPct).toBeCloseTo(66.67, 1);
  });

  it('skips Bedrock discounted-tier rows, then takes the cheapest standard row', () => {
    // Real Bedrock rows for gpt-oss-120b: standard, priority-like, flex-like.
    const groups = groupModelsByHost([
      rec('aws', 'gpt-oss-120b', 0.1545, 0.618),
      rec('aws', 'gpt-oss-120b', 0.2704, 1.0815),
      rec('aws', 'gpt-oss-120b', 0.0773, 0.309),
      rec('oci', 'gpt-oss-120b', 0.15, 0.6),
    ]);
    const aws = groups[0].offers.find((o) => o.provider === 'aws')!;
    expect(aws.input).toBe(0.1545);
  });

  it('prefers Azure Global (cheapest) over Data Zone and attaches the cached row', () => {
    const groups = groupModelsByHost([
      rec('azure', 'GPT 5.1', 1.25, 10, { regions: Array(32).fill('r') }),
      rec('azure', 'GPT 5.1', 1.71875, 13.75, { regions: ['a', 'b'] }),
      rec('azure', 'GPT 5.1', 1.5, 12, { regions: ['a', 'b', 'c'] }),
      rec('azure', 'GPT 5.1 cd', 0.125, null as unknown as number),
      rec('azure', 'GPT-5 5.1 pp', 2.5, 20),
      rec('openai', 'gpt-5.1', 1.25, 10, { pricePerMCachedInputTokens: 0.125 }),
    ]);
    expect(groups).toHaveLength(1);
    const azure = groups[0].offers.find((o) => o.provider === 'azure')!;
    expect(azure.input).toBe(1.25);
    expect(azure.cached).toBe(0.125);
    expect(groups[0].displayName).toBe('GPT-5.1'); // first-party spelling, normalised
  });

  it('picks the snapshot other hosts carry when a host lists several', () => {
    const groups = groupModelsByHost([
      rec('azure', 'DeepSeek V4 Flash', 0.19, 0.51),
      rec('azure', 'DeepSeek V4 Flash 0731', 0.44, 1.32),
      rec('scaleway', 'deepseek-v4-flash-0731', 0.435256, 0.870511),
    ]);
    const azure = groups[0].offers.find((o) => o.provider === 'azure')!;
    expect(azure.input).toBe(0.44);
  });

  it('ignores embeddings (no output price) and non-AI records', () => {
    const groups = groupModelsByHost([
      rec('scaleway', 'qwen3-embedding-8b', 0.1, null as unknown as number),
      rec('ovh', 'qwen3-embedding-8b', 0.1, null as unknown as number),
      rec('aws', 'x', 1, 1, { type: 'object-storage' }),
      rec('gcp', 'x', 1, 1),
    ]);
    expect(groups).toEqual([]);
  });
});

describe('helpers', () => {
  it('blends 3 input : 1 output', () => {
    expect(blendedPrice(1, 5)).toBe(2);
  });
  it('names hosts', () => {
    expect(hostName('aws')).toBe('AWS Bedrock');
    expect(hostName('anthropic')).toBe('Anthropic API');
    expect(hostName('hetzner')).toBe('Hetzner Inference API');
    expect(hostName('newcloud')).toBe('Newcloud API');
  });
  it('groups by vendor', () => {
    expect(modelVendor('gpt-oss-120b')).toBe('OpenAI open-weight');
    expect(modelVendor('gpt-5-4')).toBe('OpenAI');
    expect(modelVendor('o3-pro')).toBe('OpenAI');
    expect(modelVendor('glm-5-3')).toBe('Zhipu GLM');
    expect(modelVendor('kimi-2-thinking')).toBe('Moonshot Kimi');
    expect(modelVendor('palmyra-x5')).toBe('Other');
  });
  it('short maker names for filters', () => {
    expect(vendorMaker('Anthropic Claude')).toBe('Anthropic');
    expect(vendorMaker('OpenAI open-weight')).toBe('OpenAI');
    expect(vendorMaker('Zhipu GLM')).toBe('GLM');
    expect(vendorMaker('Other')).toBe('Other');
  });
});

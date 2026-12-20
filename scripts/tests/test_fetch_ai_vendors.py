"""Parser tests for scripts/extras/fetch_ai_vendors.py.

Fixtures mirror the structure of each vendor's official Markdown pricing page.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.extras.fetch_ai_vendors import (  # noqa: E402
    parse_anthropic, parse_deepseek, parse_google, parse_openai, parse_xai,
)

TS = "2026-12-02T00:00:00+00:00"

ANTHROPIC = """
## Model pricing

| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |
| :---- | :---- | :---- | :---- | :---- | :---- |
| Claude Sonnet 5.5 | $2 / MTok | $2.50 / MTok | $4 / MTok | $0.10 / MTok<sup>2</sup> | $10 / MTok |
| Claude Mythos 5 ([limited availability](https://support.claude.com/x)) | $10 / MTok | $12.50 / MTok | $20 / MTok | $1 / MTok | $50 / MTok |

### Batch processing

| Model | Batch input | Batch output |
| :---- | :---- | :---- |
| Claude Sonnet 5.5 | $1 / MTok | $5 / MTok |
"""

OPENAI = """
### Standard pricing data

| Model | Short context input | Short context output | Short context cached input | Short context 30m write | Short context 12h write | Long context input | Long context output | Long context cached input | Long context 30m write | Long context 12h write |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| gpt-6.2-sol | $2.00 | $10.00 | $0.10 | $2.50 | $5.00 | $4.00 | $15.00 | $0.20 | $5.00 | $10.00 |

| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-5-mini | $0.25 | $2.00 | $0.025 |

### Batch pricing data

| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-5-mini | $0.125 | $1.00 | - |
"""

GOOGLE = """
## Gemini Neon {#gemini-4-neon}

*[`gemini-4-neon`](/docs/models/gemini-4-neon)*

Standard

<table>
<thead>
<tr>
<th>

Feature

</th>
<th>

Free Tier

</th>
<th>

Paid Tier, per 1M tokens in USD

</th>
</tr>
</thead>
<tbody>
<tr>
<td>

Input price

</td>
<td>

Free of charge

</td>
<td>

$3.00, prompts &lt;= 200k tokens   
$6.00, prompts &gt; 200k tokens

</td>
</tr>
<tr>
<td>

Output price (including thinking tokens)

</td>
<td>

Free of charge

</td>
<td>

$15.00

</td>
</tr>
<tr>
<td>

Context caching price

</td>
<td>

Not available

</td>
<td>

$0.15   
$4.50 / 1,000,000 tokens per hour (storage price)

</td>
</tr>
</tbody>
</table>

Batch

<table>
<thead>
<tr>
<th>

Feature

</th>
<th>

Free Tier

</th>
<th>

Paid Tier, per 1M tokens in USD

</th>
</tr>
</thead>
<tbody>
<tr>
<td>

Input price

</td>
<td>

Not available

</td>
<td>

$1.50

</td>
</tr>
<tr>
<td>

Output price

</td>
<td>

Not available

</td>
<td>

$7.50

</td>
</tr>
</tbody>
</table>

## Gemini 3.8 Flash {#gemini-3.8-flash}

Standard

<table>
<thead>
<tr>
<th>

Feature

</th>
<th>

Free Tier

</th>
<th>

Paid Tier, per 1M tokens in USD

</th>
</tr>
</thead>
<tbody>
<tr>
<td>

Input price

</td>
<td>

Free of charge

</td>
<td>

$0.75 through December 31, 2026.   
$1.50 starting January 1, 2027.

</td>
</tr>
<tr>
<td>

Output price (including thinking tokens)

</td>
<td>

Free of charge

</td>
<td>

$3.75 through December 31, 2026.   
$7.50 starting January 1, 2027.

</td>
</tr>
<tr>
<td>

Context caching price

</td>
<td>

Free of charge

</td>
<td>

$0.075 through December 31, 2026.   
$0.15 starting January 1, 2027.   
$0.50 / 1,000,000 tokens per hour (storage price) through December 31, 2026.

</td>
</tr>
</tbody>
</table>

## Gemini 2.5 Flash Image (Nano Banana) 🍌 {#gemini-2.5-flash-image}

Standard

<table>
<thead>
<tr>
<th>

Feature

</th>
<th>

Free Tier

</th>
<th>

Paid Tier, per 1M tokens in USD

</th>
</tr>
</thead>
<tbody>
<tr>
<td>

Input price

</td>
<td>

Not available

</td>
<td>

$0.30 (text / image)

</td>
</tr>
<tr>
<td>

Output price

</td>
<td>

Not available

</td>
<td>

$0.039 per image*

</td>
</tr>
</tbody>
</table>

## Notes {#notes}

Prices may change.
"""

XAI = """
| Model | Context | Input / 1M tokens | Cached input / 1M tokens | Output / 1M tokens |
| --- | --- | --- | --- | --- |
| grok-4.7 (< 200k prompt tokens) | 500k | $2.00 | $0.50 | $6.00 |
| grok-4.7 (≥ 200k prompt tokens) | 500k | $4.00 | $1.00 | $12.00 |
| grok-4-mini | 128k | $0.20 | $0.05 | $0.50 |
"""

DEEPSEEK = """
| MODEL | MODEL | MODEL | deepseek-flash(1) | deepseek-v4-pro |
| --- | --- | --- | --- | --- |
| CONTEXT LENGTH | CONTEXT LENGTH | CONTEXT LENGTH | 1M | 1M |
| PRICING(2) | 1M INPUT TOKENS / (CACHE HIT) | OFF-PEAK | $0.003 | $0.022 |
| PRICING(2) | 1M INPUT TOKENS / (CACHE HIT) | PEAK | $0.006 | $0.044 |
| PRICING(2) | 1M INPUT TOKENS / (CACHE MISS) | OFF-PEAK | $0.15 | $0.66 |
| PRICING(2) | 1M INPUT TOKENS / (CACHE MISS) | PEAK | $0.3 | $1.32 |
| PRICING(2) | 1M OUTPUT TOKENS | OFF-PEAK | $0.6 | $1.98 |
| PRICING(2) | 1M OUTPUT TOKENS | PEAK | $1.2 | $3.96 |
"""


def by_id(records):
    return {r["instanceType"]: r for r in records}


def test_anthropic():
    recs = by_id(parse_anthropic(ANTHROPIC, TS))
    sonnet = recs["claude-sonnet-5-5"]
    assert (sonnet["pricePerMInputTokens"], sonnet["pricePerMOutputTokens"]) == (2.0, 10.0)
    assert sonnet["pricePerMCachedInputTokens"] == 0.10
    assert sonnet["pricePerMCacheWriteTokens"] == 2.50
    assert (sonnet["pricePerMBatchInputTokens"], sonnet["pricePerMBatchOutputTokens"]) == (1.0, 5.0)
    assert recs["claude-mythos-5"]["modelName"] == "Claude Mythos 5"  # link text stripped


def test_openai_long_context_and_batch():
    recs = by_id(parse_openai(OPENAI, TS))
    sol = recs["gpt-6-2-sol"]
    assert (sol["pricePerMInputTokens"], sol["pricePerMOutputTokens"]) == (2.0, 10.0)
    assert (sol["pricePerMInputTokensLongContext"], sol["pricePerMOutputTokensLongContext"]) == (4.0, 15.0)
    mini = recs["gpt-5-mini"]
    assert (mini["pricePerMInputTokens"], mini["pricePerMCachedInputTokens"]) == (0.25, 0.025)
    assert (mini["pricePerMBatchInputTokens"], mini["pricePerMBatchOutputTokens"]) == (0.125, 1.0)
    assert len(recs) == 2  # batch rows don't become separate models


def test_google_uses_standard_table_paid_tier():
    recs = by_id(parse_google(GOOGLE, TS))
    assert set(recs) == {"gemini-4-neon", "gemini-3.8-flash"}  # per-image output skipped
    neon = recs["gemini-4-neon"]
    assert (neon["pricePerMInputTokens"], neon["pricePerMOutputTokens"]) == (3.0, 15.0)
    assert neon["pricePerMCachedInputTokens"] == 0.15
    assert neon["modelName"] == "Gemini 4 Neon"  # heading dropped the version, the id has it


def test_google_dated_prices_follow_the_calendar():
    def flash(day):
        rec = by_id(parse_google(GOOGLE, f"{day}T09:00:00+00:00"))["gemini-3.8-flash"]
        return rec["pricePerMInputTokens"], rec["pricePerMOutputTokens"], rec["pricePerMCachedInputTokens"]

    assert flash("2026-12-31") == (0.75, 3.75, 0.075)
    assert flash("2027-01-01") == (1.5, 7.5, 0.15)


def test_xai_long_context_tier_folded_in():
    recs = by_id(parse_xai(XAI, TS))
    grok = recs["grok-4-7"]
    assert (grok["pricePerMInputTokens"], grok["pricePerMOutputTokens"]) == (2.0, 6.0)
    assert (grok["pricePerMInputTokensLongContext"], grok["pricePerMOutputTokensLongContext"]) == (4.0, 12.0)
    assert grok["contextWindowK"] == 500
    assert recs["grok-4-mini"]["contextWindowK"] == 128


def test_deepseek_peak_is_standard():
    recs = by_id(parse_deepseek(DEEPSEEK, TS))
    flash = recs["deepseek-flash"]
    assert (flash["pricePerMInputTokens"], flash["pricePerMOutputTokens"]) == (0.3, 1.2)
    assert (flash["pricePerMInputTokensOffPeak"], flash["pricePerMOutputTokensOffPeak"]) == (0.15, 0.6)
    assert flash["pricePerMCachedInputTokens"] == 0.006
    assert flash["contextWindowK"] == 1000


def test_context_window_parsers():
    from scripts.extras.fetch_ai_vendors import parse_anthropic_context, parse_google_context
    anth = """
| Model | Capabilities: Context window | Capabilities: Max output | Base tokens: Input | Base tokens: Output |
| :---- | :---- | :---- | :---- | :---- |
| [Claude Sonnet 5.5](https://platform.claude.com/docs/en/models/sonnet-5-5/overview) | 1M tokens | 128K tokens | $2 / MTok | $10 / MTok |
| Claude Haiku 4.5 | 200K tokens | 64K tokens | $1 / MTok | $5 / MTok |
"""
    assert parse_anthropic_context(anth) == {"claude-sonnet-5-5": 1000, "claude-haiku-4-5": 200}
    gem = """
  *   *Model code* `gemini-4-carbon`
  *   *Context* **1M tokens**
  *   *Model code* `gemini-4-live`
  *   *Context* **128K tokens**
"""
    assert parse_google_context(gem) == {"gemini-4-carbon": 1000, "gemini-4-live": 128}


def test_anthropic_prompt_size_tiers_fold_into_one_model():
    md = """
## Model pricing

| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |
| :---- | :---- | :---- | :---- | :---- | :---- |
| Claude Haiku 5.5 (for prompts up to 100,000 tokens) | $0.10 / MTok | $0.125 / MTok | $0.20 / MTok | $0.01 / MTok | $0.50 / MTok |
| Claude Haiku 5.5 (for prompts over 100,000 tokens) | $0.50 / MTok | $0.625 / MTok | $1 / MTok | $0.05 / MTok | $2.50 / MTok |
"""
    recs = parse_anthropic(md, TS)
    assert len(recs) == 1
    r = recs[0]
    assert r["instanceType"] == "claude-haiku-5-5" and r["modelName"] == "Claude Haiku 5.5"
    assert (r["pricePerMInputTokens"], r["pricePerMOutputTokens"]) == (0.10, 0.50)
    assert (r["pricePerMInputTokensLongContext"], r["pricePerMOutputTokensLongContext"]) == (0.50, 2.50)

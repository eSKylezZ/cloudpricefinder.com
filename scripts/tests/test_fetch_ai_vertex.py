"""Grouping tests for the GCP Vertex AI part of scripts/extras/fetch_ai.py.

skus_sample.json is a trimmed copy of the Cloud Billing Catalog SKUs for the
Vertex AI service (C7E2-9256-1C43), pricingInfo cut down to the fields used.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "extras"))  # fetch_ai imports provider_products

from scripts.extras import fetch_ai  # noqa: E402
from scripts.extras.fetch_ai import (  # noqa: E402
    _gcp_unit_price_per_m, _vertex_build_records, _vertex_parse_sku,
)

FIXTURE = Path(__file__).parent / "fixtures" / "vertex" / "skus_sample.json"
TS = "2026-12-02T00:00:00+00:00"

# Same keys as the AWS Bedrock / Azure records, plus the optional vendor fields.
BASE_KEYS = {
    "provider", "type", "instanceType", "family", "modelName", "priceUSD_hourly",
    "pricePerMInputTokens", "pricePerMOutputTokens", "contextWindowK", "modality",
    "regions", "source", "lastUpdated", "pricingModel",
}
OPTIONAL_KEYS = {
    "pricePerMCachedInputTokens", "pricePerMCacheWriteTokens",
    "pricePerMBatchInputTokens", "pricePerMBatchOutputTokens",
    "pricePerMInputTokensLongContext", "pricePerMOutputTokensLongContext",
}


def _sku(desc, nanos, units="0", display_qty=1_000_000, unit="count", unit_desc="count"):
    return {
        "description": desc,
        "serviceRegions": ["global"],
        "pricingInfo": [{"pricingExpression": {
            "usageUnit": unit, "usageUnitDescription": unit_desc,
            "displayQuantity": display_qty,
            "tieredRates": [{"startUsageAmount": 0,
                             "unitPrice": {"currencyCode": "USD", "units": units, "nanos": nanos}}],
        }}],
    }


def _build():
    skus = json.loads(FIXTURE.read_text(encoding="utf-8"))
    records, skipped = _vertex_build_records(skus, TS)
    return {r["instanceType"]: r for r in records}, skipped


# ---------------------------------------------------------------------------
# Unit normalisation
# ---------------------------------------------------------------------------

def test_token_count_unit_is_per_token():
    # unitPrice is per token; displayQuantity 1M is only how the console shows it.
    # $0.0000015 per token (nanos 1,500) -> $1.50 per 1M tokens.
    assert _gcp_unit_price_per_m(_sku("Gemini 3.5 Flash Global Text Input - Predictions", 1_500)) == (1.5, "token")
    assert _gcp_unit_price_per_m(_sku("Gemini 2.5 Flash Lite Input Text Caching", 10)) == (0.01, "token")
    assert _gcp_unit_price_per_m(_sku("X Output", 0, units="1")) == (1_000_000.0, "token")


def test_legacy_per_character_units_are_flagged_not_converted():
    # Gemini 1.x shows displayQuantity 1,000: priced per 1k characters.
    _, kind = _gcp_unit_price_per_m(_sku("Gemini 1.5 Flash Text Input - Predictions", 18, display_qty=1000))
    assert kind == "character"
    _, kind = _gcp_unit_price_per_m(_sku("Translation LLM Input Characters", 10_000))
    assert kind == "character"
    entries = _vertex_parse_sku(_sku("Gemini 1.5 Flash Text Input - Predictions", 18, display_qty=1000))
    assert entries and entries[0]["skip"] == "character units"


def test_unknown_units_are_dropped():
    assert _gcp_unit_price_per_m(_sku("Some GPU", 690_000_000, unit="h", unit_desc="hour"))[0] is None
    assert _vertex_parse_sku(_sku("Model Optimizer Text Input", 0, units="1", display_qty=1)) == []


# ---------------------------------------------------------------------------
# SKU parsing
# ---------------------------------------------------------------------------

def test_parse_gemini_variants():
    (e,) = _vertex_parse_sku(_sku("Gemini 3.5 Flash Regional Text Output Priority - Predictions", 17_820))
    assert (e["name"], e["kind"], e["endpoint"], e["tier"]) == ("Gemini 3.5 Flash", "output", "regional", "priority")
    (e,) = _vertex_parse_sku(_sku("Gemini 3.5 Flash Global Text Input Caching", 150))
    assert (e["kind"], e["tier"], e["endpoint"]) == ("cached", "standard", "global")
    (e,) = _vertex_parse_sku(_sku(" Gemini 2.0 Flash Input Text Caching", 37))
    assert (e["name"], e["kind"], e["endpoint"]) == ("Gemini 2.0 Flash", "cached", "unmarked")
    (e,) = _vertex_parse_sku(_sku("Gemini 2.5 Flash GA Thinking Text Output (Long) - Predictions", 2_500))
    assert e["ga"] and e["thinking"] and e["long"] and e["name"] == "Gemini 2.5 Flash"
    (e,) = _vertex_parse_sku(_sku("Gemini 4 Argon Global Text Input - Online Predictions", 4_000))
    assert (e["tier"], e["skip"]) == ("standard", None)
    (e,) = _vertex_parse_sku(_sku("Gemini 4 Argon Cyber Permissive Global Text Input - Online Predictions", 4_000))
    assert e["skip"] == "cyber"
    (e,) = _vertex_parse_sku(_sku("Gemini 3.5 Flash Global Audio Input - Predictions", 1_500))
    assert e["skip"] == "audio modality"


def test_parse_shared_sku_gives_one_entry_per_model():
    entries = _vertex_parse_sku(_sku("Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image - Text Input - Predictions", 2_000))
    assert [e["name"] for e in entries] == ["Gemini 3 Pro", "Gemini 3.1 Pro", "Gemini 3 Pro Image"]


def test_parse_claude_and_model_garden():
    (e,) = _vertex_parse_sku(_sku(
        "Claude Opus 5 5 — Input Tokens — us — Context Window Size from 200001 to 1000000 Tokens", 4_400))
    assert (e["name"], e["kind"], e["endpoint"], e["long"], e["contextK"]) == (
        "Claude Opus 5.5", "input", "us", True, 1000)
    (e,) = _vertex_parse_sku(_sku(
        "Cloud Vertex AI Model Garden Model as a Service Deepseek V3.1 Batch Output Token", 850))
    assert (e["name"], e["kind"], e["tier"]) == ("DeepSeek V3.1", "output", "batch")
    (e,) = _vertex_parse_sku(_sku(
        "Cloud Vertex AI Model Garden Model as a Service Kimi-K2-Thinking Cached Text Input Token", 60))
    assert e["kind"] == "cached" and e["key"] == fetch_ai._vertex_model_key("Kimi K2 Thinking")


# ---------------------------------------------------------------------------
# Grouping + tier selection (fixture)
# ---------------------------------------------------------------------------

def test_one_record_per_model_in_the_shared_ai_shape():
    recs, _ = _build()
    assert set(recs) == {
        "claude-opus-5-5", "gemini-2-5-flash", "gemini-2-5-pro", "gemini-3-1-pro",
        "gemini-3-5-flash", "gemini-3-flash", "gemini-3-pro", "gemini-3-pro-image",
        "gemini-4-argon", "gpt-oss-20b", "llama-4-maverick",
    }
    for r in recs.values():
        keys = set(r) - {"_endpoint"}
        assert BASE_KEYS <= keys and keys <= BASE_KEYS | OPTIONAL_KEYS, r["instanceType"]
        assert r["provider"] == "gcp" and r["type"] == "ai-model"
        assert r["pricePerMInputTokens"] is not None and r["pricePerMOutputTokens"] is not None
        assert r["lastUpdated"] == TS


def test_standard_global_tier_is_chosen():
    recs, skipped = _build()
    r = recs["gemini-3-5-flash"]
    # Global "- Predictions", not Regional (1.65/9.90), Priority (2.70/16.20) or Flex/Deferred (0.75).
    assert (r["pricePerMInputTokens"], r["pricePerMOutputTokens"]) == (1.5, 9.0)
    assert r["pricePerMCachedInputTokens"] == 0.15
    assert (r["pricePerMBatchInputTokens"], r["pricePerMBatchOutputTokens"]) == (0.75, 4.5)
    assert r["_endpoint"] == "global" and r["modelName"] == "Gemini 3.5 Flash"
    assert skipped["priority tier"] > 0 and skipped["flex tier"] > 0
    assert skipped["tuned"] > 0 and skipped["cyber"] > 0 and skipped["codemender"] > 0


def test_regional_used_only_when_no_global_price():
    skus = [
        _sku("Gemini 9 Test Regional Text Input - Predictions", 1_100),
        _sku("Gemini 9 Test Regional Text Output - Predictions", 2_200),
    ]
    (r,), _ = _vertex_build_records(skus, TS)
    assert r["_endpoint"] == "regional" and r["pricePerMInputTokens"] == 1.1
    skus += [
        _sku("Gemini 9 Test Global Text Input - Predictions", 1_000),
        _sku("Gemini 9 Test Global Text Output - Predictions", 2_000),
    ]
    (r,), _ = _vertex_build_records(skus, TS)
    assert r["_endpoint"] == "global" and r["pricePerMOutputTokens"] == 2.0


def test_long_context_tier_and_ga_preference():
    recs, skipped = _build()
    pro = recs["gemini-2-5-pro"]
    assert (pro["pricePerMInputTokens"], pro["pricePerMOutputTokens"]) == (1.25, 10.0)
    assert (pro["pricePerMInputTokensLongContext"], pro["pricePerMOutputTokensLongContext"]) == (2.5, 15.0)
    assert pro["pricePerMCachedInputTokens"] == 0.125
    # "Gemini 2.5 Flash GA" SKUs (0.30/2.50) win over the preview-era 0.15/0.60.
    flash = recs["gemini-2-5-flash"]
    assert (flash["pricePerMInputTokens"], flash["pricePerMOutputTokens"]) == (0.3, 2.5)
    assert "pricePerMInputTokensLongContext" not in flash   # same price both bands
    assert skipped["superseded non-GA SKU"] > 0


def test_claude_and_partner_models():
    recs, _ = _build()
    c = recs["claude-opus-5-5"]
    assert (c["pricePerMInputTokens"], c["pricePerMOutputTokens"]) == (4.0, 20.0)   # global, not us (4.40)
    assert c["pricePerMCachedInputTokens"] == 0.2
    assert c["pricePerMCacheWriteTokens"] == 5.0
    assert (c["pricePerMBatchInputTokens"], c["pricePerMBatchOutputTokens"]) == (2.0, 10.0)
    assert c["contextWindowK"] == 1000
    # Output SKU lacks the "Model Garden Model as a Service" prefix but joins the model.
    m = recs["llama-4-maverick"]
    assert (m["pricePerMInputTokens"], m["pricePerMOutputTokens"]) == (0.35, 1.15)
    g = recs["gpt-oss-20b"]
    assert g["modelName"] == "gpt-oss-20b" and g["pricePerMCachedInputTokens"] == 0.007


def test_input_only_and_character_models_are_skipped():
    recs, skipped = _build()
    assert not any(k.startswith(("gemini-1-5", "multilingual", "model-optimizer")) for k in recs)
    assert skipped["character units"] > 0
    assert skipped["no standard input+output pair"] >= 1

"""Tests for the AWS Bedrock part of scripts/extras/fetch_ai.py.

The fixtures under fixtures/bedrock/ are trimmed copies of the public AWS
price-list offer files for us-east-1 (AmazonBedrock, AmazonBedrockFoundation-
Models, AmazonBedrockService; Dec 2026): a handful of models with every SKU
they have, term data cut down to the fields the parser reads.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "extras"))  # fetch_ai imports provider_products

from scripts.extras import fetch_ai  # noqa: E402
from scripts.extras.fetch_ai import (  # noqa: E402
    _bedrock_build_records, _bedrock_classify, _bedrock_display_name, _bedrock_offer_rows,
)

FIXTURES = Path(__file__).parent / "fixtures" / "bedrock"
OFFERS = ("AmazonBedrock", "AmazonBedrockFoundationModels", "AmazonBedrockService")
TS = "2026-12-02T00:00:00+00:00"

BASE_KEYS = {
    "provider", "type", "instanceType", "family", "modelName", "priceUSD_hourly",
    "pricePerMInputTokens", "pricePerMOutputTokens", "contextWindowK", "modality",
    "regions", "source", "lastUpdated", "pricingModel",
}
EXTRA_KEYS = {"sourceUrl", "endpointScope"}
OPTIONAL_KEYS = {
    "pricePerMCachedInputTokens", "pricePerMCacheWriteTokens",
    "pricePerMBatchInputTokens", "pricePerMBatchOutputTokens",
    "pricePerMInputTokensLongContext", "pricePerMOutputTokensLongContext",
}


def _offers(*codes):
    return [json.loads((FIXTURES / f"{c}_us-east-1.json").read_text(encoding="utf-8"))
            for c in (codes or OFFERS)]


def _build(*codes):
    records, dropped = _bedrock_build_records(_offers(*codes), TS)
    return records, dropped


def _by_name():
    records, _ = _build()
    return {r["modelName"]: r for r in records}


# ---------------------------------------------------------------------------
# One record per model, real model names
# ---------------------------------------------------------------------------

def test_one_record_per_model():
    records, _ = _build()
    slugs = [r["instanceType"] for r in records]
    names = [r["modelName"] for r in records]
    assert len(slugs) == len(set(slugs))
    assert len(names) == len(set(names))
    assert all(r["regions"] == ["us-east-1"] for r in records)


def test_no_unnamed_cris_rows():
    names = _by_name()
    assert not any("cris" in n.lower() for n in names)
    assert not any("global" in n.lower() for n in names)


def test_claude_named_from_marketplace_offer():
    names = _by_name()
    for model in ("Claude Sonnet 4.6", "Claude Opus 5.5", "Claude Haiku 4.5", "Claude Sonnet 4"):
        assert model in names, model
    assert names["Claude Opus 5.5"]["instanceType"] == "claude-opus-5-5"
    assert names["Claude Opus 5.5"]["family"] == "claude-opus-5-5"


def test_llama_and_open_weight_names():
    names = _by_name()
    llama = names["Llama 3.3 70B Instruct"]
    assert llama["instanceType"] == "llama-3-3-70b-instruct"
    assert llama["pricePerMInputTokens"] == 0.72
    assert llama["pricePerMOutputTokens"] == 0.72
    assert names["Gemma 4 31B"]["instanceType"] == "gemma-4-31b"   # from "google.gemma-4-31b"
    assert "GPT-5.4" in names                                        # "OpenAI GPT-5.4"
    assert names["Command R+"]["instanceType"] == "command-r-plus"
    assert names["Command R"]["instanceType"] == "command-r"


def test_display_name_helper():
    assert _bedrock_display_name("google.gemma-4-26b-a4b") == "Gemma 4 26B A4B"
    assert _bedrock_display_name("xai.grok-4.3") == "Grok 4.3"
    assert _bedrock_display_name("R1") == "DeepSeek R1"
    assert _bedrock_display_name("OpenAI GPT-5.5") == "GPT-5.5"
    assert _bedrock_display_name("Llama 4 Scout 17B") == "Llama 4 Scout 17B Instruct"
    assert _bedrock_display_name("Claude Sonnet 5.5") == "Claude Sonnet 5.5"


# ---------------------------------------------------------------------------
# Endpoint scope: in-region first, geo CRIS when the model is CRIS-only
# ---------------------------------------------------------------------------

def test_in_region_price_beats_global():
    names = _by_name()
    nova = names["Nova 2.0 Lite"]          # in-region 0.33 / global CRIS 0.30
    assert nova["endpointScope"] == "in-region"
    assert nova["pricePerMInputTokens"] == 0.33
    assert nova["pricePerMOutputTokens"] == 2.75
    assert nova["pricePerMBatchInputTokens"] == 0.165

    opus = names["Claude Opus 5.5"]        # "standard" 4.40 / "global standard" 4.00
    assert opus["endpointScope"] == "in-region"
    assert (opus["pricePerMInputTokens"], opus["pricePerMOutputTokens"]) == (4.4, 22.0)


def test_cris_only_model_uses_geo_price_and_says_so():
    sonnet = _by_name()["Claude Sonnet 4.6"]   # rows described "Regional CRIS"
    assert sonnet["endpointScope"] == "geo-cris"
    assert sonnet["pricePerMInputTokens"] == 3.3
    assert sonnet["pricePerMOutputTokens"] == 16.5
    assert sonnet["pricePerMCachedInputTokens"] == 0.33
    assert sonnet["pricePerMCacheWriteTokens"] == 4.125   # 5-minute write, not the 1h one
    assert sonnet["pricePerMBatchInputTokens"] == 1.65
    assert sonnet["pricePerMBatchOutputTokens"] == 8.25


def test_global_only_offer_falls_back_to_global_cris():
    offer = {
        "products": {"A": {"attributes": {
            "usagetype": "USE1-x.model-mantle-input-tokens-global-standard",
            "service_tier": "global-standard", "model": "Test Model 1", "regionCode": "us-east-1"}},
            "B": {"attributes": {
                "usagetype": "USE1-x.model-mantle-output-tokens-global-standard",
                "service_tier": "global-standard", "model": "Test Model 1", "regionCode": "us-east-1"}}},
        "terms": {"OnDemand": {
            "A": {"A.T": {"priceDimensions": {"A.T.D": {"unit": "1K tokens", "description": "",
                                                        "pricePerUnit": {"USD": "0.001"}}}}},
            "B": {"B.T": {"priceDimensions": {"B.T.D": {"unit": "1K tokens", "description": "",
                                                        "pricePerUnit": {"USD": "0.004"}}}}}}},
    }
    records, _ = _bedrock_build_records([offer], TS)
    assert len(records) == 1
    assert records[0]["endpointScope"] == "global-cris"
    assert (records[0]["pricePerMInputTokens"], records[0]["pricePerMOutputTokens"]) == (1.0, 4.0)


# ---------------------------------------------------------------------------
# Tier mapping
# ---------------------------------------------------------------------------

def test_flex_priority_not_in_headline_price():
    oss = _by_name()["gpt-oss-120b"]       # flex is 0.075 input — must not win
    assert oss["pricePerMInputTokens"] == 0.15
    assert oss["pricePerMOutputTokens"] == 0.6
    assert oss["pricePerMBatchInputTokens"] == 0.075
    assert oss["pricePerMBatchOutputTokens"] == 0.3


def test_cache_and_long_context_fields():
    names = _by_name()
    haiku = names["Claude Haiku 4.5"]
    assert haiku["pricePerMCachedInputTokens"] == 0.11
    assert haiku["pricePerMCacheWriteTokens"] == 1.375
    assert (haiku["pricePerMBatchInputTokens"], haiku["pricePerMBatchOutputTokens"]) == (0.55, 2.75)

    gpt = names["GPT-5.4"]
    assert (gpt["pricePerMInputTokens"], gpt["pricePerMOutputTokens"]) == (2.75, 16.5)
    assert gpt["pricePerMCachedInputTokens"] == 0.275
    assert gpt["pricePerMInputTokensLongContext"] == 5.5
    assert gpt["pricePerMOutputTokensLongContext"] == 24.75

    nova_pro = names["Nova Pro"]
    assert nova_pro["pricePerMCachedInputTokens"] == 0.2
    assert "pricePerMCacheWriteTokens" not in nova_pro   # listed at $0 -> omitted


def test_ultrafast_and_provisioned_dropped():
    sol = _by_name()["GPT-6.1 Sol"]
    assert sol["pricePerMInputTokens"] == 2.2            # not the "ultrafast" price
    _, dropped = _build()
    for reason in ("tier:flex", "tier:priority", "tier:ultrafast", "tier:latency-optimized",
                   "tier:custom"):
        assert dropped.get(reason, 0) > 0, reason


def test_models_without_standard_price_are_dropped():
    names = _by_name()
    _, dropped = _build()
    assert "Llama 3.1 405B Instruct" not in names           # batch-only in us-east-1
    assert dropped.get("model:Llama 3.1 405B Instruct") == 1
    assert not any("Latency Optimized" in n for n in names)  # latency-optimized tier only


def test_non_text_models_skipped():
    names = _by_name()
    assert not any(k in n for n in names for k in ("Sonic", "Embed", "Pegasus"))


def test_duplicate_skus_collapse_to_cheapest():
    # Claude 2.0 lists an old "(100K)" SKU at $22.04 next to the $8 one.
    c2 = _by_name()["Claude 2.0"]
    assert (c2["pricePerMInputTokens"], c2["pricePerMOutputTokens"]) == (8.0, 24.0)


def test_classify_usage_types():
    def cls(usage, description="", **attrs):
        return _bedrock_classify({"usagetype": usage, **attrs}, description)

    assert cls("USE1-MP:USE1_InputTokenCount_Global_Batch-Units") == ("input", "batch", "global-cris", False)
    assert cls("USE1-MP:USE1_CacheWrite1hInputTokenCount-Units")[0] == "cache_write_1h"
    assert cls("USE1-MP:USE1_output_tokens_long_ctx_standard-Units") == ("output", "standard", "in-region", True)
    assert cls("USE1-Nova2.0Lite-input-tokens-flex-cross-region-global")[1] == "flex"
    assert cls("USE1-Claude4Sonnet-input-tokens-long-context-cross-region-global") == \
        ("input", "standard", "global-cris", True)
    assert cls("USE1-Nova2.0Omni-input-image-token-count") is None


# ---------------------------------------------------------------------------
# Record shape
# ---------------------------------------------------------------------------

def test_record_shape():
    records, _ = _build()
    assert records
    for r in records:
        keys = set(r)
        assert BASE_KEYS <= keys, r["instanceType"]
        assert keys <= BASE_KEYS | EXTRA_KEYS | OPTIONAL_KEYS, keys - BASE_KEYS - EXTRA_KEYS - OPTIONAL_KEYS
        assert r["provider"] == "aws" and r["type"] == "ai-model"
        assert r["pricingModel"] == "on-demand"
        assert r["endpointScope"] in ("in-region", "geo-cris", "global-cris")
        assert r["pricePerMInputTokens"] > 0 and r["pricePerMOutputTokens"] > 0
        assert r["lastUpdated"] == TS


def test_offer_rows_skip_non_token_units():
    rows = _bedrock_offer_rows(_offers("AmazonBedrockService")[0])
    assert rows
    # reserved-throughput SKUs are priced per "1K TPM Hour" -> never a token row
    assert not any("reserved" in r["usagetype"] for r in rows)


def test_fetch_failure_returns_empty(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("network down")
    monkeypatch.setattr(fetch_ai, "_bedrock_download_offer", boom)
    assert fetch_ai.fetch_aws_bedrock() == []

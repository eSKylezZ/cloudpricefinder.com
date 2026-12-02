"""Tests for extras/oci_products (fixture trimmed from the live OCI cetools price list)."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.extras import oci_products as op  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "oci_products" / "products.json"
TS = "2026-12-02T04:00:00+00:00"
PAYLOAD = json.loads(FIXTURE.read_text(encoding="utf-8"))
ITEMS = PAYLOAD["items"]

# Keys the published ai-model / object-storage products carry (data/products/*/<category>.json).
AI_KEYS = {
    "provider", "type", "instanceType", "family", "modelName", "priceUSD_hourly",
    "pricePerMInputTokens", "pricePerMOutputTokens", "contextWindowK", "modality", "regions",
    "source", "sourceUrl", "lastUpdated", "pricingModel",
}
OBJECT_KEYS = {
    "provider", "type", "instanceType", "family", "storageClass", "pricePerGiBMonth",
    "pricePerGiBHour", "pricePerGetRequest", "pricePerPutRequest", "regions", "redundancy",
    "source", "lastUpdated", "pricingModel",
}


def _ai():
    recs, skipped = op.parse_ai(ITEMS, TS)
    return {r["instanceType"]: r for r in recs}, skipped


# --- Generative AI ---------------------------------------------------------


def test_ai_record_shape():
    by_id, _ = _ai()
    assert set(by_id) == {"gpt-oss-120b", "gemini-2-5-pro", "gemini-2-5-flash", "grok-4-6", "grok-4-6-priority"}
    for rec in by_id.values():
        assert AI_KEYS <= set(rec)
        assert rec["provider"] == "oci" and rec["type"] == "ai-model"
        assert rec["priceUSD_hourly"] is None
        assert rec["regions"] == ["us-chicago-1"]
        assert rec["pricePerMInputTokens"] > 0 and rec["pricePerMOutputTokens"] > 0


def test_ai_groups_input_output_per_model():
    by_id, _ = _ai()
    gpt = by_id["gpt-oss-120b"]
    assert (gpt["pricePerMInputTokens"], gpt["pricePerMOutputTokens"]) == (0.15, 0.6)
    assert gpt["family"] == "gpt-oss" and gpt["modelName"] == "gpt-oss-120b"
    assert "pricePerMCachedInputTokens" not in gpt
    assert gpt["raw"]["partNumbers"] == ["B112004", "B112005"]


def test_ai_cached_and_long_context_tiers():
    by_id, _ = _ai()
    grok = by_id["grok-4-6"]
    assert grok["pricePerMInputTokens"] == 2.0
    assert grok["pricePerMOutputTokens"] == 6.0
    assert grok["pricePerMCachedInputTokens"] == 0.5
    assert grok["pricePerMInputTokensLongContext"] == 4.0
    assert grok["pricePerMOutputTokensLongContext"] == 12.0
    assert grok["raw"]["cachedInputPerMLongContext"] == 1.0
    # Priority tier is its own SKU set -> its own record (fixture has only short-context SKUs)
    prio = by_id["grok-4-6-priority"]
    assert (prio["pricePerMInputTokens"], prio["pricePerMCachedInputTokens"], prio["pricePerMOutputTokens"]) == (4.0, 1.0, 12.0)
    assert "pricePerMInputTokensLongContext" not in prio

    pro = by_id["gemini-2-5-pro"]  # "-Gemini" (no space) in one SKU name still groups
    assert (pro["pricePerMInputTokens"], pro["pricePerMOutputTokens"]) == (1.25, 10.0)
    assert (pro["pricePerMInputTokensLongContext"], pro["pricePerMOutputTokensLongContext"]) == (2.5, 15.0)
    assert pro["modality"] == "multimodal"


def test_ai_audio_input_kept_out_of_headline_price():
    by_id, _ = _ai()
    flash = by_id["gemini-2-5-flash"]  # "Gemini 2.5 Flash GA" -> GA suffix dropped
    assert flash["modelName"] == "Gemini 2.5 Flash"
    assert flash["pricePerMInputTokens"] == 0.3  # text/image/video, not the $1 audio rate
    assert flash["pricePerMOutputTokens"] == 2.5
    assert flash["raw"]["audioInputPerM"] == 1.0


def test_ai_skips_transaction_dedicated_and_non_token_units():
    _, skipped = _ai()
    text = "\n".join(skipped)
    assert "Large Cohere: priced per 10,000 transactions" in text
    assert "Meta Llama 3.1 405B: priced per 10,000 transactions" in text
    assert "OpenAI - Dedicated: dedicated / hosted capacity priced per hour" in text
    assert "Cohere Rerank - Dedicated: dedicated" in text
    assert "Rerank 4 Pro: unit '1000 Search Units'" in text
    assert "Grok Text to Speech: unit '1,000,000 Characters'" in text
    assert "Grok Imagine Image: unit 'Image'" in text
    assert len(skipped) == 7


def test_ai_ignores_non_ai_categories():
    recs, skipped = op.parse_ai([i for i in ITEMS if i["serviceCategory"] != op.AI_CATEGORY], TS)
    assert recs == [] and skipped == []


# --- Object Storage --------------------------------------------------------


def test_object_storage_classes():
    recs = {r["storageClass"]: r for r in op.parse_object_storage(ITEMS, TS)}
    assert set(recs) == {"Standard", "Infrequent Access", "Archive"}
    for rec in recs.values():
        assert OBJECT_KEYS <= set(rec)
        assert rec["provider"] == "oci" and rec["type"] == "object-storage"
        assert rec["regions"] == op.REGION_CODES and "us-ashburn-1" in rec["regions"]
        assert rec["pricePerGiBHour"] == pytest.approx(rec["pricePerGiBMonth"] / HOURS_PER_MONTH)
        assert rec["raw"]["freeGBPerMonth"] == 10.0
    # paid tier, not the free first-10-GB tier
    assert recs["Standard"]["pricePerGiBMonth"] == 0.0255
    assert recs["Infrequent Access"]["pricePerGiBMonth"] == 0.01
    assert recs["Archive"]["pricePerGiBMonth"] == 0.0026
    assert recs["Standard"]["instanceType"] == "oci-object-storage-standard"


def test_object_storage_requests_and_retrieval():
    recs = {r["storageClass"]: r for r in op.parse_object_storage(ITEMS, TS)}
    std = recs["Standard"]
    assert std["pricePerGetRequest"] == pytest.approx(0.0034 / 10_000)
    assert std["pricePerPutRequest"] == std["pricePerGetRequest"]
    assert std["raw"]["freeRequestsPerMonth"] == 50_000
    assert recs["Archive"]["pricePerGetRequest"] is None
    assert recs["Infrequent Access"]["raw"]["retrievalPerGB"] == 0.01


# --- fetch wrappers --------------------------------------------------------


def test_fetch_functions_use_usd_price_list():
    calls = []

    def fake_get_json(session, url, params=None, **kw):
        calls.append((url, params))
        return PAYLOAD

    with patch.object(op, "get_json", fake_get_json):
        ai = op.fetch_ai(session=object())
        obj = op.fetch_object_storage(session=object())
    assert len(ai) == 5 and len(obj) == 3
    assert calls[0] == (op.OCI_PRICING_URL, {"currencyCode": "USD"})


def test_fetch_raises_on_http_error_or_empty():
    def boom(*a, **kw):
        raise requests.ConnectionError("down")

    with patch.object(op, "get_json", boom), pytest.raises(RuntimeError, match="request failed"):
        op.fetch_ai(session=object())
    with patch.object(op, "get_json", lambda *a, **kw: {"items": []}), pytest.raises(RuntimeError):
        op.fetch_object_storage(session=object())
    no_ai = {"items": [i for i in ITEMS if i["serviceCategory"] != op.AI_CATEGORY]}
    with patch.object(op, "get_json", lambda *a, **kw: no_ai), pytest.raises(RuntimeError, match="Generative AI"):
        op.fetch_ai(session=object())
    no_obj = {"items": [i for i in ITEMS if i["serviceCategory"] != op.OBJECT_STORAGE_CATEGORY]}
    with patch.object(op, "get_json", lambda *a, **kw: no_obj), pytest.raises(RuntimeError, match="Object Storage"):
        op.fetch_object_storage(session=object())


def test_no_database_or_block_storage_functions():
    # Databases need invented shapes (see module docstring); block storage lives in fetch_storage.py.
    assert not hasattr(op, "fetch_databases")
    assert not hasattr(op, "fetch_storage")

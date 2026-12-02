"""Tests for extras/verda_products (fixtures trimmed from the live verda.com/pricing page)."""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.extras import verda_products as vp  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "verda_products"
TS = "2026-12-02T04:00:00+00:00"
USD_PAGE = (FIXTURES / "pricing_usd.html").read_text(encoding="utf-8")
EUR_PAGE = (FIXTURES / "pricing_eur.html").read_text(encoding="utf-8")

AI_KEYS = {
    "provider", "type", "instanceType", "family", "modelName", "priceUSD_hourly",
    "pricePerMInputTokens", "pricePerMOutputTokens", "contextWindowK", "modality", "regions",
    "source", "sourceUrl", "lastUpdated", "pricingModel", "pricePerMCachedInputTokens",
}


def test_parse_usd_page_shape_and_prices():
    recs = {r["instanceType"]: r for r in vp.parse_ai(USD_PAGE, TS)}
    assert set(recs) == {"glm-5-4", "kimi-k3-1-pro", "deepseek-v4-1-flash-1017"}
    for rec in recs.values():
        assert AI_KEYS <= set(rec)
        assert rec["provider"] == "verda" and rec["type"] == "ai-model"
        assert rec["priceUSD_hourly"] is None
        assert rec["contextWindowK"] == 1000
        assert rec["raw"]["currency"] == "USD"
        assert rec["lastUpdated"] == TS

    kimi = recs["kimi-k3-1-pro"]
    assert kimi["modelName"] == "Kimi K3.1 Pro" and kimi["family"] == "kimi"
    assert (kimi["pricePerMInputTokens"], kimi["pricePerMCachedInputTokens"], kimi["pricePerMOutputTokens"]) == (2.0, 0.2, 10.0)
    assert "listPrices" not in kimi["raw"]


def test_discounted_rows_use_offer_price_and_keep_list_price():
    glm = {r["instanceType"]: r for r in vp.parse_ai(USD_PAGE, TS)}["glm-5-4"]
    assert (glm["pricePerMInputTokens"], glm["pricePerMCachedInputTokens"], glm["pricePerMOutputTokens"]) == (0.98, 0.182, 3.08)
    assert glm["raw"]["listPrices"] == {"input": 1.4, "cachedInput": 0.26, "output": 4.4}


def test_eur_page_is_converted_to_usd():
    with patch.object(vp, "convert_currency", lambda amount, frm, to="USD": amount * 2 if frm == "EUR" else amount):
        recs = {r["instanceType"]: r for r in vp.parse_ai(EUR_PAGE, TS)}
    glm = recs["glm-5-4"]
    assert glm["raw"]["currency"] == "EUR"
    assert glm["pricePerMInputTokens"] == pytest.approx(0.896 * 2)


def test_missing_table_raises():
    with pytest.raises(RuntimeError, match="not found"):
        vp.parse_ai("<html><body><table><tr><th>Hardware</th></tr></table></body></html>", TS)


def _session_returning(body: bytes, status: int = 200):
    resp = MagicMock()
    resp.content = body
    resp.raise_for_status.side_effect = None if status == 200 else requests.HTTPError(f"{status}")
    session = MagicMock()
    session.get.return_value = resp
    return session


def test_fetch_ai_requests_usd_and_parses():
    session = _session_returning(USD_PAGE.encode("utf-8"))
    recs = vp.fetch_ai(session)
    assert len(recs) == 3
    args, kwargs = session.get.call_args
    assert args[0] == vp.PRICING_URL and kwargs["params"] == {"currency": "usd"}


def test_fetch_ai_raises_on_http_error():
    with pytest.raises(RuntimeError, match="request failed"):
        vp.fetch_ai(_session_returning(b"", status=503))

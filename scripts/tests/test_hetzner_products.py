"""Tests for scripts/extras/hetzner_products.py (no network).

Fixtures (scripts/tests/fixtures/hetzner/, fetched 2026-12-02): trimmed
inference-api.html, block-storage.html, object-storage.html and unmodified
Price API products api/CLOUD_84|85|86.json.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import scripts.extras.hetzner_products as hp  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "hetzner"
TS = "2026-12-02T00:00:00+00:00"

AI_KEYS = {"provider", "type", "instanceType", "family", "modelName", "priceUSD_hourly", "pricePerMInputTokens",
           "pricePerMOutputTokens", "contextWindowK", "modality", "regions", "source", "lastUpdated",
           "pricingModel"}
VOLUME_KEYS = {"provider", "type", "instanceType", "family", "priceUSD_monthly", "priceUSD_hourly", "storageGiB",
               "maxIops", "maxThroughputMBps", "regions", "source", "lastUpdated", "pricingModel"}
OBJECT_KEYS = {"provider", "type", "instanceType", "family", "storageClass", "pricePerGiBMonth", "pricePerGiBHour",
               "pricePerGetRequest", "pricePerPutRequest", "regions", "redundancy", "source", "lastUpdated",
               "pricingModel", "minimumMonthlyUSD", "includedStorageGB", "includedTransferGB", "egressPerGBUSD"}


def _html(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def _product(pid):
    return json.loads((FIXTURES / "api" / f"{pid}.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def no_rate(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("native USD prices are published; no conversion expected")

    monkeypatch.setattr(hp, "convert_currency", boom)


class FakeSession:
    def __init__(self):
        self.headers = {}
        self.urls = []

    def get(self, url, timeout=None, headers=None, params=None):
        self.urls.append(url)
        page = {hp.INFERENCE_URL: "inference-api.html", hp.BLOCK_STORAGE_URL: "block-storage.html",
                hp.OBJECT_STORAGE_URL: "object-storage.html"}.get(url)
        return Resp(text=_html(page) if page else None, data=None if page else _product(url.rsplit("/", 1)[-1]))


class Resp:
    def __init__(self, text=None, data=None):
        self.text, self._data = text, data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def test_ai_models():
    recs = {r["instanceType"]: r for r in hp.parse_ai(_html("inference-api.html"), TS)}
    assert set(recs) == {"glm-5-3-flash", "glm-5-3", "kolibri-1"}  # BGE M3 embedding skipped
    g = recs["glm-5-3-flash"]
    assert set(g) == AI_KEYS | {"pricePerMCachedInputTokens"}
    assert (g["pricePerMInputTokens"], g["pricePerMCachedInputTokens"], g["pricePerMOutputTokens"]) == (0.12, 0.03, 0.47)
    assert g["type"] == "ai-model" and g["family"] == "zai-org" and g["modelName"] == "GLM 5.3 Flash"
    assert g["modality"] == "multimodal" and g["contextWindowK"] == 1048 and g["priceUSD_hourly"] is None
    k = recs["kolibri-1"]
    assert k["family"] == "aleph-alpha" and k["modality"] == "text" and k["contextWindowK"] == 262
    assert (k["pricePerMInputTokens"], k["pricePerMOutputTokens"]) == (0.08, 0.33)


def test_ai_layout_changed_raises():
    with pytest.raises(RuntimeError, match="layout changed"):
        hp.parse_ai("<html><body></body></html>", TS)


def test_volumes():
    assert hp._volume_product_id(_html("block-storage.html")) == "CLOUD_23"
    [rec] = hp.build_storage(_product("CLOUD_23"), TS)
    assert set(rec) == VOLUME_KEYS
    assert rec["type"] == "cloud-volume" and rec["family"] == "block-storage"
    assert rec["priceUSD_monthly"] == 0.0767  # native USD list price
    assert rec["priceUSD_hourly"] == pytest.approx(0.0767 / 730, abs=1e-8)
    assert rec["regions"] == ["ash", "fsn1", "hel1", "hil", "nbg1", "sin"]


def test_volumes_layout_changed_raises():
    with pytest.raises(RuntimeError, match="layout changed"):
        hp._volume_product_id("<html></html>")


def test_object_storage():
    page = hp._object_storage_page(_html("object-storage.html"))
    assert page["locations"] == ["fsn1", "hel1", "nbg1"]
    assert page["keys"] == ("CLOUD_84", "CLOUD_85", "CLOUD_86")
    products = {k: _product(k) for k in page["keys"]}
    recs = hp.build_object_storage(page, products, TS)
    assert [r["regions"] for r in recs] == [["fsn1"], ["hel1"], ["nbg1"]]
    r = recs[0]
    assert set(r) == OBJECT_KEYS
    assert r["type"] == "object-storage" and r["minimumMonthlyUSD"] == 7.99
    assert r["includedStorageGB"] == 1024 and r["includedTransferGB"] == 1024
    # $0.0123 per TB-hour -> per GiB-month
    assert r["pricePerGiBMonth"] == pytest.approx(0.0123 * hp.HOURS_PER_MONTH / 1024, abs=1e-6)
    assert r["egressPerGBUSD"] == pytest.approx(1.20 / 1024, abs=1e-6)


def test_fetch_functions_use_session():
    s = FakeSession()
    assert len(hp.fetch_ai(s)) == 3
    assert len(hp.fetch_storage(s)) == 1
    assert len(hp.fetch_object_storage(s)) == 3
    assert f"{hp.PRICE_API}/products/CLOUD_85" in s.urls
    assert not any("/v1/models" in u for u in s.urls)  # token-only endpoint never called

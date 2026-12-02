"""Tests for scripts/extras/ovh_products.py (fixtures trimmed from the real EU (IE) and US cloud catalogs)."""

import json
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.aggregate import PRODUCT_CATEGORY_MAP, merge_object_storage_records  # noqa: E402
from scripts.extras import ovh_products  # noqa: E402
from scripts.extras.ovh_products import (  # noqa: E402
    parse_ai,
    parse_databases,
    parse_object_storage,
    parse_storage,
)

FIXTURES = Path(__file__).parent / "fixtures" / "ovh_products"
EUR_USD = 1.1

# Exact record keys per category: the shape the other providers' raw records
# use and the fields src/components/ComparisonTable.astro product tables read.
# "raw" is extra and is stripped by aggregate_products.
AI_KEYS = {
    "provider", "type", "instanceType", "family", "modelName", "priceUSD_hourly",
    "pricePerMInputTokens", "pricePerMOutputTokens", "contextWindowK", "modality",
    "regions", "source", "lastUpdated", "pricingModel",
}
STORAGE_KEYS = {
    "provider", "type", "instanceType", "family", "priceUSD_monthly", "priceUSD_hourly",
    "storageGiB", "maxIops", "maxThroughputMBps", "regions", "regionPricing",
    "source", "lastUpdated", "pricingModel",
}
OBJECT_KEYS = {
    "provider", "type", "instanceType", "family", "storageClass", "pricePerGiBMonth",
    "pricePerGiBHour", "pricePerGetRequest", "pricePerPutRequest", "regions",
    "redundancy", "source", "lastUpdated", "pricingModel",
}
DB_KEYS = {
    "provider", "type", "instanceType", "family", "vCPU", "memoryGiB", "priceUSD_hourly",
    "priceUSD_monthly", "engine", "engineVersion", "deploymentOption", "licenseModel",
    "commitments", "regions", "regionPricing", "source", "lastUpdated", "pricingModel",
}


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _fake_convert(amount, from_currency, to_currency="USD"):
    assert from_currency == "EUR", f"unexpected conversion from {from_currency}"
    return amount * EUR_USD


@pytest.fixture(autouse=True)
def fixed_rates():
    with patch.object(ovh_products, "convert_currency", side_effect=_fake_convert) as conv:
        yield conv


@pytest.fixture
def eu():
    return _load("eu_cloud.json")


@pytest.fixture
def us():
    return _load("us_cloud.json")


def _keys_ok(records, expected, type_):
    assert records
    for r in records:
        assert set(r) - {"raw"} == expected, r["instanceType"]
        assert r["provider"] == "ovh"
        assert r["type"] == type_
        assert r["pricingModel"] == "on-demand"
        assert r["source"] == "ovh_cloud_catalog_api"
        assert r["regions"] and all(isinstance(x, str) for x in r["regions"])


# ---------------------------------------------------------------------------
# AI Endpoints
# ---------------------------------------------------------------------------

def test_ai_shape_and_routing(eu):
    recs = parse_ai(eu)
    _keys_ok(recs, AI_KEYS, "ai-model")
    assert PRODUCT_CATEGORY_MAP["ai-model"] == "ai"


def test_ai_groups_input_and_output_per_model(eu):
    recs = {r["instanceType"]: r for r in parse_ai(eu)}
    llama = recs["llama-3-3-70b-instruct"]
    # catalog 67 (1e-8 EUR per token) -> EUR 0.67 per million tokens
    assert llama["pricePerMInputTokens"] == pytest.approx(0.67 * EUR_USD)
    assert llama["pricePerMOutputTokens"] == pytest.approx(0.67 * EUR_USD)
    assert llama["modelName"] == "Meta-Llama-3_3-70B-Instruct"
    assert llama["family"] == "llama"
    assert llama["modality"] == "text"
    assert llama["priceUSD_hourly"] is None
    assert llama["contextWindowK"] is None
    assert llama["regions"] == ["GRA"]

    gpt = recs["gpt-oss-120b"]
    assert gpt["pricePerMInputTokens"] == pytest.approx(0.08 * EUR_USD)
    assert gpt["pricePerMOutputTokens"] == pytest.approx(0.40 * EUR_USD)
    assert recs["qwen-2-5-vl-72b-instruct"]["modality"] == "multimodal"


def test_ai_skips_embeddings_free_and_non_token_units(eu):
    types = {r["instanceType"] for r in parse_ai(eu)}
    assert types == {"llama-3-3-70b-instruct", "gpt-oss-120b", "qwen-2-5-vl-72b-instruct"}
    # bge-m3 (input only), olala (free), whisper (per second) are left out


# ---------------------------------------------------------------------------
# Block storage
# ---------------------------------------------------------------------------

def test_storage_shape_and_routing(eu, us):
    recs = parse_storage(eu, us)
    _keys_ok(recs, STORAGE_KEYS, "cloud-volume")
    assert PRODUCT_CATEGORY_MAP["cloud-volume"] == "storage"
    for r in recs:
        assert r["storageGiB"] is None  # per-GiB pricing
        assert sorted(r["regionPricing"]) == r["regions"]


def test_storage_prices_per_gib_month(eu, us):
    recs = {r["instanceType"]: r for r in parse_storage(eu, us)}
    assert set(recs) == {"classic", "high-speed", "high-speed-gen2", "high-speed-gen2-luks"}  # no snapshot

    hs = recs["high-speed"]
    # EUR 0.000119 / GB / hour -> ~EUR 0.08687 / GB / month (730 h, as on ovhcloud.com)
    assert hs["priceUSD_monthly"] == pytest.approx(0.000119 * 730 * EUR_USD)
    assert hs["priceUSD_hourly"] == pytest.approx(0.000119 * EUR_USD)
    assert hs["maxIops"] == 3000
    assert hs["family"] == "high-speed"

    gen2 = recs["high-speed-gen2"]
    assert gen2["maxIops"] == 20000
    assert gen2["maxThroughputMBps"] == 512
    assert recs["high-speed-gen2-luks"]["family"] == "high-speed-gen2"

    classic = recs["classic"]
    assert classic["maxIops"] == 500
    assert classic["maxThroughputMBps"] is None
    # regions: catalog 1-AZ list (GRA1/GRA3 -> GRA ...), 3-AZ addon, US catalog (USD, unconverted)
    assert {"GRA", "SBG", "BHS", "DE1", "UK1", "WAW", "SGP", "SYD"} <= set(classic["regions"])
    assert classic["regionPricing"]["EU-WEST-PAR"] == pytest.approx(0.000059 * 730 * EUR_USD)
    assert classic["regionPricing"]["US-EAST-VA"] == pytest.approx(0.000066 * 730)
    assert classic["regionPricing"]["US-WEST-OR"] == pytest.approx(0.000066 * 730)
    assert classic["priceUSD_monthly"] == classic["regionPricing"]["GRA"]


def test_storage_without_us_catalog(eu):
    recs = {r["instanceType"]: r for r in parse_storage(eu, None)}
    assert not any(r.startswith("US-") for rec in recs.values() for r in rec["regions"])


# ---------------------------------------------------------------------------
# Object storage
# ---------------------------------------------------------------------------

def test_object_storage_shape_and_routing(eu, us):
    recs = parse_object_storage(eu, us)
    _keys_ok(recs, OBJECT_KEYS, "object-storage")
    assert PRODUCT_CATEGORY_MAP["object-storage"] == "object-storage"


def test_object_storage_classes_and_prices(eu, us):
    recs = parse_object_storage(eu, us)
    eu_recs = {r["instanceType"]: r for r in recs if r["regions"][0] != "US-EAST-VA"}
    assert set(eu_recs) == {"ovh-s3-standard-1-az", "ovh-s3-standard-3-az", "ovh-s3-cold-archive-3-az"}

    std = eu_recs["ovh-s3-standard-1-az"]
    assert std["storageClass"] == "Standard"
    assert std["redundancy"] == "1-AZ"
    assert std["pricePerGiBMonth"] == pytest.approx(0.00000972 * 730 * EUR_USD)
    assert std["pricePerGiBHour"] == pytest.approx(0.00000972 * EUR_USD)
    assert std["pricePerGetRequest"] == 0.0 and std["pricePerPutRequest"] == 0.0  # free API calls

    std3 = eu_recs["ovh-s3-standard-3-az"]
    assert std3["pricePerGiBMonth"] == pytest.approx(0.00001917 * 730 * EUR_USD)  # first tier
    assert std3["regions"] == ["EU-WEST-PAR"]
    assert eu_recs["ovh-s3-cold-archive-3-az"]["storageClass"] == "Cold Archive"


def test_object_storage_merges_eu_and_us_in_aggregate(eu, us):
    merged = {r["instanceType"]: r for r in merge_object_storage_records(parse_object_storage(eu, us))}
    std = merged["ovh-s3-standard-1-az"]
    assert std["minPricePerGiBMonth"] == pytest.approx(0.00000972 * 730 * EUR_USD)
    assert std["maxPricePerGiBMonth"] == pytest.approx(0.00001111 * 730)
    assert {"GRA", "US-EAST-VA", "US-WEST-OR"} <= set(std["regions"])


# ---------------------------------------------------------------------------
# Databases
# ---------------------------------------------------------------------------

def test_databases_shape_and_routing(eu, us):
    recs = parse_databases(eu, us)
    _keys_ok(recs, DB_KEYS, "rds-instance")
    assert PRODUCT_CATEGORY_MAP["rds-instance"] == "database"
    for r in recs:
        assert sorted(r["regionPricing"]) == r["regions"]
        assert r["commitments"] == [] and r["engineVersion"] is None


def test_databases_cluster_price_and_regions(eu, us):
    recs = {r["instanceType"]: r for r in parse_databases(eu, us)}
    pg = recs["postgresql-business-db1-7"]
    # EUR 0.1899 / hour / node x 2 nodes = EUR 0.3798 / h, ~EUR 277.254 / month (ovhcloud.com)
    assert pg["priceUSD_hourly"] == pytest.approx(0.3798 * EUR_USD)
    assert pg["priceUSD_monthly"] == pytest.approx(0.3798 * EUR_USD * 730, rel=1e-6)
    assert pg["vCPU"] == 2 and pg["memoryGiB"] == 7.0
    assert pg["engine"] == "postgres"
    assert pg["family"] == "business"
    assert pg["deploymentOption"] == "single-az"
    assert pg["regionPricing"]["GRA"] == pytest.approx(0.3798 * EUR_USD)
    assert pg["regionPricing"]["SGP"] == pytest.approx(0.1937 * 2 * EUR_USD)   # .apac price
    assert pg["regionPricing"]["US-EAST-VA"] == pytest.approx(0.224 * 2)        # US catalog, USD
    assert pg["raw"]["nodes"] == 2


def test_databases_3az_and_engines(eu, us):
    recs = {r["instanceType"]: r for r in parse_databases(eu, us)}
    assert set(recs) == {
        "postgresql-business-db1-7",
        "postgresql-production-b3-8", "postgresql-production-b3-8-3az",
        "mysql-discovery-b3-4", "mysql-discovery-b3-4-3az",
        "valkey-production-b3-8",
    }  # no -compute / storage / backup components, free tier, or kafka
    pg3 = recs["postgresql-production-b3-8-3az"]
    assert pg3["regions"] == ["EU-WEST-PAR"]
    assert pg3["deploymentOption"] == "multi-az"
    assert pg3["priceUSD_hourly"] == pytest.approx(0.2362 * 2 * EUR_USD)
    # single node in a 3-AZ region is still one zone
    assert recs["mysql-discovery-b3-4-3az"]["deploymentOption"] == "single-az"
    assert recs["valkey-production-b3-8"]["engine"] == "valkey"


# ---------------------------------------------------------------------------
# Fetch wrappers: EU is required, US best-effort
# ---------------------------------------------------------------------------

@pytest.fixture
def clear_cache():
    ovh_products._cache.clear()
    yield
    ovh_products._cache.clear()


def test_fetch_raises_when_eu_catalog_fails(clear_cache):
    with patch.object(ovh_products, "get_json", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="eu"):
            ovh_products.fetch_storage()


def test_fetch_tolerates_us_failure(clear_cache, eu):
    def fake_get(session, url, **kw):
        if urlparse(url).hostname == "api.us.ovhcloud.com":
            raise RuntimeError("us down")
        return eu
    with patch.object(ovh_products, "get_json", side_effect=fake_get):
        recs = ovh_products.fetch_databases()
    assert recs and not any(r.startswith("US-") for rec in recs for r in rec["regions"])


def test_empty_catalog_raises():
    for fn in (parse_ai, parse_storage, parse_object_storage, parse_databases):
        with pytest.raises(RuntimeError):
            fn({"addons": []})


def test_catalog_without_products_returns_empty(eu):
    other = {"locale": eu["locale"], "addons": [{"planCode": "b3-8.consumption", "pricings": []}]}
    assert parse_ai(other) == []
    assert parse_storage(other) == []
    assert parse_object_storage(other) == []
    assert parse_databases(other) == []

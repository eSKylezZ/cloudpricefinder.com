"""Tests for scripts/extras/scaleway_products.py (real catalog fixtures, no network)."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.extras import scaleway_products as sp  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "scaleway"
EUR_USD = 1.1
_REAL_FETCH = sp._fetch_catalog

# Keys the published product files carry for each category (data/products/*),
# i.e. what ComparisonTable.astro reads.
STORAGE_KEYS = {
    "provider", "type", "instanceType", "family", "priceUSD_monthly", "priceUSD_hourly",
    "storageGiB", "maxIops", "maxThroughputMBps", "regions", "regionPricing", "source",
    "lastUpdated", "pricingModel",
}
OBJECT_KEYS = {
    "provider", "type", "instanceType", "family", "storageClass", "pricePerGiBMonth",
    "pricePerGiBHour", "pricePerGetRequest", "pricePerPutRequest", "regions", "redundancy",
    "source", "lastUpdated", "pricingModel",
}
DB_KEYS = {
    "provider", "type", "instanceType", "family", "vCPU", "memoryGiB", "priceUSD_hourly",
    "priceUSD_monthly", "engine", "engineVersion", "deploymentOption", "licenseModel",
    "commitments", "regions", "regionPricing", "source", "lastUpdated", "pricingModel",
}
AI_KEYS = {
    "provider", "type", "instanceType", "family", "modelName", "priceUSD_hourly",
    "pricePerMInputTokens", "pricePerMOutputTokens", "contextWindowK", "modality", "regions",
    "source", "lastUpdated", "pricingModel",
}
AI_OPTIONAL = {"pricePerMCachedInputTokens", "pricePerMBatchInputTokens", "pricePerMBatchOutputTokens"}


def _fixture(product_type):
    path = FIXTURES / f"{product_type}.json"
    if not path.exists():
        raise RuntimeError(f"no fixture for {product_type}")
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def offline():
    sp._cache.clear()
    with patch.object(sp, "_fetch_catalog", side_effect=_fixture), \
         patch.object(sp, "convert_currency", side_effect=lambda a, f, t="USD": a * EUR_USD):
        yield
    sp._cache.clear()


def _by(records, *keys):
    return {tuple(r[k] for k in keys) if len(keys) > 1 else r[keys[0]]: r for r in records}


# ---------------------------------------------------------------------------
# Block storage
# ---------------------------------------------------------------------------

def test_block_storage_shape_and_prices():
    recs = sp.fetch_storage()
    by = _by(recs, "instanceType")
    assert set(by) == {"sbs-5k", "sbs-15k", "b_ssd", "block-snapshot"}  # retired SKU excluded
    for r in recs:
        assert STORAGE_KEYS <= set(r) <= STORAGE_KEYS | {"storageMedia"}
        assert r["priceUSD_hourly"] == pytest.approx(r["priceUSD_monthly"] / 730, rel=1e-4)
    k5 = by["sbs-5k"]
    assert k5["type"] == "cloud-volume"
    assert k5["priceUSD_monthly"] == pytest.approx(0.000129999 * 730 * EUR_USD, rel=1e-6)
    assert k5["maxIops"] == 5000
    assert k5["regions"] == ["fr-par-1", "nl-ams-1"]
    assert set(k5["regionPricing"]) == {"fr-par-1", "nl-ams-1"}
    assert by["sbs-15k"]["maxIops"] == 15000
    assert by["block-snapshot"]["type"] == "cloud-snapshot"


# ---------------------------------------------------------------------------
# Object storage
# ---------------------------------------------------------------------------

def test_object_storage_shape_and_prices():
    recs = sp.fetch_object_storage()
    by = {(r["instanceType"], r["regions"][0]): r for r in recs}
    assert all(len(r["regions"]) == 1 for r in recs)  # per-region raw records
    assert set(by) == {
        ("scaleway-standard-multi-az", "fr-par"), ("scaleway-standard-multi-az", "nl-ams"),
        ("scaleway-standard-one-zone", "fr-par"), ("scaleway-glacier", "fr-par"),
    }  # retired "Standard", egress and restore SKUs are not storage classes
    for r in recs:
        assert set(r) == OBJECT_KEYS
        assert r["type"] == "object-storage"
        assert r["pricePerGiBHour"] == pytest.approx(r["pricePerGiBMonth"] / HOURS_PER_MONTH)
    maz = by[("scaleway-standard-multi-az", "fr-par")]
    assert maz["storageClass"] == "Standard Multi-AZ"
    assert maz["pricePerGiBMonth"] == pytest.approx(0.000022 * 730 * EUR_USD, rel=1e-6)
    glacier = by[("scaleway-glacier", "fr-par")]
    # Glacier catalog price is per GB per day (~EUR 0.0025/GB/month)
    assert glacier["pricePerGiBMonth"] == pytest.approx(0.000082 * 365.25 / 12 * EUR_USD, rel=1e-6)
    assert glacier["pricePerGiBMonth"] < by[("scaleway-standard-one-zone", "fr-par")]["pricePerGiBMonth"]


# ---------------------------------------------------------------------------
# Managed databases
# ---------------------------------------------------------------------------

def test_databases_shape_engines_and_prices():
    recs = sp.fetch_databases()
    for r in recs:
        assert set(r) == DB_KEYS
        assert r["type"] == "rds-instance"
        assert r["priceUSD_monthly"] == pytest.approx(r["priceUSD_hourly"] * HOURS_PER_MONTH, rel=1e-5)
    by = _by(recs, "instanceType", "engine", "deploymentOption")
    pro = by[("db-pro2-xxs", "postgres", "single-az")]
    # node 0.0583 + management 0.0517 = EUR 0.110/h (scaleway.com "main node" price)
    assert pro["priceUSD_hourly"] == pytest.approx(0.110 * EUR_USD, rel=1e-6)
    assert (pro["vCPU"], pro["memoryGiB"]) == (2, 8.0)
    assert pro["regions"] == ["fr-par"]
    ha = by[("db-pro2-xxs", "postgres", "high-availability")]
    assert ha["priceUSD_hourly"] == pytest.approx((2 * 0.0583 + 0.0517) * EUR_USD, rel=1e-6)
    # engines share SKUs -> one record per engine
    assert by[("db-pro2-xxs", "mysql", "single-az")]["priceUSD_hourly"] == pro["priceUSD_hourly"]
    pop = by[("db-pop2-2c-8g", "postgres", "single-az")]
    assert (pop["vCPU"], pop["memoryGiB"]) == (2, 8.0)
    mongo = by[("mgdb-pro2-xxs", "mongodb", "single-az")]
    assert mongo["priceUSD_hourly"] == pytest.approx((0.093 + 0.0821) * EUR_USD, rel=1e-6)
    assert not any(k[0] == "mgdb-play2-pico" for k in by)  # retired node SKU
    redis = by[("red1-micro", "redis", "single-az")]
    assert (redis["vCPU"], redis["memoryGiB"]) == (2, 2.0)
    assert redis["regions"] == ["fr-par", "nl-ams"]


# ---------------------------------------------------------------------------
# Generative APIs
# ---------------------------------------------------------------------------

def test_ai_shape_and_prices():
    recs = sp.fetch_ai()
    by = _by(recs, "modelName")
    assert set(by) == {"llama-3.3-70b-instruct", "deepseek-v4-flash-0731", "qwen3-embedding-8b"}
    for r in recs:
        assert AI_KEYS <= set(r) <= AI_KEYS | AI_OPTIONAL
        assert r["type"] == "ai-model" and r["priceUSD_hourly"] is None
    llama = by["llama-3.3-70b-instruct"]
    assert llama["instanceType"] == "llama-3-3-70b-instruct"
    assert llama["pricePerMInputTokens"] == pytest.approx(0.9 * EUR_USD)
    assert llama["pricePerMOutputTokens"] == pytest.approx(0.9 * EUR_USD)
    assert llama["pricePerMBatchInputTokens"] == pytest.approx(0.45 * EUR_USD)
    assert llama["regions"] == ["fr-par"]
    ds = by["deepseek-v4-flash-0731"]  # preview status is kept
    assert ds["pricePerMCachedInputTokens"] == pytest.approx(0.08 * EUR_USD)
    assert by["qwen3-embedding-8b"]["pricePerMOutputTokens"] is None


# ---------------------------------------------------------------------------
# Failure handling
# ---------------------------------------------------------------------------

def test_empty_catalog_raises():
    with patch.object(sp, "get_json", return_value={"products": [], "total_count": 0}):
        with pytest.raises(RuntimeError):
            _REAL_FETCH("block_storage")


def test_catalog_pagination_and_filter_params():
    pages = [{"products": [{"sku": f"a{i}"} for i in range(sp.PAGE_SIZE)], "total_count": sp.PAGE_SIZE + 1},
             {"products": [{"sku": "last"}], "total_count": sp.PAGE_SIZE + 1}]
    with patch.object(sp, "get_json", side_effect=pages) as gj:
        out = _REAL_FETCH("generative_apis")
    assert len(out) == sp.PAGE_SIZE + 1
    assert [c.args[2]["page"] for c in gj.call_args_list] == ["1", "2"]
    assert gj.call_args_list[0].args[2]["product_types"] == "generative_apis"


def test_unparseable_sellable_skus_raise():
    # node SKUs without their management fee cannot be priced -> format change, raise
    rdb = [p for p in _fixture("managed_relational_database")
           if "management" not in (p.get("properties") or {}).get("managed_relational_database", {})]

    def fake(product_type):
        return rdb if product_type == "managed_relational_database" else []

    with patch.object(sp, "_fetch_catalog", side_effect=fake):
        with pytest.raises(RuntimeError):
            sp.fetch_databases()


def test_fetch_failure_propagates():
    with patch.object(sp, "_fetch_catalog", side_effect=RuntimeError("HTTP 503")):
        with pytest.raises(RuntimeError):
            sp.fetch_ai()


def test_only_retired_skus_is_legitimately_empty():
    retired = _fixture("block_storage")
    for p in retired:
        p["status"] = "retired"
    with patch.object(sp, "_fetch_catalog", return_value=retired):
        assert sp.fetch_storage() == []

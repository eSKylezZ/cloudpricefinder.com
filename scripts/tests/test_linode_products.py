"""Tests for extras/linode_products (fixtures trimmed from the live public Linode API)."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.extras import linode_products as lp  # noqa: E402
from scripts.fetch_linode import LINODE_REGIONS_URL  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "linode_products"
TS = "2026-12-02T04:00:00+00:00"


def _load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))["data"]


REGIONS = _load("regions")  # us-ord, id-cgk, br-gru, se-sto (no Object Storage), ap-south (no DBaaS)
URL_DATA = {
    LINODE_REGIONS_URL: REGIONS,
    lp.VOLUME_TYPES_URL: _load("volumes_types"),
    lp.OBJECT_STORAGE_TYPES_URL: _load("object_storage_types"),
    lp.DATABASE_TYPES_URL: _load("databases_types"),
}


def _fake_pages(data):
    return lambda session, url: data[url]


# Keys the published products of other providers carry (data/products/*/<category>.json).
STORAGE_KEYS = {
    "provider", "type", "instanceType", "family", "priceUSD_monthly", "priceUSD_hourly",
    "storageGiB", "maxIops", "maxThroughputMBps", "regions", "source", "lastUpdated", "pricingModel",
}
OBJECT_KEYS = {
    "provider", "type", "instanceType", "family", "storageClass", "pricePerGiBMonth",
    "pricePerGiBHour", "pricePerGetRequest", "pricePerPutRequest", "regions", "redundancy",
    "source", "lastUpdated", "pricingModel",
}
DB_KEYS = {
    "provider", "type", "instanceType", "family", "vCPU", "memoryGiB", "priceUSD_hourly",
    "priceUSD_monthly", "engine", "engineVersion", "deploymentOption", "licenseModel",
    "commitments", "regions", "source", "lastUpdated", "pricingModel",
}


# --- Block Storage ---------------------------------------------------------


def test_storage_record_shape_and_region_pricing():
    recs = lp.build_storage(URL_DATA[lp.VOLUME_TYPES_URL], REGIONS, TS)
    assert len(recs) == 1
    r = recs[0]
    assert STORAGE_KEYS <= set(r)
    assert r["type"] == "cloud-volume" and r["provider"] == "linode"
    assert r["instanceType"] == "block-storage"
    assert r["priceUSD_monthly"] == 0.1
    assert r["priceUSD_hourly"] == pytest.approx(0.1 / 730, rel=1e-4)
    assert r["storageGiB"] is None
    assert set(r["regions"]) == {"us-ord", "id-cgk", "br-gru", "se-sto", "ap-south"}
    # regionPricing covers every region; overrides for Jakarta / Sao Paulo.
    assert set(r["regionPricing"]) == set(r["regions"])
    assert r["regionPricing"]["id-cgk"] == 0.12
    assert r["regionPricing"]["br-gru"] == 0.14
    assert r["regionPricing"]["us-ord"] == 0.1


def test_storage_omits_region_pricing_when_uniform():
    vt = [{"id": "volume", "price": {"hourly": 0.00015, "monthly": 0.1}, "region_prices": []}]
    (r,) = lp.build_storage(vt, REGIONS, TS)
    assert "regionPricing" not in r


# --- Object Storage --------------------------------------------------------


def test_object_storage_one_record_per_capable_region():
    recs = lp.build_object_storage(URL_DATA[lp.OBJECT_STORAGE_TYPES_URL], REGIONS, TS)
    by_region = {r["regions"][0]: r for r in recs}
    assert set(by_region) == {"us-ord", "id-cgk", "br-gru"}  # se-sto/ap-south lack Object Storage
    for r in recs:
        assert OBJECT_KEYS <= set(r)
        assert r["type"] == "object-storage"
        assert r["instanceType"] == "linode-object-storage"
        assert len(r["regions"]) == 1
        assert r["pricePerGiBHour"] == pytest.approx(r["pricePerGiBMonth"] / HOURS_PER_MONTH)
        assert r["minimumMonthlyUSD"] == 5.0
        assert r["includedTransferGB"] == 1000
    assert by_region["us-ord"]["pricePerGiBMonth"] == 0.02
    assert by_region["id-cgk"]["pricePerGiBMonth"] == 0.024
    assert by_region["br-gru"]["pricePerGiBMonth"] == 0.028


def test_object_storage_merges_like_other_providers():
    from scripts.aggregate import merge_object_storage_records

    recs = lp.build_object_storage(URL_DATA[lp.OBJECT_STORAGE_TYPES_URL], REGIONS, TS)
    (merged,) = merge_object_storage_records(recs)
    assert merged["minPricePerGiBMonth"] == 0.02
    assert merged["maxPricePerGiBMonth"] == 0.028
    assert merged["regions"] == ["br-gru", "id-cgk", "us-ord"]


def test_object_storage_without_overage_type_is_empty():
    base_only = [t for t in URL_DATA[lp.OBJECT_STORAGE_TYPES_URL] if t["id"] == "objectstorage"]
    assert lp.build_object_storage(base_only, REGIONS, TS) == []


# --- Managed Databases -----------------------------------------------------


def test_databases_engines_sizes_and_specs():
    recs = lp.build_databases(URL_DATA[lp.DATABASE_TYPES_URL], REGIONS, TS)
    for r in recs:
        assert DB_KEYS <= set(r)
        assert r["type"] == "rds-instance"
        assert r["engine"] in {"mysql", "postgres"}
        assert r["deploymentOption"] in {"single-node", "ha-3-node"}
        assert "ap-south" not in r["regions"] and "us-ord" in r["regions"]
        assert "regionPricing" not in r
    # 3 mysql/postgres node types x 2 engines x 2 sizes; g8 is Valkey-only, 2-node skipped.
    assert len(recs) == 12
    assert not any(r["instanceType"] == "g8-dedicated-4-2" for r in recs)

    key = {(r["instanceType"], r["engine"], r["deploymentOption"]): r for r in recs}
    ha = key[("g6-dedicated-2", "mysql", "ha-3-node")]
    assert ha["priceUSD_monthly"] == 206.0
    assert ha["priceUSD_hourly"] == 0.307
    assert (ha["vCPU"], ha["memoryGiB"], ha["diskSizeGB"]) == (2, 4.0, 58.0)
    assert ha["family"] == "dedicated"
    assert key[("g6-dedicated-2", "postgres", "single-node")]["priceUSD_monthly"] == 68.0
    assert key[("g6-nanode-1", "mysql", "single-node")]["priceUSD_monthly"] == 16.0


def test_databases_monthly_falls_back_to_hourly():
    t = [{"id": "x", "class": "dedicated", "vcpus": 2, "memory": 4096, "disk": 1024,
          "engines": {"mysql": [{"quantity": 1, "price": {"hourly": 0.1, "monthly": None}}]}}]
    (r,) = lp.build_databases(t, REGIONS, TS)
    assert r["priceUSD_monthly"] == pytest.approx(0.1 * HOURS_PER_MONTH, abs=1e-3)


# --- fetch_* entry points --------------------------------------------------


def test_fetch_functions_use_endpoints():
    with patch.object(lp, "_fetch_all_pages", _fake_pages(URL_DATA)):
        assert len(lp.fetch_storage()) == 1
        assert len(lp.fetch_object_storage()) == 3
        assert len(lp.fetch_databases()) == 12


@pytest.mark.parametrize("fn", [lp.fetch_storage, lp.fetch_object_storage, lp.fetch_databases])
def test_fetch_raises_on_http_failure(fn):
    def boom(session, url):
        raise requests.ConnectionError("down")

    with patch.object(lp, "_fetch_all_pages", boom):
        with pytest.raises(RuntimeError):
            fn()


@pytest.mark.parametrize("fn,url", [
    (lp.fetch_storage, lp.VOLUME_TYPES_URL),
    (lp.fetch_object_storage, lp.OBJECT_STORAGE_TYPES_URL),
    (lp.fetch_databases, lp.DATABASE_TYPES_URL),
])
def test_fetch_empty_types_returns_empty_but_unparseable_raises(fn, url):
    with patch.object(lp, "_fetch_all_pages", _fake_pages({**URL_DATA, url: []})):
        assert fn() == []
    junk = [{"id": "junk", "price": {}, "region_prices": [], "engines": {}}]
    with patch.object(lp, "_fetch_all_pages", _fake_pages({**URL_DATA, url: junk})):
        with pytest.raises(RuntimeError):
            fn()


def test_fetch_raises_without_regions():
    with patch.object(lp, "_fetch_all_pages", _fake_pages({**URL_DATA, LINODE_REGIONS_URL: []})):
        with pytest.raises(RuntimeError):
            lp.fetch_storage()

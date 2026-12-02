"""Tests for fetch_scaleway (fixture trimmed from the real public catalog, no network)."""

import copy
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import fetch_scaleway  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "scaleway"
EUR_USD = 1.1


def _catalog():
    return json.loads((FIXTURES / "compute.json").read_text(encoding="utf-8"))


def _fake_convert(amount, from_currency, to_currency="USD"):
    assert from_currency == "EUR"
    return amount * EUR_USD


@pytest.fixture(autouse=True)
def fixed_rates():
    with patch.object(fetch_scaleway, "convert_currency", side_effect=_fake_convert):
        yield


def _run(products):
    with patch.object(fetch_scaleway, "_fetch_all_products", return_value=products):
        records = fetch_scaleway.ScalewayFetcher().fetch_all()
    return fetch_scaleway._validate_output(records)


@pytest.fixture
def records():
    recs = _run(_catalog())
    types = [r["instanceType"] for r in recs]
    assert len(types) == len(set(types)), "duplicate instanceType records"
    return {r["instanceType"]: r for r in recs}


# ---------------------------------------------------------------------------
# Per-minute GPU instances
# ---------------------------------------------------------------------------

def test_minute_priced_gpu_converted_to_hourly(records):
    l4 = records["L4-1-24G"]
    assert l4["type"] == "cloud-server"
    assert l4["family"] == "gpu"
    assert l4["priceUSD_hourly"] == pytest.approx(0.013125 * 60 * EUR_USD, rel=1e-6)
    assert l4["priceUSD_monthly"] == pytest.approx(l4["priceUSD_hourly"] * HOURS_PER_MONTH, rel=1e-6)
    assert l4["originalPrice"]["hourly"] == pytest.approx(0.7875)
    assert l4["regions"] == ["fr-par-1", "fr-par-2", "pl-waw-2"]
    assert l4["raw"]["price_unit"] == "minute"
    assert l4["vCPU"] == 8 and l4["memoryGiB"] == 48.0


def test_gpu_field_shape(records):
    assert records["L4-1-24G"]["gpu"] == {"count": 1, "type": "NVIDIA L4", "memoryGiB": 24.0}
    assert records["H100-1-80G"]["gpu"] == {"count": 1, "type": "NVIDIA H100 PCIe", "memoryGiB": 80.0}
    # memoryGiB is the server's total GPU memory (AWS convention)
    assert records["H100-SXM-8-80G"]["gpu"] == {"count": 8, "type": "NVIDIA H100 SXM", "memoryGiB": 640.0}
    # name without a memory suffix -> per-GPU table
    assert records["RENDER-S"]["gpu"] == {"count": 1, "type": "NVIDIA Tesla P100", "memoryGiB": 16.0}
    assert "price_unit" not in records["RENDER-S"]["raw"]
    assert "gpu" not in records["PRO2-XXS"]


def test_hourly_sku_wins_over_minute_sku_for_same_offer():
    products = _catalog()
    minute = next(p for p in products if p["sku"] == "/instance/server/l4_1_24g/fr-par-1")
    hourly = copy.deepcopy(minute)
    hourly["sku"] = "/instance/server/l4_1_24g/hourly/fr-par-1"
    hourly["unit_of_measure"] = {"unit": "hour", "size": 1}
    hourly["price"]["retail_price"] = {"currency_code": "EUR", "units": 0, "nanos": 750000000}
    recs = [r for r in _run(products + [hourly]) if r["instanceType"] == "L4-1-24G"]
    assert len(recs) == 1
    assert recs[0]["originalPrice"]["hourly"] == pytest.approx(0.75)
    assert "price_unit" not in recs[0]["raw"]


# ---------------------------------------------------------------------------
# Status filter
# ---------------------------------------------------------------------------

def test_retired_skus_are_excluded(records):
    for retired in ("AMP2-C1", "ENT1-S", "2-HC-XL", "M4-L"):
        assert retired not in records


def test_status_filter_keeps_preview_and_public_beta():
    products = _catalog()
    for p in products:
        if p.get("sku") == "/instance/server/pro2_xxs/fr-par-1":
            p["status"] = "preview"
        if p.get("sku") == "/instance/server/pro2_xxs/fr-par-2":
            p["status"] = "public_beta"
        if p.get("sku") == "/instance/server/pro2_xxs/fr-par-3":
            p["status"] = "end_of_sale"
    pro2 = {r["instanceType"]: r for r in _run(products)}["PRO2-XXS"]
    assert "fr-par-1" in pro2["regions"] and "fr-par-2" in pro2["regions"]
    assert "fr-par-3" not in pro2["regions"]


# ---------------------------------------------------------------------------
# Apple silicon
# ---------------------------------------------------------------------------

def test_apple_silicon_records(records):
    m2 = records["M2-M"]
    assert m2["type"] == "dedicated-server"
    assert m2["family"] == "apple-silicon"
    assert m2["architecture"] == "arm64"
    assert m2["operatingSystem"] == "macOS"
    assert m2["vCPU"] == 8 and m2["memoryGiB"] == 16.0
    assert m2["priceUSD_hourly"] == pytest.approx(0.17 * EUR_USD)
    assert m2["priceUSD_monthly"] == pytest.approx(115 * EUR_USD)  # listed monthly plan
    assert m2["regions"] == ["fr-par-1"]
    assert "gpu" not in m2  # hardware.gpu counts integrated GPU cores
    assert records["M2-L-ASAHI"]["operatingSystem"] == "Linux"
    assert not any("Bandwidth" in t for t in records)


# ---------------------------------------------------------------------------
# Elastic Metal / Dedibox
# ---------------------------------------------------------------------------

def test_elastic_metal_monthly_only_offer(records):
    mi = records["EM-T830E-MI325X"]
    assert mi["type"] == "dedicated-server"
    assert mi["priceUSD_monthly"] == pytest.approx(19699.99 * EUR_USD, rel=1e-6)
    assert mi["priceUSD_hourly"] == pytest.approx(19699.99 / HOURS_PER_MONTH * EUR_USD, rel=1e-5)
    assert mi["originalPrice"]["monthly"] == pytest.approx(19699.99)
    assert mi["raw"]["price_unit"] == "month"
    assert mi["gpu"] == {"count": 8, "type": "AMD Instinct MI325X", "memoryGiB": 2048.0}


def test_elastic_metal_hourly_offer_keeps_hourly_price(records):
    em = records["EM-T220E-L40S"]
    assert em["originalPrice"]["hourly"] == pytest.approx(4.11)
    assert em["priceUSD_monthly"] == pytest.approx(em["priceUSD_hourly"] * HOURS_PER_MONTH, rel=1e-6)
    assert em["gpu"] == {"count": 2, "type": "NVIDIA L40S", "memoryGiB": 96.0}
    assert "price_unit" not in em["raw"]


def test_dedibox_gpu_field(records):
    assert records["gpu-10-l40s"]["gpu"] == {"count": 2, "type": "NVIDIA L40S", "memoryGiB": 96.0}
    assert "gpu" not in records["core-10-l"]


def test_record_shape_unchanged_for_cloud_servers(records):
    assert set(records["PRO2-XXS"]) == {
        "provider", "type", "instanceType", "vCPU", "memoryGiB", "architecture", "family",
        "priceUSD_hourly", "priceUSD_monthly", "originalPrice", "regions", "locationDetails",
        "commitments", "source", "description", "lastUpdated", "raw",
    }

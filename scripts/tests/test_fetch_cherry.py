"""Tests for fetch_cherry (fixtures trimmed from a real /v1/plans response)."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import fetch_cherry  # noqa: E402
from scripts.fetch_cherry import build_instance, parse_gpu  # noqa: E402

TS = "2026-12-02T04:00:00+00:00"


def _pricing(monthly, hourly, spot=None):
    p = [
        {"id": 3, "unit": "Monthly", "price": monthly, "currency": "EUR", "taxed": False},
        {"id": 6, "unit": "Annually", "price": monthly * 10, "currency": "EUR", "taxed": False},
        {"id": 37, "unit": "Hourly", "price": hourly, "currency": "EUR", "taxed": False},
    ]
    if spot:
        p.append({"id": 38, "unit": "Spot hourly", "price": spot, "currency": "EUR", "taxed": False})
    return p


LT = {"id": 1, "name": "Lithuania", "region_iso_2": "LT", "slug": "LT-Siauliai",
      "location": "Lithuania, Šiauliai", "stock_qty": 5}
US = {"id": 3, "name": "Chicago, US", "region_iso_2": "US", "slug": "US-Chicago",
      "location": "United States, Chicago", "stock_qty": 0}

BARE_METAL = {
    "slug": "amd-ryzen-7950x", "title": "AMD Ryzen 7950X", "type": "baremetal", "category": "lightweight",
    "specs": {"cpus": {"count": 1, "name": "AMD Ryzen 7950X", "cores": 16, "threads": 32},
              "memory": {"total": 128, "unit": "GB"},
              "storage": [{"count": 2, "size": 1, "unit": "TB", "type": "NVMe"}]},
    "pricing": _pricing(199.0, 0.341, spot=0.27),
    "available_regions": [LT, US],
}

VPS = {
    "slug": "B2-1-1gb-20s-shared", "title": "Cloud VPS 1", "type": "vps", "category": "Shared resources",
    "specs": {"cpus": {"count": 1, "name": "1 vCore", "cores": 1, "threads": 1},
              "memory": {"total": 1, "unit": "GB"},
              "storage": [{"count": 1, "size": 20, "unit": "GB", "type": "SSD"}]},
    "pricing": _pricing(3.0, 0.015),
    "available_regions": [LT],
}

ARM_VDS = {
    "slug": "G1-4-24gb-100nv-arm64-ded", "title": "ARM VDS 4", "type": "arm-vds",
    "specs": {"cpus": {"count": 1, "name": "4 x AmpereONE A192-32X", "cores": 4, "threads": 4},
              "memory": {"total": 24, "unit": "GB"},
              "storage": [{"count": 1, "size": 100, "unit": "GB"}]},
    "pricing": _pricing(59.0, 0.101),
    "available_regions": [LT],
}


def _fake_eur(amount, from_currency, to_currency="USD"):
    assert from_currency == "EUR"
    return amount * 1.1


@pytest.fixture(autouse=True)
def fixed_rate():
    with patch.object(fetch_cherry, "convert_currency", side_effect=_fake_eur):
        yield


def test_bare_metal_mapping_and_eur_conversion():
    inst = build_instance(BARE_METAL, TS)
    assert inst["type"] == "dedicated-server"
    assert inst["family"] == "bare-metal"
    assert inst["tenancy"] == "dedicated"
    assert inst["vCPU"] == 32  # threads
    assert inst["diskSizeGB"] == 2000
    assert inst["priceUSD_hourly"] == round(0.341 * 1.1, 6)
    assert inst["priceUSD_monthly"] == round(199.0 * 1.1, 4)
    assert inst["originalPrice"] == {"hourly": 0.341, "monthly": 199.0, "currency": "EUR"}
    assert inst["regions"] == ["LT-Siauliai", "US-Chicago"]
    assert inst["locationDetails"][1]["city"] == "Chicago"
    assert inst["locationDetails"][0]["country"] == "Lithuania"
    assert "regionPricing" not in inst
    assert inst["commitments"] == []


def test_vps_keeps_published_monthly_below_hourly_times_730():
    inst = build_instance(VPS, TS)
    assert inst["type"] == "cloud-server"
    assert inst["family"] == "vps"
    assert inst["tenancy"] == "shared"
    assert inst["architecture"] == "x86_64"
    assert inst["priceUSD_monthly"] == round(3.0 * 1.1, 4)


def test_arm_plan_architecture():
    inst = build_instance(ARM_VDS, TS)
    assert inst["architecture"] == "arm64"
    assert inst["type"] == "cloud-server"
    assert inst["family"] == "arm-vds"


def test_plan_without_regions_is_skipped():
    assert build_instance({**VPS, "available_regions": []}, TS) is None


def test_gpu_parsing_best_effort():
    assert parse_gpu(BARE_METAL["specs"]) is None
    specs = {"gpus": {"count": 2, "name": "NVIDIA A40 48GB"}}
    assert parse_gpu(specs) == {"count": 2, "type": "NVIDIA A40", "memoryGiB": 96.0}


def test_fetch_raises_when_too_few_plans():
    with patch.object(fetch_cherry, "get_json", return_value=[VPS, BARE_METAL]):
        with pytest.raises(RuntimeError, match="Too few"):
            fetch_cherry.fetch_cherry_data()

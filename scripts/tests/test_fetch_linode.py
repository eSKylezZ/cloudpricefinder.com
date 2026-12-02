"""Tests for fetch_linode (fixtures trimmed from real /v4/linode/types and /v4/regions)."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import fetch_linode  # noqa: E402
from scripts.fetch_linode import build_instance, build_instances, parse_gpu  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

TS = "2026-12-02T04:00:00+00:00"

REGIONS = [
    {"id": "us-ord", "label": "Chicago, IL", "country": "us", "site_type": "core",
     "capabilities": ["Linodes", "GPU Linodes", "Premium Plans", "NETINT Quadra T1U"]},
    {"id": "br-gru", "label": "Sao Paulo, BR", "country": "br", "site_type": "core",
     "capabilities": ["Linodes", "Premium Plans"]},
    {"id": "id-cgk", "label": "Jakarta, ID", "country": "id", "site_type": "core",
     "capabilities": ["Linodes", "GPU Linodes", "Premium Plans"]},
    {"id": "us-edge-1", "label": "Edge, US", "country": "us", "site_type": "distributed",
     "capabilities": ["Linodes"]},
]

NANODE = {
    "id": "g6-nanode-1", "label": "Nanode 1GB", "class": "nanode",
    "price": {"hourly": 0.0075, "monthly": 5.0},
    "region_prices": [{"id": "id-cgk", "hourly": 0.009, "monthly": 6.0},
                      {"id": "br-gru", "hourly": 0.0105, "monthly": 7.0}],
    "memory": 1024, "disk": 25600, "vcpus": 1, "gpus": 0, "accelerated_devices": 0,
}

GPU_RTX6000 = {
    "id": "g1-gpu-rtx6000-2", "label": "Dedicated 64GB + RTX6000 GPU x2", "class": "gpu",
    "price": {"hourly": 3.0, "monthly": None}, "region_prices": [],
    "memory": 65536, "disk": 1310720, "vcpus": 16, "gpus": 2, "accelerated_devices": 0,
}

GPU_ADA = {
    "id": "g2-gpu-rtx4000a1-s", "label": "RTX4000 Ada x1 Small", "class": "gpu",
    "price": {"hourly": 0.52, "monthly": None}, "region_prices": [],
    "memory": 16384, "disk": 524288, "vcpus": 4, "gpus": 1, "accelerated_devices": 0,
}

PREMIUM = {
    "id": "g7-premium-2", "label": "Premium 4GB", "class": "premium",
    "price": {"hourly": 0.0645, "monthly": 43.0}, "region_prices": [],
    "memory": 4096, "disk": 81920, "vcpus": 2, "gpus": 0, "accelerated_devices": 0,
}


def test_basic_fields_and_units():
    inst = build_instance(NANODE, REGIONS[:3], TS)
    assert inst["provider"] == "linode"
    assert inst["type"] == "cloud-server"
    assert inst["family"] == "nanode"
    assert inst["memoryGiB"] == 1.0
    assert inst["diskSizeGB"] == 25
    assert inst["priceUSD_hourly"] == 0.0075
    assert inst["priceUSD_monthly"] == 5.0
    assert inst["lastUpdated"] == TS
    assert inst["commitments"] == []
    assert inst["source"] == "linode_public_api"


def test_region_pricing_overrides_with_base_fallback():
    inst = build_instance(NANODE, REGIONS[:3], TS)
    assert inst["regionPricing"] == {"us-ord": 0.0075, "br-gru": 0.0105, "id-cgk": 0.009}


def test_no_region_pricing_when_uniform():
    inst = build_instance(PREMIUM, REGIONS[:3], TS)
    assert "regionPricing" not in inst


def test_gpu_parsing_and_monthly_fallback():
    inst = build_instance(GPU_RTX6000, REGIONS[:3], TS)
    assert inst["gpu"] == {"count": 2, "type": "NVIDIA Quadro RTX 6000", "memoryGiB": 48}
    assert inst["priceUSD_monthly"] == round(3.0 * HOURS_PER_MONTH, 4)
    # GPU plans only land in regions with the GPU capability
    assert inst["regions"] == ["us-ord", "id-cgk"]
    assert parse_gpu(GPU_ADA) == {"count": 1, "type": "NVIDIA RTX 4000 Ada", "memoryGiB": 20}
    assert parse_gpu(NANODE) is None


def test_distributed_regions_excluded_and_location_details():
    out = build_instances([NANODE], REGIONS, TS)
    assert out[0]["regions"] == ["us-ord", "br-gru", "id-cgk"]
    assert out[0]["locationDetails"][1] == {
        "code": "br-gru", "city": "Sao Paulo", "country": "Brazil", "countryCode": "BR", "region": "br-gru"}


def test_fetch_raises_when_too_few_plans():
    def fake_get(session, url, params=None, **kw):
        if url.endswith("/regions"):
            return {"data": REGIONS, "page": 1, "pages": 1}
        return {"data": [NANODE, PREMIUM], "page": 1, "pages": 1}

    with patch.object(fetch_linode, "get_json", side_effect=fake_get):
        with pytest.raises(RuntimeError, match="Too few"):
            fetch_linode.fetch_linode_data()


def test_pagination_follows_pages():
    calls = []

    def fake_get(session, url, params=None, **kw):
        calls.append(params["page"])
        return {"data": [{"id": f"t{params['page']}"}], "page": params["page"], "pages": 3}

    with patch.object(fetch_linode, "get_json", side_effect=fake_get):
        items = fetch_linode._fetch_all_pages(None, fetch_linode.LINODE_TYPES_URL)
    assert calls == [1, 2, 3] and len(items) == 3

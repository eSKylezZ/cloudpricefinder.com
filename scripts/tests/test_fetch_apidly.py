"""Tests for fetch_apidly (fixtures trimmed from the public pricing.json feed)."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import fetch_apidly  # noqa: E402
from scripts.fetch_apidly import build_instance  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

TS = "2026-12-26T04:00:00+00:00"

PLAN = {
    "id": "gtx-1080-8gb-1x", "name": "1× GTX 1080 8GB", "gpu_model": "GTX 1080", "gpu_count": 1,
    "vram_gb": 8, "vram_gb_per_gpu": 8, "vcpus": 2, "ram_gb": 4, "disk_gb": 30,
    "price_per_hour_usd": 0.085, "interruptible_price_per_hour_usd": 0.065,
    "available": True, "url": "https://apidly.com/gpu/gtx-1080",
}

MULTI = {
    "id": "h200-141gb-8x", "gpu_model": "H200", "gpu_count": 8, "vram_gb": 1128,
    "vram_gb_per_gpu": 141, "vcpus": 64, "ram_gb": 1536, "disk_gb": 350,
    "price_per_hour_usd": 64.9, "interruptible_price_per_hour_usd": None,
    "available": False,
}


def test_basic_plan_with_interruptible_price():
    inst = build_instance(PLAN, TS)
    assert inst["provider"] == "apidly"
    assert inst["instanceType"] == "gtx-1080-8gb-1x"
    assert inst["family"] == "gtx-1080"
    assert inst["priceUSD_hourly"] == 0.085
    assert inst["priceUSD_monthly"] == round(0.085 * HOURS_PER_MONTH, 4)
    assert inst["spotPriceUSD_hourly"] == 0.065
    assert inst["gpu"] == {"count": 1, "type": "NVIDIA GTX 1080", "memoryGiB": 8}
    assert inst["regions"] == ["global"]


def test_multi_gpu_sold_out_kept_without_spot():
    inst = build_instance(MULTI, TS)
    assert inst["gpu"]["count"] == 8 and inst["gpu"]["memoryGiB"] == 141
    assert "spotPriceUSD_hourly" not in inst
    assert inst["raw"]["available"] is False


@pytest.mark.parametrize("patch_", [{"price_per_hour_usd": 0}, {"gpu_count": 0}, {"vcpus": None}, {"gpu_model": ""}])
def test_unusable_plans_skipped(patch_):
    assert build_instance({**PLAN, **patch_}, TS) is None


def test_interruptible_not_lower_is_ignored():
    inst = build_instance({**PLAN, "interruptible_price_per_hour_usd": 0.5}, TS)
    assert "spotPriceUSD_hourly" not in inst


def _feed(n):
    return {"currency": "USD", "plans": [{**PLAN, "id": f"p{i}"} for i in range(n)]}


def test_fetch_parses_feed():
    with patch.object(fetch_apidly, "get_json", return_value=_feed(60)):
        assert len(fetch_apidly.fetch_apidly_data()) == 60


def test_fetch_raises_on_http_failure():
    with patch.object(fetch_apidly, "get_json", side_effect=requests.ConnectionError("boom")):
        with pytest.raises(RuntimeError):
            fetch_apidly.fetch_apidly_data()


def test_fetch_raises_when_too_few_plans():
    with patch.object(fetch_apidly, "get_json", return_value=_feed(3)):
        with pytest.raises(RuntimeError):
            fetch_apidly.fetch_apidly_data()

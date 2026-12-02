"""Tests for fetch_verda (fixtures trimmed from a real /v1/instance-types response)."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import fetch_verda  # noqa: E402
from scripts.fetch_verda import build_instance, gpu_model_name  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

TS = "2026-12-02T04:00:00+00:00"


def _loc(prices):
    return [{"location_code": c, "price_per_hour": p, "spot_price": "0.1"} for c, p in prices.items()]


L40S = {
    "instance_type": "1L40S.20V", "model": "L40S", "name": "L40S 48GB", "manufacturer": "NVIDIA",
    "cpu": {"description": "20 CPU", "number_of_cores": 20},
    "memory": {"size_in_gigabytes": 60},
    "gpu": {"description": "1x L40S 48GB", "number_of_gpus": 1},
    "gpu_memory": {"size_in_gigabytes": 48},
    "storage": {"description": "dynamic"},
    "price_per_hour": "2.079", "spot_price": "1.040", "currency": "usd",
    "location_prices": _loc({"FIN-01": "2.079", "FIN-02": "2.018", "us-southwest-1": "2.079"}),
}

H100x8 = {
    "instance_type": "8H100.80S.176V", "model": "H100", "name": "H100 SXM5 80GB", "manufacturer": "NVIDIA",
    "cpu": {"description": "176 CPU", "number_of_cores": 176},
    "memory": {"size_in_gigabytes": 1360},
    "gpu": {"description": "8x H100 SXM5 80GB", "number_of_gpus": 8},
    "gpu_memory": {"size_in_gigabytes": 640},
    "storage": {"description": "dynamic"},
    "price_per_hour": "44.06", "currency": "usd",
    "location_prices": _loc({"FIN-01": "44.06", "us-southwest-1": "44.06"}),
}

V100 = {
    "instance_type": "1V100.4V", "model": "Tesla V100", "name": "Tesla V100 16GB", "manufacturer": "NVIDIA",
    "cpu": {"number_of_cores": 4}, "memory": {"size_in_gigabytes": 18},
    "gpu": {"number_of_gpus": 1}, "gpu_memory": {"size_in_gigabytes": 16},
    "storage": {"description": "225GB NVME", "size_in_gigabytes": 225},
    "price_per_hour": "0.2680", "currency": "usd", "location_prices": _loc({"FIN-01": "0.2680"}),
}

GB300 = {
    "instance_type": "1GB300.32V", "model": "GB300", "name": "GB300 SXM6 288GB", "manufacturer": "NVIDIA",
    "cpu": {"description": "32 CPU", "number_of_cores": 32}, "memory": {"size_in_gigabytes": 225},
    "gpu": {"number_of_gpus": 1}, "gpu_memory": {"size_in_gigabytes": 288},
    "storage": {"description": "dynamic"}, "price_per_hour": "15.31", "currency": "usd",
    "location_prices": _loc({"FIN-01": "15.31", "us-southwest-1": "19.54"}),
}

CPU_NODE = {
    "instance_type": "CPU.4V.16G", "model": "CPU Node", "name": "AMD Rome+", "manufacturer": "AMD",
    "cpu": {"description": "", "number_of_cores": 4}, "memory": {"size_in_gigabytes": 16},
    "gpu": {"description": "", "number_of_gpus": 0}, "gpu_memory": {"size_in_gigabytes": 0},
    "storage": {"description": "dynamic"}, "price_per_hour": "0.04800", "currency": "usd",
    "location_prices": _loc({"FIN-01": "0.04800"}),
}


def test_headline_is_cheapest_location_and_region_pricing_kept():
    inst = build_instance(L40S, TS)
    assert inst["priceUSD_hourly"] == 2.018
    assert inst["priceUSD_monthly"] == round(2.018 * HOURS_PER_MONTH, 4)
    assert inst["regionPricing"] == {"FIN-01": 2.079, "FIN-02": 2.018, "us-southwest-1": 2.079}
    assert inst["regions"] == ["FIN-01", "FIN-02", "us-southwest-1"]
    assert inst["locationDetails"][0]["countryCode"] == "FI"
    assert inst["locationDetails"][2]["country"] == "United States"
    assert "spot" not in str(inst).lower()


def test_uniform_prices_omit_region_pricing():
    assert "regionPricing" not in build_instance(H100x8, TS)


def test_gpu_parsing():
    inst = build_instance(H100x8, TS)
    assert inst["gpu"] == {"count": 8, "type": "NVIDIA H100", "memoryGiB": 640.0}
    assert inst["family"] == "h100"
    assert inst["type"] == "cloud-server"
    assert gpu_model_name(V100) == "NVIDIA V100"
    assert build_instance(V100, TS)["diskSizeGB"] == 225


def test_grace_superchip_is_arm():
    assert build_instance(GB300, TS)["architecture"] == "arm64"
    assert build_instance(H100x8, TS)["architecture"] == "x86_64"


def test_cpu_node_has_no_gpu():
    inst = build_instance(CPU_NODE, TS)
    assert "gpu" not in inst
    assert inst["family"] == "cpu-node"
    assert inst["vCPU"] == 4 and inst["memoryGiB"] == 16


def test_non_usd_currency_skipped():
    assert build_instance({**CPU_NODE, "currency": "eur"}, TS) is None


def test_fetch_raises_on_http_failure():
    with patch.object(fetch_verda, "get_json", side_effect=requests.ConnectionError("boom")):
        with pytest.raises(RuntimeError, match="request failed"):
            fetch_verda.fetch_verda_data()


def test_fetch_raises_when_too_few_plans():
    with patch.object(fetch_verda, "get_json", return_value=[L40S, H100x8]):
        with pytest.raises(RuntimeError, match="Too few"):
            fetch_verda.fetch_verda_data()

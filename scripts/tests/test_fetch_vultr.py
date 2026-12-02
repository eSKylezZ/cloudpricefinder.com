"""Tests for fetch_vultr._build_instance."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.fetch_vultr import _build_instance, _plan_vcpu  # noqa: E402

TS = "2026-12-06T04:00:00+00:00"


def test_uses_published_hourly_cost():
    plan = {"id": "vc2-1c-0.5gb-v6", "type": "vc2", "vcpu_count": 1, "ram": 512, "disk": 10,
            "monthly_cost": 2.5, "hourly_cost": 0.003, "locations": ["ewr"]}
    inst = _build_instance(plan, {}, TS)
    assert inst["priceUSD_hourly"] == 0.003
    assert inst["priceUSD_monthly"] == 2.5
    assert "0.5 GiB RAM" in inst["description"]
    assert inst["lastUpdated"] == TS


def test_bare_metal_plan_is_kept_and_classified():
    # plans-metal: no vcpu_count, and "type" is the disk type
    plan = {"id": "vbm-4c-32gb", "type": "SSD", "cpu_count": 4, "cpu_threads": 8, "ram": 32768,
            "disk": 240, "disk_count": 2, "cpu_model": "E3-1270", "monthly_cost": 120,
            "hourly_cost": 0.164, "locations": ["ewr"]}
    assert _plan_vcpu(plan) == 8
    inst = _build_instance(plan, {}, TS)
    assert inst["type"] == "dedicated-server"
    assert inst["family"] == "bare-metal"
    assert inst["vCPU"] == 8


def test_gpu_count_derived_from_total_vram():
    plan = {"id": "vcg-a100-96c-960g-640vram", "type": "vcg", "vcpu_count": 96, "ram": 983040,
            "monthly_cost": 14000, "hourly_cost": 19.178, "locations": ["ewr"]}
    gpu = _build_instance(plan, {}, TS)["gpu"]
    assert gpu == {"count": 8, "type": "NVIDIA A100", "memoryGiB": 640}


def test_gpu_type_underscores_normalised():
    plan = {"id": "vcg-l40s-32c-375g-96vram", "type": "vcg", "vcpu_count": 32, "ram": 384000,
            "monthly_cost": 2440, "hourly_cost": 3.342, "gpu_type": "NVIDIA_L40S", "gpu_vram_gb": 96,
            "locations": ["ewr"]}
    gpu = _build_instance(plan, {}, TS)["gpu"]
    assert gpu["type"] == "NVIDIA L40S" and gpu["count"] == 2

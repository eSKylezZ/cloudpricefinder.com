"""Tests for fetch_ibm (IBM Global Catalog VPC pricing), with trimmed real responses."""

import copy
import json
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import fetch_ibm  # noqa: E402
from scripts.fetch_ibm import (  # noqa: E402
    _base_metric,
    _build_instance,
    _is_profile_plan,
    _parse_profile,
    _region_prices,
    fetch_ibm_data,
    main,
)

FIXTURES = Path(__file__).parent / "fixtures" / "ibm"
TS = "2026-12-02T04:00:00+00:00"


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


PLANS = _load("plans.json")
PRICING = {
    "gx3-16x80x1l4": _load("pricing_gx3-16x80x1l4.json"),
    "nxf-1x1": _load("pricing_nxf-1x1.json"),
}
PLAN_BY_NAME = {p["name"]: p for p in PLANS["resources"]}
EMPTY_PAGE = {"offset": 0, "limit": 50, "count": 0, "resource_count": 0, "resources": []}


def _fake_get_json(calls, fail_pricing=False):
    ids = {p["id"]: p["name"] for p in PLANS["resources"]}

    def fake(session, url, params=None, **kwargs):
        calls.append((url, params))
        if url == fetch_ibm.PLANS_URL:
            return copy.deepcopy(PLANS)
        plan_id = url.split("/api/v1/")[1].split("/pricing")[0]
        if fail_pricing:
            raise requests.ConnectionError(f"boom {url}?key=secret")
        return copy.deepcopy(PRICING.get(ids.get(plan_id), EMPTY_PAGE))

    return fake


# ---------------------------------------------------------------------------
# Price metric selection
# ---------------------------------------------------------------------------

def test_base_metric_ignores_licence_and_dedicated_host_addons():
    dep = PRICING["gx3-16x80x1l4"]["resources"][0]
    metric = _base_metric(dep["metrics"], "gx3-16x80x1l4")
    assert metric["metric_id"] == "part-is.instance-hours-gx3-16x80x1l4"
    assert metric["charge_unit_name"] == "INSTANCE_HOURS_MULTI_TENANT"


def test_base_metric_falls_back_to_charge_unit_name():
    metrics = [
        {"metric_id": "part-is.SW.MSSQL", "charge_unit_name": "MSSQL_CORE_HOURS"},
        {"metric_id": "part-is.instance-hours-x", "charge_unit_name": "INSTANCE_HOURS_MULTI_TENANT"},
    ]
    assert _base_metric(metrics, "bx9-2x8")["metric_id"] == "part-is.instance-hours-x"
    assert _base_metric(metrics[:1], "bx9-2x8") is None


def test_region_prices_use_usd_for_usa_per_region():
    prices = _region_prices("gx3-16x80x1l4", PRICING["gx3-16x80x1l4"]["resources"])
    assert prices == {"au-syd": 1.898, "us-east": 1.56, "us-south": 1.56}


def test_region_prices_normalise_charge_unit_quantity_and_skip_zones():
    def dep(location, region, price, qty=1):
        return {"deployment_location": location, "deployment_region": region, "metrics": [{
            "metric_id": "part-is.instance-hours-bx9-2x8", "charge_unit_name": "INSTANCE_HOURS_MULTI_TENANT",
            "charge_unit_quantity": qty,
            "amounts": [{"country": "EURO", "currency": "EUR", "prices": [{"quantity_tier": 1, "price": 9}]},
                        {"country": "USA", "currency": "USD", "prices": [{"quantity_tier": 1, "price": price}]}],
        }]}
    deps = [dep("us-south-1", "DEFAULT", 5.0), dep("us-south", "us-south", 10.0, qty=100), dep("eu-de-2", "DEFAULT", 0.2)]
    # zone-only eu-de still maps to its region; region-level entry wins for us-south
    assert _region_prices("bx9-2x8", deps) == {"eu-de": 0.2, "us-south": 0.1}


def test_zero_priced_deployments_are_ignored():
    dep = {"deployment_location": "us-south", "deployment_region": "us-south", "metrics": [{
        "metric_id": "part-is.instance-hours-bx9-2x8", "charge_unit_name": "INSTANCE_HOURS_MULTI_TENANT",
        "charge_unit_quantity": 1, "amounts": [{"country": "USA", "currency": "USD",
                                                "prices": [{"quantity_tier": 1, "price": 0}]}]}]}
    assert _region_prices("bx9-2x8", [dep]) == {}


# ---------------------------------------------------------------------------
# Profiles and records
# ---------------------------------------------------------------------------

def test_aggregate_and_custom_plans_are_not_profiles():
    assert _is_profile_plan(PLAN_BY_NAME["gx3-16x80x1l4"])
    assert _is_profile_plan(PLAN_BY_NAME["cx2-2x4-gen3"])
    assert not _is_profile_plan(PLAN_BY_NAME["gen2-instance"])
    assert not _is_profile_plan({"kind": "plan", "name": "research-nlp-a100"})
    assert not _is_profile_plan({"kind": "plan", "name": "mz2-instance-dedicated-host"})


def test_parse_profile_variants():
    assert _parse_profile("bx4d-128x512")["vcpu"] == 128
    spl = _parse_profile("vx3d-22x352-spl")
    assert (spl["vcpu"], spl["memory"], spl["suffix"]) == (22, 352.0, "spl")
    gpu = _parse_profile("gx3d-160x1792x8gaudi3")
    assert (gpu["gpu_count"], gpu["gpu_code"]) == (8, "gaudi3")


def test_gpu_record_built_from_real_pricing():
    prices = _region_prices("gx3-16x80x1l4", PRICING["gx3-16x80x1l4"]["resources"])
    inst = _build_instance(PLAN_BY_NAME["gx3-16x80x1l4"], prices, TS)
    assert inst["provider"] == "ibm" and inst["type"] == "cloud-server"
    assert inst["family"] == "gpu"
    assert (inst["vCPU"], inst["memoryGiB"]) == (16, 80.0)
    assert inst["gpu"] == {"count": 1, "type": "NVIDIA L4", "memoryGiB": 24}
    assert inst["priceUSD_hourly"] == 1.56  # us-south headline, not RHEL AI add-on
    assert inst["priceUSD_monthly"] == round(1.56 * fetch_ibm.HOURS_PER_MONTH, 4)
    assert inst["regions"] == ["au-syd", "us-east", "us-south"]
    assert inst["regionPricing"]["au-syd"] == 1.898
    assert inst["source"] == "ibm_global_catalog"
    assert inst["commitments"] == [] and inst["lastUpdated"] == TS
    assert inst["operatingSystem"] == "Linux" and inst["tenancy"] == "shared"
    assert inst["locationDetails"][0]["city"] == "Sydney"


def test_multi_gpu_memory_and_label():
    plan = {"name": "gx3d-160x1792x8h100", "overview_ui": {"en": {"display_name": "Gen3 GPU gx3d-160x1792x8h100"}}}
    inst = _build_instance(plan, {"us-east": 60.0, "eu-de": 70.0}, TS)
    assert inst["gpu"] == {"count": 8, "type": "NVIDIA H100", "memoryGiB": 640}
    assert inst["priceUSD_hourly"] == 60.0  # us-east when no us-south


def test_uniform_prices_omit_region_pricing_and_parse_disk():
    plan = {"name": "bx4d-2x8", "overview_ui": {"en": {"display_name": "Gen4 Balanced bx4d-2x8, 65GB SSD"}}}
    inst = _build_instance(plan, {"us-south": 0.1, "eu-de": 0.1}, TS)
    assert "regionPricing" not in inst
    assert inst["family"] == "balanced" and inst["diskSizeGB"] == 65
    assert "gpu" not in inst


# ---------------------------------------------------------------------------
# End-to-end with monkeypatched HTTP
# ---------------------------------------------------------------------------

def test_fetch_ibm_data_end_to_end(monkeypatch):
    calls = []
    monkeypatch.setattr(fetch_ibm, "get_json", _fake_get_json(calls))
    monkeypatch.setattr(fetch_ibm, "MIN_PROFILES", 2)
    instances = fetch_ibm_data()
    assert [i["instanceType"] for i in instances] == ["gx3-16x80x1l4", "nxf-1x1"]
    nano = instances[1]
    assert nano["family"] == "nano" and nano["priceUSD_hourly"] == 0.03838
    assert nano["regionPricing"] == {"br-sao": 0.0528, "us-south": 0.03838}
    # 1 plan listing + 4 profile plans' pricing (gen2-instance skipped)
    assert len(calls) == 5
    assert all("gen2" not in url for url, _ in calls)


def test_too_few_profiles_raises(monkeypatch):
    monkeypatch.setattr(fetch_ibm, "get_json", _fake_get_json([]))
    with pytest.raises(RuntimeError, match="only 4 profile plans"):
        fetch_ibm_data()


def test_too_few_priced_profiles_raises(monkeypatch):
    monkeypatch.setattr(fetch_ibm, "get_json", _fake_get_json([]))
    monkeypatch.setattr(fetch_ibm, "MIN_PROFILES", 3)
    with pytest.raises(RuntimeError, match="only 2 priced profiles"):
        fetch_ibm_data()


def test_pricing_failures_raise_without_leaking_secrets(monkeypatch):
    monkeypatch.setattr(fetch_ibm, "get_json", _fake_get_json([], fail_pricing=True))
    monkeypatch.setattr(fetch_ibm, "MIN_PROFILES", 2)
    with pytest.raises(RuntimeError, match="4 pricing failures"):
        fetch_ibm_data()


def test_listing_failure_raises_runtime_error(monkeypatch):
    def boom(*args, **kwargs):
        raise requests.HTTPError("503 for url ...?key=secret")
    monkeypatch.setattr(fetch_ibm, "get_json", boom)
    with pytest.raises(RuntimeError) as exc:
        fetch_ibm_data()
    assert "secret" not in str(exc.value)


def test_request_budget_enforced(monkeypatch):
    monkeypatch.setattr(fetch_ibm, "get_json", _fake_get_json([]))
    monkeypatch.setattr(fetch_ibm, "MIN_PROFILES", 2)
    with pytest.raises(RuntimeError, match="priced profiles"):
        fetch_ibm_data(fetch_ibm._Client(max_requests=2))


def test_main_writes_output(monkeypatch, tmp_path):
    monkeypatch.setattr(fetch_ibm, "get_json", _fake_get_json([]))
    monkeypatch.setattr(fetch_ibm, "MIN_PROFILES", 2)
    out = tmp_path / "ibm.raw.json"
    assert main(["--output", str(out)]) == 0
    assert len(json.loads(out.read_text(encoding="utf-8"))) == 2


def test_main_returns_1_on_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(fetch_ibm, "get_json", _fake_get_json([]))
    out = tmp_path / "ibm.raw.json"
    assert main(["--output", str(out)]) == 1
    assert not out.exists()

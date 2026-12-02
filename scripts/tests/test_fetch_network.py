"""Tests for fetch_network (fixtures trimmed from the real sources; no network)."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import fetch_network as fn  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "network"
FX = fn.Fx(1.10)  # fixed EUR->USD rate so results are deterministic


def load(name):
    p = FIX / name
    if p.suffix == ".json":
        return json.loads(p.read_text(encoding="utf-8"))
    return p.read_text(encoding="utf-8")


def tiers(entry):
    return [(t["fromGB"], t["toGB"], t["pricePerGB"]) for t in entry["egress"]["tiers"]]


# --------------------------------------------------------------------------- helpers

def test_tiers_from_breaks_and_free_shift():
    t = fn.tiers_from_breaks([(10240, 0.085), (0, 0.09), (51200, 0.07)])
    assert [(x["fromGB"], x["toGB"]) for x in t] == [(0, 10240), (10240, 51200), (51200, None)]
    s = fn.shift_with_free(t, 100)
    assert [(x["fromGB"], x["toGB"], x["pricePerGB"]) for x in s] == [
        (0, 100, 0.0), (100, 10340, 0.09), (10340, 51300, 0.085), (51300, None, 0.07)]
    assert fn.free_gb_of(s) == 100


def test_money_uses_published_monthly_when_given():
    assert fn.money(0.1) == {"pricePerHour": 0.1, "priceMonthly": round(0.1 * HOURS_PER_MONTH, 2)}
    assert fn.money(0.015, 10.0)["priceMonthly"] == 10.0


# --------------------------------------------------------------------------- providers

def test_parse_aws():
    e = fn.parse_aws(load("aws_dt.json"), load("aws_eks.json"), load("aws_elb.json"), load("aws_vpc.json"))
    fn.validate_entry("aws", e)
    assert tiers(e)[:2] == [(0, 100, 0.0), (100, 10340, 0.09)]
    assert tiers(e)[-1] == (153700, None, 0.05)
    assert e["egress"]["freeGBPerMonth"] == 100
    k = e["kubernetesControlPlane"]
    assert k["pricePerHour"] == 0.1
    assert [t["pricePerHour"] for t in k["tiers"]] == [0.1, 0.6]
    assert e["loadBalancer"]["pricePerHour"] == 0.0225
    assert e["loadBalancer"]["dataProcessing"]["price"] == 0.008
    assert e["ipv4"]["pricePerHour"] == 0.005 and e["ipv4"]["includedWithServer"] is False
    assert e["staticFacts"][0]["key"] == "aws.egressFreeGB"


def test_parse_azure():
    e = fn.parse_azure(load("azure_bandwidth.json"), load("azure_aks.json"), load("azure_lb.json"),
                       load("azure_vnet.json"))
    fn.validate_entry("azure", e)
    t = tiers(e)
    assert t[0] == (0, 100, 0.0) and t[1][2] == 0.087 and t[-1][1] is None
    # duplicated final break at the same price is merged
    assert len({x[2] for x in t}) == len(t)
    assert e["egress"]["freeGBPerMonth"] == 100
    assert [x["pricePerHour"] for x in e["kubernetesControlPlane"]["tiers"]] == [0.0, 0.1, 0.6]
    assert e["loadBalancer"]["pricePerHour"] == 0.025
    assert e["loadBalancer"]["dataProcessing"]["price"] == 0.005
    assert e["ipv4"]["pricePerHour"] == 0.005


def test_parse_gcp():
    e = fn.parse_gcp(load("gcp_compute.json"), load("gcp_networking.json"), load("gcp_gke.json"))
    fn.validate_entry("gcp", e)
    assert tiers(e) == [(0, 1, 0.0), (1, 1024, 0.12), (1024, 10240, 0.11), (10240, None, 0.08)]
    k = e["kubernetesControlPlane"]
    assert k["pricePerHour"] == 0.1 and k["freeTierCreditMonthly"] == 74.40
    assert k["tiers"][-1]["pricePerHour"] == 0.6
    assert e["loadBalancer"]["pricePerHour"] == 0.025
    assert e["ipv4"]["pricePerHour"] == 0.005
    assert not any("key=" in s for s in e["sources"])


def test_parse_oci():
    e = fn.parse_oci(load("oci_items.json"))
    fn.validate_entry("oci", e)
    assert tiers(e) == [(0, 10240, 0.0), (10240, None, 0.0085)]
    assert e["egress"]["freeGBPerMonth"] == 10240
    assert [t["pricePerHour"] for t in e["kubernetesControlPlane"]["tiers"]] == [0.0, 0.1]
    assert e["loadBalancer"]["pricePerHour"] == 0.0113
    assert e["loadBalancer"]["dataProcessing"]["unit"] == "Mbps-hour"
    assert e["ipv4"]["pricePerHour"] == 0.0


def test_parse_linode():
    e = fn.parse_linode(load("linode_transfer.json"), load("linode_lke.json"), load("linode_nb.json"),
                        load("linode_types.json"))
    fn.validate_entry("linode", e)
    assert tiers(e) == [(0, None, 0.005)]
    ps = e["egress"]["perServer"]
    assert ps["byPlan"] and ps["pooled"] and ps["minTB"] == 1
    k = e["kubernetesControlPlane"]
    assert k["pricePerHour"] == 0.0
    assert [(t["pricePerHour"], t["priceMonthly"]) for t in k["tiers"]][1] == (0.09, 60.0)
    assert e["loadBalancer"]["priceMonthly"] == 10.0
    assert e["ipv4"]["includedWithServer"] is True


def test_parse_ovh():
    e = fn.parse_ovh(load("ovh_catalog.json"), FX)
    fn.validate_entry("ovh", e)
    assert e["egress"]["unmetered"] is True and tiers(e) == [(0, None, 0.0)]
    std = e["kubernetesControlPlane"]["tiers"][1]
    assert std["original"]["pricePerHour"] == 0.09
    assert std["pricePerHour"] == pytest.approx(0.099)
    lb = e["loadBalancer"]
    assert lb["original"] == {"currency": "EUR", "pricePerHour": 0.0083, "priceMonthly": 6.0}
    assert e["ipv4"]["includedWithServer"] is True
    assert e["ipv4"]["additional"]["original"]["pricePerHour"] == 0.0027
    assert e["eurUsdRate"] == 1.1


def test_parse_scaleway():
    e = fn.parse_scaleway(load("scaleway_zone.json"), load("scaleway_k8s.json"), FX)
    fn.validate_entry("scaleway", e)
    assert e["egress"]["unmetered"] is True
    k = e["kubernetesControlPlane"]
    assert k["pricePerHour"] == 0.0
    assert any(t["name"] == "Kapsule Dedicated-4" and t["original"]["pricePerHour"] == 0.11 for t in k["tiers"])
    assert e["loadBalancer"]["name"] == "Load Balancer LB-S"
    assert e["loadBalancer"]["original"]["pricePerHour"] == 0.023
    assert e["ipv4"]["original"]["pricePerHour"] == 0.005


def test_parse_hetzner():
    e = fn.parse_hetzner(load("hetzner_CLOUD_25.json"), load("hetzner_CLOUD_21.json"),
                         load("hetzner_cloud_snippet.html"), FX)
    fn.validate_entry("hetzner", e)
    assert e["kubernetesControlPlane"] is None and "no managed Kubernetes" in e["kubernetesControlPlaneNote"]
    assert e["egress"]["original"] == {"currency": "EUR", "pricePerTB": 1.0}
    assert tiers(e) == [(0, None, pytest.approx(0.0011))]
    assert e["egress"]["perServer"]["includedTB"] == 20
    assert e["loadBalancer"]["original"] == {"currency": "EUR", "pricePerHour": 0.012, "priceMonthly": 7.49}
    assert e["loadBalancer"]["usdListPrice"]["priceMonthly"] == 8.49
    assert e["ipv4"]["original"]["priceMonthly"] == 0.5


def test_hetzner_traffic_requires_eu_terms():
    with pytest.raises(ValueError):
        fn.parse_hetzner_traffic("<p>nothing here</p>")


def test_parse_vultr_with_page_and_fallback():
    page = fn.parse_vultr_pricing_page(load("vultr_pricing_snippet.html"))
    assert page == {"overagePerGB": 0.01, "lbMonthly": 10.0, "lbHourly": 0.015, "vkeHourly": 0.0}
    plans = load("vultr_plans.json")
    e = fn.parse_vultr(plans, page)
    fn.validate_entry("vultr", e)
    assert e["staticFacts"] == []
    assert tiers(e) == [(0, None, 0.01)]
    assert e["egress"]["perServer"]["minTB"] == 0.5
    assert e["loadBalancer"]["priceMonthly"] == 10.0
    assert any("IPv6-only" in n for n in e["ipv4"]["notes"])
    fb = fn.parse_vultr(plans, None)
    assert [f["key"] for f in fb["staticFacts"]] == [
        "vultr.bandwidthOveragePerGB", "vultr.loadBalancer", "vultr.vkeControlPlaneFree"]
    assert fb["loadBalancer"] == e["loadBalancer"]


def test_vultr_page_layout_change_raises():
    with pytest.raises(ValueError):
        fn.parse_vultr_pricing_page("<html>Just a moment...</html>")


# --------------------------------------------------------------------------- orchestration

def _entry():
    return fn.parse_oci(load("oci_items.json"))


def _boom():
    raise RuntimeError("down https://x.example/?key=SECRET123")


def test_build_keeps_previous_on_failure_and_carries_over_skipped():
    prev = {"aws": {"lastUpdated": "2026-11-01T00:00:00+00:00", "region": "us-east-1"},
            "gcp": {"lastUpdated": "2026-10-01T00:00:00+00:00", "region": "us-east1"}}
    doc, ok, failed = fn.build(prev, {"aws": _boom, "gcp": lambda: None, "oci": _entry, "azure": _boom},
                               now="2026-12-02T00:00:00+00:00")
    p = doc["providers"]
    assert ok == ["oci"] and failed == ["aws", "azure"]
    assert p["aws"]["stale"] is True and p["aws"]["lastUpdated"] == "2026-11-01T00:00:00+00:00"
    assert "SECRET123" not in p["aws"]["staleReason"] and "REDACTED" in p["aws"]["staleReason"]
    assert "azure" not in p  # failed with no previous entry
    assert p["gcp"]["carriedOver"] is True and p["gcp"]["lastUpdated"] == "2026-10-01T00:00:00+00:00"
    assert p["oci"]["stale"] is False and p["oci"]["lastUpdated"] == "2026-12-02T00:00:00+00:00"
    assert list(p) == ["aws", "gcp", "oci"]
    assert doc["schemaVersion"] == 1 and doc["currency"] == "USD"


def test_validate_rejects_gaps_and_missing_k8s_note():
    e = _entry()
    e["egress"]["tiers"] = [{"fromGB": 0, "toGB": 10, "pricePerGB": 0.0}, {"fromGB": 20, "toGB": None, "pricePerGB": 0.1}]
    with pytest.raises(ValueError):
        fn.validate_entry("oci", e)
    e = _entry()
    e["kubernetesControlPlane"] = None
    with pytest.raises(ValueError):
        fn.validate_entry("oci", e)


def test_main_exits_nonzero_when_everything_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(fn, "default_fetchers", lambda s, fx: {p: _boom for p in fn.PROVIDER_ORDER})
    out = tmp_path / "network.json"
    assert fn.main(["--output", str(out)]) == 1
    assert not out.exists()


def test_main_writes_partial_results(tmp_path, monkeypatch):
    monkeypatch.setattr(fn, "default_fetchers", lambda s, fx: {"oci": _entry, "aws": _boom})
    out = tmp_path / "network.json"
    assert fn.main(["--output", str(out)]) == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert list(doc["providers"]) == ["oci"]


def test_fixtures_contain_no_credentials():
    for p in FIX.iterdir():
        text = p.read_text(encoding="utf-8")
        assert "AIza" not in text and "key=" not in text, p.name

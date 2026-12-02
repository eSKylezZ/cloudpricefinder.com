"""Tests for scripts/fetch_civo.py (no network).

HTML fixture: trimmed copy of https://www.civo.com/pricing (2026-12-02).
API fixtures follow the documented response examples:
  GET /v2/sizes   https://www.civo.com/api/sizes    (no price fields — prices are not in the API)
  GET /v2/regions https://www.civo.com/api/regions
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import scripts.fetch_civo as civo  # noqa: E402

PAGE = (Path(__file__).parent / "fixtures" / "civo" / "pricing.html").read_text(encoding="utf-8")
TS = "2026-12-02T00:00:00+00:00"

# Documented example + one extra size so a compute row can be matched
SIZES_RESPONSE = [
    {"name": "g3.xsmall", "nice_name": "Extra Small", "cpu_cores": 1, "ram_mb": 1024, "disk_gb": 25,
     "description": "Extra Small", "selectable": True},
    {"name": "g3.small", "nice_name": "Small", "cpu_cores": 1, "ram_mb": 2048, "disk_gb": 25,
     "description": "Small", "selectable": True},
]
REGIONS_RESPONSE = [  # verbatim documented example
    {"code": "LON1", "name": "London 1", "type": "civostack", "default": False, "out_of_capacity": False,
     "country": "uk", "country_name": "United Kingdom", "features": {"iaas": True, "kubernetes": True}},
    {"code": "NYC1", "name": "New York 1", "type": "civostack", "default": True, "out_of_capacity": False,
     "country": "us", "country_name": "United States", "features": {"iaas": True, "kubernetes": True}},
]


class _Resp:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


@pytest.fixture
def fake_http(monkeypatch):
    calls = {"page": 0, "api": []}

    def fake_get(self, url, timeout=None):
        assert url == civo.PRICING_URL
        calls["page"] += 1
        return _Resp(PAGE)

    def fake_get_json(session, url, params=None, **kw):
        calls["api"].append((url, session.headers.get("Authorization")))
        return SIZES_RESPONSE if url.endswith("/sizes") else REGIONS_RESPONSE

    monkeypatch.setattr(civo.requests.Session, "get", fake_get)
    monkeypatch.setattr(civo, "get_json", fake_get_json)
    monkeypatch.setattr(civo, "MIN_PLANS", 1)
    return calls


def test_parse_page_rows():
    rows = {r["instanceType"]: r for r in civo.parse_pricing_page(PAGE)}
    # Kubernetes and object-store tables ignored; B200 row parsed but has no on-demand price
    assert set(rows) == {"standard-xsmall", "standard-small", "cpu-optimized-small", "gpu-l40s-48gb-small",
                         "gpu-l40s-48gb-medium", "gpu-b200-extra-large", "gpu-b300-extra-large"}
    xs = rows["standard-xsmall"]
    assert (xs["vcpu"], xs["memory_gb"], xs["disk_gb"], xs["hourly"], xs["monthly"]) == (1, 1, 25, 0.00744, 5.43)
    assert rows["gpu-b200-extra-large"]["hourly"] is None
    assert rows["gpu-b300-extra-large"]["memory_gb"] == pytest.approx(1.9 * 1024)


def test_no_token_page_only(fake_http, monkeypatch):
    monkeypatch.delenv("CIVO_TOKEN", raising=False)
    recs = {r["instanceType"]: r for r in civo.fetch_civo_data()}
    assert fake_http["page"] == 1 and fake_http["api"] == []
    assert "gpu-b200-extra-large" not in recs  # N/A on-demand -> skipped, not invented
    xs = recs["standard-xsmall"]
    assert xs["priceUSD_hourly"] == 0.00744 and xs["priceUSD_monthly"] == 5.43
    assert xs["regions"] == [] and "regionPricing" not in xs
    assert xs["dataSource"] == "pricing-page" and xs["source"] == civo.PRICING_URL
    assert recs["cpu-optimized-small"]["priceUSD_monthly"] == 128.0  # page's published monthly, not hourly*730


def test_gpu_parsing(fake_http, monkeypatch):
    monkeypatch.delenv("CIVO_TOKEN", raising=False)
    recs = {r["instanceType"]: r for r in civo.fetch_civo_data()}
    assert recs["gpu-l40s-48gb-medium"]["gpu"] == {"count": 2, "type": "NVIDIA L40S", "memoryGiB": 96.0}
    assert recs["gpu-l40s-48gb-medium"]["priceUSD_hourly"] == 2.58
    assert recs["gpu-l40s-48gb-medium"]["priceUSD_monthly"] == 1883.4  # "$1,883.40"
    assert recs["gpu-b300-extra-large"]["gpu"] == {"count": 8, "type": "NVIDIA B300", "memoryGiB": 2304.0}
    assert recs["gpu-l40s-48gb-small"]["tenancy"] == "dedicated"


def test_token_adds_regions_and_slugs(fake_http, monkeypatch):
    monkeypatch.setenv("CIVO_TOKEN", "test-token")
    recs = {r["instanceType"]: r for r in civo.fetch_civo_data()}
    assert all(auth == "bearer test-token" for _, auth in fake_http["api"])
    xs = recs["standard-xsmall"]
    assert xs["sizeSlug"] == "g3.xsmall"
    assert xs["regions"] == ["LON1", "NYC1"]
    assert xs["locationDetails"][0] == {"code": "LON1", "city": "London", "country": "United Kingdom",
                                        "countryCode": "GB", "region": "LON1"}
    assert "sizeSlug" not in recs["cpu-optimized-small"]  # no unique match -> left out
    assert xs["priceUSD_hourly"] == 0.00744  # prices still from the page


def test_token_api_failure_raises(fake_http, monkeypatch):
    import requests

    def boom(*a, **k):
        raise requests.HTTPError("403 Client Error: Forbidden")

    monkeypatch.setattr(civo, "get_json", boom)
    monkeypatch.setenv("CIVO_TOKEN", "secret-value")
    with pytest.raises(RuntimeError, match="Civo API request failed") as ei:
        civo.fetch_civo_data()
    assert "secret-value" not in str(ei.value)


def test_layout_changed_raises():
    with pytest.raises(RuntimeError, match="layout changed"):
        civo.parse_pricing_page("<html><body><div class='pricing-cards'>$5/month</div></body></html>")


def test_below_floor_raises():
    rows = civo.parse_pricing_page(PAGE)
    with pytest.raises(RuntimeError, match="too few"):
        civo.build_records(rows, TS)  # 6 priced fixture rows < MIN_PLANS


def test_implausible_price_raises(monkeypatch):
    monkeypatch.setattr(civo, "MIN_PLANS", 1)
    rows = civo.parse_pricing_page(PAGE)
    rows[0]["monthly"] = rows[0]["hourly"] * 5000
    with pytest.raises(RuntimeError, match="implausible"):
        civo.build_records(rows, TS)

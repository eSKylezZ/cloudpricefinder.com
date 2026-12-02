"""Tests for scripts/fetch_hetzner_cloud.py (no network).

API fixtures follow the response schema examples in the official Hetzner Cloud
OpenAPI spec: https://docs.hetzner.cloud/cloud.spec.json
(GET /server_types and GET /locations, as rendered at https://docs.hetzner.cloud/reference/cloud).
HTML fixtures are trimmed copies of https://www.hetzner.com/cloud/<plan>/ (2026-12-02).
"""

import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import scripts.fetch_hetzner_cloud as hz  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "hetzner"
RATE = 1.10  # fake EUR->USD

# --- API fixtures (shapes from the documented examples) ---------------------

LOCATIONS_RESPONSE = {
    "locations": [
        {"id": 1, "name": "fsn1", "description": "Falkenstein DC Park 1", "country": "DE",
         "city": "Falkenstein", "latitude": 50.47612, "longitude": 12.370071, "network_zone": "eu-central"},
        {"id": 3, "name": "hel1", "description": "Helsinki DC Park 1", "country": "FI",
         "city": "Helsinki", "latitude": 60.169855, "longitude": 24.938379, "network_zone": "eu-central"},
    ],
    "meta": {"pagination": {"page": 1, "per_page": 50, "previous_page": None, "next_page": None,
                            "last_page": 1, "total_entries": 2}},
}


def _server_type(i, name, cores, memory, disk, cpu_type="shared", arch="x86", prices=None, deprecation=None):
    return {
        "id": i, "name": name, "description": name.upper(), "cores": cores, "memory": memory, "disk": disk,
        "prices": prices or [
            {"location": "fsn1", "price_hourly": {"net": "0.0100", "gross": "0.0119"},
             "price_monthly": {"net": "6.4900", "gross": "7.7231"}, "included_traffic": 21990232555520,
             "price_per_tb_traffic": {"net": "1.0000", "gross": "1.1900"}},
            {"location": "hel1", "price_hourly": {"net": "0.0080", "gross": "0.0095"},
             "price_monthly": {"net": "4.9900", "gross": "5.9381"}, "included_traffic": 21990232555520,
             "price_per_tb_traffic": {"net": "1.0000", "gross": "1.1900"}},
        ],
        "storage_type": "local", "cpu_type": cpu_type, "category": "Shared vCPU", "architecture": arch,
        "deprecation": deprecation,
        "locations": [{"id": 1, "name": "fsn1", "deprecation": None, "recommended": True, "available": True},
                      {"id": 3, "name": "hel1", "deprecation": None, "recommended": False, "available": True}],
    }


PAGE1 = {
    "server_types": [
        _server_type(1, "cpx22", 2, 4, 80),
        _server_type(2, "cax11", 2, 4, 40, arch="arm"),
        # Documented deprecation object -> skipped
        _server_type(3, "cx22", 2, 4, 40, deprecation={"unavailable_after": "2023-09-01T00:00:00Z",
                                                        "announced": "2023-06-01T00:00:00Z"}),
    ],
    "meta": {"pagination": {"page": 1, "per_page": 50, "previous_page": None, "next_page": 2,
                            "last_page": 2, "total_entries": 4}},
}
PAGE2 = {
    "server_types": [_server_type(4, "ccx13", 2, 8, 80, cpu_type="dedicated")],
    "meta": {"pagination": {"page": 2, "per_page": 50, "previous_page": 1, "next_page": None,
                            "last_page": 2, "total_entries": 4}},
}


@pytest.fixture(autouse=True)
def fake_rate(monkeypatch):
    monkeypatch.setattr(hz, "convert_currency", lambda amount, cur: amount * RATE)


@pytest.fixture
def fake_api(monkeypatch):
    calls = []

    def fake_get_json(session, url, params=None, **kw):
        calls.append((url, dict(params or {}), session.headers.get("Authorization")))
        if url.endswith("/locations"):
            return LOCATIONS_RESPONSE
        if url.endswith("/server_types"):
            return copy.deepcopy(PAGE1 if params["page"] == 1 else PAGE2)
        raise AssertionError(url)

    monkeypatch.setattr(hz, "get_json", fake_get_json)
    monkeypatch.setattr(hz, "MIN_PLANS_API", 1)
    monkeypatch.setenv("HCLOUD_TOKEN", "test-token")
    return calls


def test_api_path_paginates_and_skips_deprecated(fake_api):
    recs = hz.fetch_hetzner_cloud_data()
    names = sorted(r["instanceType"] for r in recs)
    assert names == ["cax11", "ccx13", "cpx22"]  # cx22 deprecated, ccx13 from page 2
    st_pages = [p["page"] for u, p, _ in fake_api if u.endswith("/server_types")]
    assert st_pages == [1, 2]
    assert all(auth == "Bearer test-token" for _, _, auth in fake_api)
    assert all(p["per_page"] == 50 for _, p, _ in fake_api)


def test_api_net_prices_converted_and_per_location(fake_api):
    recs = {r["instanceType"]: r for r in hz.fetch_hetzner_cloud_data()}
    cpx = recs["cpx22"]
    # Headline = cheapest location (hel1), net EUR converted to USD
    assert cpx["priceUSD_hourly"] == pytest.approx(0.008 * RATE)
    assert cpx["priceUSD_monthly"] == pytest.approx(4.99 * RATE, abs=0.01)
    assert cpx["originalPrice"] == {"hourly": 0.008, "monthly": 4.99, "currency": "EUR"}
    assert cpx["regionPricing"] == {"fsn1": pytest.approx(0.011), "hel1": pytest.approx(0.0088)}
    assert cpx["regions"] == ["fsn1", "hel1"]
    assert cpx["locationDetails"][0] == {"code": "fsn1", "city": "Falkenstein", "country": "Germany",
                                         "countryCode": "DE", "region": "eu-central"}
    assert cpx["dataSource"] == "api" and cpx["family"] == "cpx-shared" and cpx["tenancy"] == "shared"
    assert recs["cax11"]["architecture"] == "arm64"
    assert recs["ccx13"]["family"] == "ccx-dedicated" and recs["ccx13"]["tenancy"] == "dedicated"


def test_api_too_few_plans_raises(fake_api, monkeypatch):
    monkeypatch.setattr(hz, "MIN_PLANS_API", 10)
    with pytest.raises(RuntimeError, match="too few"):
        hz.fetch_hetzner_cloud_data()


def test_api_http_error_raises_without_token(monkeypatch):
    import requests

    def boom(session, url, params=None, **kw):
        raise requests.HTTPError("401 Client Error: Unauthorized for url: " + url)

    monkeypatch.setattr(hz, "get_json", boom)
    monkeypatch.setenv("HCLOUD_TOKEN", "secret-value")
    with pytest.raises(RuntimeError) as ei:
        hz.fetch_hetzner_cloud_data()
    assert "secret-value" not in str(ei.value)


# --- Pricing-page path ------------------------------------------------------

def _page_rows():
    rows = []
    for key in hz.PRICING_PAGES:
        rows.extend(hz.parse_pricing_page((FIXTURES / f"{key}.html").read_text(encoding="utf-8"), key))
    return rows


def test_no_token_uses_pricing_pages(monkeypatch):
    monkeypatch.delenv("HCLOUD_TOKEN", raising=False)
    monkeypatch.setattr(hz, "MIN_PLANS_PAGE", 1)

    class Resp:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    fetched = []

    def fake_get(self, url, timeout=None):
        fetched.append(url)
        key = next(k for k, u in hz.PRICING_PAGES.items() if u == url)
        return Resp((FIXTURES / f"{key}.html").read_text(encoding="utf-8"))

    monkeypatch.setattr(hz.requests.Session, "get", fake_get)
    recs = hz.fetch_hetzner_cloud_data()
    assert fetched == list(hz.PRICING_PAGES.values())
    assert {r["instanceType"] for r in recs} == {"cx23", "cax11", "cpx02", "cpx11", "ccx13"}
    assert all(r["dataSource"] == "pricing-page" for r in recs)


def test_page_parsing_values(monkeypatch):
    monkeypatch.setattr(hz, "MIN_PLANS_PAGE", 1)
    recs = {r["instanceType"]: r for r in hz.build_page_records(_page_rows(), "2026-12-02T00:00:00+00:00")}
    cx = recs["cx23"]
    assert (cx["vCPU"], cx["memoryGiB"], cx["diskSizeGB"]) == (2, 4.0, 40.0)
    assert cx["originalPrice"] == {"hourly": 0.0096, "monthly": 5.99, "currency": "EUR"}
    assert cx["priceUSD_hourly"] == pytest.approx(0.0096 * RATE)
    assert cx["source"] == "https://www.hetzner.com/cloud/cost-optimized/"
    assert recs["cax11"]["architecture"] == "arm64"
    # Per-location: CPX02 is EUR 5.49 in HEL1 (headline) and EUR 6.49 in FSN1/NBG1, 7.99 in SIN
    cpx = recs["cpx02"]
    assert cpx["regions"] == ["fsn1", "hel1", "nbg1", "sin"]
    assert cpx["regionPricing"]["hel1"] == pytest.approx(0.0088 * RATE)
    assert cpx["regionPricing"]["fsn1"] == pytest.approx(round(6.49 * 0.0088 / 5.49, 4) * RATE)
    assert recs["cpx11"]["regions"] == ["ash", "hil"]
    assert recs["ccx13"]["tenancy"] == "dedicated" and recs["ccx13"]["family"] == "ccx-dedicated"
    assert cx["lastUpdated"] == cpx["lastUpdated"] == "2026-12-02T00:00:00+00:00"


def test_page_below_floor_raises():
    with pytest.raises(RuntimeError, match="too few"):
        hz.build_page_records(_page_rows())  # 5 fixture plans < MIN_PLANS_PAGE


def test_page_layout_changed_raises():
    with pytest.raises(RuntimeError, match="layout changed"):
        hz.parse_pricing_page("<html><body><table><tr><td>CX23</td></tr></table></body></html>", "cost-optimized")


def test_page_implausible_price_raises(monkeypatch):
    monkeypatch.setattr(hz, "MIN_PLANS_PAGE", 1)
    rows = _page_rows()
    rows[0]["from_hourly"] = 5.0  # monthly/hourly ratio now absurd
    with pytest.raises(RuntimeError, match="implausible"):
        hz.build_page_records(rows)


"""Tests for scripts/fetch_upcloud.py (no network).

Fixtures are the documented response examples:
  GET /1.3/plan  https://developers.upcloud.com/1.3/7-plans/
  GET /1.3/price https://developers.upcloud.com/1.3/4-pricing/  (trimmed to server_plan_* entries; a
                 second zone added to exercise per-zone pricing)
  GET /1.3/zone  https://developers.upcloud.com/1.3/5-zones/    (subset)
  GET /1.3/account/details/{username} https://developers.upcloud.com/1.3/3-accounts/ ("currency": "EUR")
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import scripts.fetch_upcloud as uc  # noqa: E402

RATE = 1.10
TS = "2026-12-02T00:00:00+00:00"

PLAN_RESPONSE = {"plans": {"plan": [
    {"core_number": 1, "memory_amount": 2048, "name": "1xCPU-2GB", "public_traffic_out": 2048,
     "storage_size": 50, "storage_tier": "maxiops"},
    {"core_number": 2, "memory_amount": 4096, "name": "2xCPU-4GB", "public_traffic_out": 4096,
     "storage_size": 80, "storage_tier": "maxiops"},
    {"core_number": 32, "memory_amount": 393216, "name": "GPU-32xCPU-384GB-2xL40S", "public_traffic_out": 44,
     "gpu_amount": 2, "storage_size": 0, "storage_tier": None, "gpu_model": "NVIDIA L40S"},
]}}

PRICE_RESPONSE = {"prices": {"zone": [
    {"name": "fi-hel1",
     "server_core": {"amount": 1, "price": 1.3}, "server_memory": {"amount": 256, "price": 0.45},
     "server_plan_1xCPU-2GB": {"amount": 1, "price": 2.2321},
     "server_plan_2xCPU-4GB": {"amount": 1, "price": 4.4642}},
    {"name": "de-fra1",
     "server_plan_1xCPU-2GB": {"amount": 1, "price": 2.0},
     "server_plan_2xCPU-4GB": {"amount": 1, "price": 4.0},
     "server_plan_GPU-32xCPU-384GB-2xL40S": {"amount": 1, "price": 350.0}},
    {"name": "fi-fake-priv-cloud", "server_plan_1xCPU-2GB": {"amount": 1, "price": 0.5}},
]}}

ZONE_RESPONSE = {"zones": {"zone": [
    {"description": "Frankfurt #1", "id": "de-fra1", "public": "yes"},
    {"description": "Helsinki #1", "id": "fi-hel1", "public": "yes"},
    {"description": "Fake private cloud", "id": "fi-fake-priv-cloud", "public": "no", "parent_zone": "fi-hel1"},
]}}

ACCOUNT_DETAILS = {"account": {"username": "my_api_user", "currency": "EUR", "country": "FIN"}}


@pytest.fixture
def fake_api(monkeypatch):
    calls = []

    def fake_get_json(session, url, params=None, **kw):
        calls.append((url, session.auth))
        if url.endswith("/plan"):
            return PLAN_RESPONSE
        if url.endswith("/price"):
            return PRICE_RESPONSE
        if url.endswith("/zone"):
            return ZONE_RESPONSE
        if "/account/details/" in url:
            return ACCOUNT_DETAILS
        raise AssertionError(url)

    monkeypatch.setattr(uc, "get_json", fake_get_json)
    monkeypatch.setattr(uc, "convert_currency", lambda amount, cur: amount * RATE)
    monkeypatch.setattr(uc, "MIN_PLANS", 1)
    monkeypatch.setenv("UPCLOUD_USERNAME", "my_api_user")
    monkeypatch.setenv("UPCLOUD_PASSWORD", "pw")
    monkeypatch.delenv("UPCLOUD_CURRENCY", raising=False)
    return calls


@pytest.mark.parametrize("missing", ["UPCLOUD_USERNAME", "UPCLOUD_PASSWORD"])
def test_missing_credentials_raise(monkeypatch, missing):
    monkeypatch.setenv("UPCLOUD_USERNAME", "u")
    monkeypatch.setenv("UPCLOUD_PASSWORD", "p")
    monkeypatch.delenv(missing)
    with pytest.raises(RuntimeError, match=r"UpCloud token not set \(UPCLOUD_USERNAME / UPCLOUD_PASSWORD\)"):
        uc.fetch_upcloud_data()


def test_basic_auth_and_records(fake_api):
    recs = {r["instanceType"]: r for r in uc.fetch_upcloud_data()}
    assert all(auth == ("my_api_user", "pw") for _, auth in fake_api)
    assert set(recs) == {"1xCPU-2GB", "2xCPU-4GB", "GPU-32xCPU-384GB-2xL40S"}


def test_cents_per_hour_converted_and_per_zone(fake_api):
    r = {x["instanceType"]: x for x in uc.fetch_upcloud_data()}["1xCPU-2GB"]
    # private zone (0.5 c) ignored; cheapest public zone de-fra1 = 2.0 c/h = EUR 0.02/h
    assert r["originalPrice"] == {"hourly": 0.02, "monthly": 13.44, "currency": "EUR"}
    assert r["priceUSD_hourly"] == pytest.approx(0.02 * RATE)
    assert r["priceUSD_monthly"] == pytest.approx(0.02 * 672 * RATE, abs=0.01)
    assert r["regionPricing"] == {"de-fra1": pytest.approx(0.022), "fi-hel1": pytest.approx(0.022321 * RATE, abs=1e-6)}
    assert r["regions"] == ["de-fra1", "fi-hel1"]
    assert r["locationDetails"][0] == {"code": "de-fra1", "city": "Frankfurt", "country": "Germany",
                                       "countryCode": "DE", "region": "de-fra1"}
    assert r["memoryGiB"] == 2.0 and r["family"] == "general-purpose"


def test_doc_example_price_matches_eur15_month():
    recs = uc.build_records(PLAN_RESPONSE["plans"]["plan"][:1], PRICE_RESPONSE["prices"]["zone"][:1],
                            {"fi-hel1": {"id": "fi-hel1", "public": "yes"}}, 1.0, "EUR", TS)
    assert recs[0]["originalPrice"]["monthly"] == pytest.approx(15.0, abs=0.01)


def test_gpu_plan(fake_api):
    g = {x["instanceType"]: x for x in uc.fetch_upcloud_data()}["GPU-32xCPU-384GB-2xL40S"]
    assert g["gpu"] == {"count": 2, "type": "NVIDIA L40S", "memoryGiB": 96}
    assert g["family"] == "gpu" and g["memoryGiB"] == 384.0 and g["regions"] == ["de-fra1"]


def test_usd_account_not_converted(fake_api, monkeypatch):
    monkeypatch.setenv("UPCLOUD_CURRENCY", "USD")
    r = {x["instanceType"]: x for x in uc.fetch_upcloud_data()}["1xCPU-2GB"]
    assert r["priceUSD_hourly"] == pytest.approx(0.02)
    assert r["originalPrice"]["currency"] == "USD"


def test_too_few_plans(fake_api, monkeypatch):
    monkeypatch.setattr(uc, "MIN_PLANS", 20)
    with pytest.raises(RuntimeError, match="too few"):
        uc.fetch_upcloud_data()

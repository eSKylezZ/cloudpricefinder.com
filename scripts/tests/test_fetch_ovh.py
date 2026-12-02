"""Tests for fetch_ovh (fixtures trimmed from real EU (IE) and US catalog responses)."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import fetch_ovh  # noqa: E402
from scripts.aggregate import _normalize_region_pricing, merge_instances  # noqa: E402
from scripts.fetch_ovh import (  # noqa: E402
    EU_SOURCE,
    US_SOURCE,
    OVHFetcher,
    _catalog_currency,
    _is_hourly_pricing,
    parse_cloud_catalog,
    parse_eco_catalog,
)

FIXTURES = Path(__file__).parent / "fixtures" / "ovh"
EUR_USD = 1.1


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _fake_convert(amount, from_currency, to_currency="USD"):
    assert from_currency == "EUR", f"unexpected conversion from {from_currency}"
    return amount * EUR_USD


@pytest.fixture(autouse=True)
def fixed_rates():
    with patch.object(fetch_ovh, "convert_currency", side_effect=_fake_convert) as conv:
        yield conv


def _by_type(records):
    return {(r["instanceType"], r.get("operatingSystem")): r for r in records}


# ---------------------------------------------------------------------------
# Currency detection
# ---------------------------------------------------------------------------

def test_currency_read_from_catalog_locale():
    assert _catalog_currency(_load("eu_cloud.json"), "XXX") == "EUR"
    assert _catalog_currency(_load("us_cloud.json"), "XXX") == "USD"
    assert _catalog_currency({}, "EUR") == "EUR"


def test_us_hourly_prices_use_interval_unit_none():
    hourly = {"intervalUnit": "none", "capacities": ["consumption"],
              "description": "hourly prices", "price": 8790000}
    monthly = {"intervalUnit": "none", "capacities": ["consumption"],
               "description": "monthly prices", "price": 138700000000}
    install = {"intervalUnit": "none", "capacities": ["installation"],
               "description": "installation", "price": 0}
    assert _is_hourly_pricing(hourly)
    assert not _is_hourly_pricing(monthly)
    assert not _is_hourly_pricing(install)
    assert _is_hourly_pricing({"intervalUnit": "hour", "price": 1})


def test_us_cloud_prices_are_usd_and_not_converted(fixed_rates):
    recs = _by_type(parse_cloud_catalog(_load("us_cloud.json"), US_SOURCE))
    fixed_rates.assert_not_called()

    b27 = recs[("b2-7", "Linux")]
    assert b27["priceUSD_hourly"] == pytest.approx(0.0879)
    assert b27["priceUSD_monthly"] == pytest.approx(31.19)
    assert b27["originalPrice"]["currency"] == "USD"
    assert b27["regions"] == ["US-EAST-VA", "US-WEST-OR"]
    assert b27["regionPricing"] == {"US-EAST-VA": 0.0879, "US-WEST-OR": 0.0879}
    assert b27["raw"]["ovhSubsidiary"] == "US"
    assert {d["countryCode"] for d in b27["locationDetails"]} == {"US"}


def test_us_cloud_regions_from_addon_config_or_catalog():
    recs = _by_type(parse_cloud_catalog(_load("us_cloud.json"), US_SOURCE))
    # b3-8.consumption lists only US-EAST-VA-1; the Dallas local-zone variant is ignored
    b38 = recs[("b3-8", "Linux")]
    assert b38["regions"] == ["US-EAST-VA"]
    assert b38["raw"]["planCode"] == "b3-8.consumption"
    # d2-2 has no region config -> every region the catalog lists
    assert recs[("d2-2", "Linux")]["regions"] == ["US-EAST-VA", "US-WEST-OR"]


def test_eu_cloud_record_shape_unchanged_plus_region_pricing():
    recs = _by_type(parse_cloud_catalog(_load("eu_cloud.json"), EU_SOURCE))
    b27 = recs[("b2-7", "Linux")]
    assert b27["priceUSD_hourly"] == pytest.approx(round(0.0709 * EUR_USD, 6))
    assert b27["priceUSD_monthly"] == pytest.approx(round(25.17 * EUR_USD, 4))
    assert b27["originalPrice"] == {"hourly": 0.0709, "monthly": 25.17, "currency": "EUR"}
    assert "BHS" in b27["regions"] and "GRA" in b27["regions"]
    assert not set(b27["regions"]) & fetch_ovh.US_REGION_CODES
    assert set(b27["regionPricing"]) == set(b27["regions"])
    assert set(b27["regionPricing"].values()) == {b27["priceUSD_hourly"]}
    assert "ovhSubsidiary" not in b27["raw"]
    # canonical planCode wins over the pricier LZ.AF local-zone variant
    assert recs[("b3-8", "Linux")]["originalPrice"]["hourly"] == pytest.approx(0.0512)


# ---------------------------------------------------------------------------
# Region pricing survives aggregate's merge
# ---------------------------------------------------------------------------

def test_merge_keeps_each_regions_own_price():
    eu = parse_cloud_catalog(_load("eu_cloud.json"), EU_SOURCE)
    us = parse_cloud_catalog(_load("us_cloud.json"), US_SOURCE)
    merged = _by_type(merge_instances(eu + us))

    b27 = merged[("b2-7", "Linux")]
    eu_price = round(0.0709 * EUR_USD, 6)
    assert b27["priceUSD_hourly"] == pytest.approx(eu_price)      # headline stays EU
    assert b27["regionPricing"]["BHS"] == pytest.approx(eu_price)  # aggregate PRIMARY_REGION
    assert b27["regionPricing"]["US-EAST-VA"] == pytest.approx(0.0879)
    assert b27["regionPricing"]["US-WEST-OR"] == pytest.approx(0.0879)
    assert {"BHS", "US-EAST-VA", "US-WEST-OR"} <= set(b27["regions"])

    norm = _normalize_region_pricing(b27["regionPricing"])
    assert norm["US-WEST-OR"]["priceUSD_hourly"] == pytest.approx(0.0879)
    assert norm["GRA"]["priceUSD_hourly"] == pytest.approx(eu_price)

    # US-only types stay as their own record with the US price
    assert merged[("d2-2", "Linux")]["priceUSD_hourly"] == pytest.approx(0.0129)


# ---------------------------------------------------------------------------
# US dedicated servers: only offers located in US datacenters
# ---------------------------------------------------------------------------

def test_us_eco_keeps_only_us_datacenters():
    recs = parse_eco_catalog(_load("us_eco.json"), US_SOURCE)
    assert [r["instanceType"] for r in recs] == ["24rise082-us"]
    r = recs[0]
    assert r["regions"] == ["US-EAST-VA", "US-WEST-OR"]  # vin / hil
    assert r["priceUSD_monthly"] == pytest.approx(220.0)
    assert r["originalPrice"]["currency"] == "USD"
    assert set(r["regionPricing"]) == {"US-EAST-VA", "US-WEST-OR"}
    assert {c["term"] for c in r["commitments"]} >= {"1yr"}


# ---------------------------------------------------------------------------
# Failure handling
# ---------------------------------------------------------------------------

def _empty(locale_currency, subsidiary):
    return {"locale": {"currencyCode": locale_currency, "subsidiary": subsidiary},
            "plans": [], "products": [], "addons": []}


def test_us_failure_does_not_block_eu():
    def fake_get(self, source, catalog):
        if source is US_SOURCE:
            raise ConnectionError("US host down")
        return _load("eu_cloud.json") if catalog == "cloud" else _empty("EUR", "IE")

    with patch.object(fetch_ovh, "make_session"), \
            patch.object(OVHFetcher, "_get_catalog", fake_get):
        recs = OVHFetcher().fetch_all()
    assert recs and all("ovhSubsidiary" not in r["raw"] for r in recs)


def test_eu_failure_still_raises():
    calls = []

    def fake_get(self, source, catalog):
        calls.append((source.key, catalog))
        if source is EU_SOURCE and catalog == "eco":
            raise ConnectionError("EU eco down")
        return _empty("EUR", "IE") if source is EU_SOURCE else _empty("USD", "US")

    with patch.object(fetch_ovh, "make_session"), \
            patch.object(OVHFetcher, "_get_catalog", fake_get):
        with pytest.raises(RuntimeError, match="eco"):
            OVHFetcher().fetch_all()
    assert not any(k == "us" for k, _ in calls)  # US skipped once EU failed


def test_us_and_eu_records_in_one_run_share_timestamp():
    def fake_get(self, source, catalog):
        if catalog == "cloud":
            return _load("eu_cloud.json" if source is EU_SOURCE else "us_cloud.json")
        return _empty("EUR", "IE") if source is EU_SOURCE else _empty("USD", "US")

    with patch.object(fetch_ovh, "make_session"), \
            patch.object(OVHFetcher, "_get_catalog", fake_get):
        recs = OVHFetcher().fetch_all()
    assert {r["lastUpdated"] for r in recs} == {fetch_ovh._RUN_TIMESTAMP}
    # EU records come first so their headline wins on merge
    subs = [r["raw"].get("ovhSubsidiary", "IE") for r in recs]
    assert subs == sorted(subs, key=lambda s: s != "IE")

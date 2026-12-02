"""Tests for fetch_noderings.parse_noderings against a trimmed copy of the real VPS price index CSV."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.fetch_noderings import parse_noderings  # noqa: E402
from scripts.utils.data_validator import validate_instance_data  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "noderings" / "vps-price-index.csv"
TS = "2026-12-02T18:00:00+00:00"


def _csv():
    return FIXTURE.read_text(encoding="utf-8")


def _header():
    return _csv().splitlines()[0]


def _parse(text=None):
    return parse_noderings(_csv() if text is None else text, TS)


def _by_type(records):
    return {r["instanceType"]: r for r in records}


def test_counts_and_marketplace_filter():
    records, stats = _parse()
    # Fixture: 5 budget/hyperscaler rows + 17 marketplace rows (Enzonix 11, Virtualized 6).
    assert stats["rows"] == 22
    assert stats["marketplace_rows"] == 17
    assert stats.get("skipped", 0) == 0 and stats.get("duplicates", 0) == 0
    assert stats["records"] == len(records) == 11
    assert stats["sellers"] == 2 and stats["locations"] == 3
    assert {r["family"] for r in records} == {"enzonix", "virtualized"}
    assert all(r["provider"] == "noderings" and r["type"] == "cloud-server" for r in records)
    assert not any("upcloud" in r["instanceType"] or "lightsail" in r["instanceType"] for r in records)
    assert all(r["source"] == "noderings_vps_price_index" and r["lastUpdated"] == TS for r in records)
    assert all(validate_instance_data(r) for r in records)


def test_monthly_plan_collapses_cities_into_one_record():
    # Enzonix SC-GC-4C-8G-160: $16/mo monthly billing in Ashburn and Amsterdam.
    rec = _by_type(_parse()[0])["enzonix-sc-gc-4c-8g-160"]
    assert (rec["vCPU"], rec["memoryGiB"], rec["diskSizeGB"], rec["architecture"]) == (4, 8.0, 160, "x86_64")
    assert rec["priceUSD_monthly"] == 16.0
    assert rec["priceUSD_hourly"] == round(16 / HOURS_PER_MONTH, 6)
    assert rec["regions"] == ["amsterdam", "ashburn"]
    assert "regionPricing" not in rec  # same price in both cities
    assert {d["code"]: (d["city"], d["countryCode"]) for d in rec["locationDetails"]} == {
        "amsterdam": ("Amsterdam", "NL"),
        "ashburn": ("Ashburn", "US"),
    }
    raw = rec["raw"]
    assert raw["seller"] == "Enzonix" and raw["plan"] == "SC-GC-4C-8G-160"
    assert raw["sourceUrl"] == "https://noderings.com/providers/enzonix"
    assert raw["checkDate"] == "2026-12-02"
    assert (raw["vcpu_type"], raw["currency"], raw["listedPrice"], raw["includedTrafficTB"]) == ("shared", "USD", 16.0, 5.0)
    assert len(raw["offers"]) == 2


def test_listed_hourly_price_is_used_when_plan_bills_hourly():
    recs = _by_type(_parse()[0])
    # SC-GC-1C-1G-20: $5/mo (Amsterdam, Ashburn) and $0.007/hr in Ashburn.
    one = recs["enzonix-sc-gc-1c-1g-20"]
    assert one["priceUSD_hourly"] == 0.007 and one["priceUSD_monthly"] == 5.0
    assert one["raw"]["billing"] == "monthly"
    assert len(one["raw"]["offers"]) == 3
    # SC-GC-1C-2G-40 is hourly-only ($0.01/hr = $7.30/mo with IPv4).
    hourly_only = recs["enzonix-sc-gc-1c-2g-40"]
    assert hourly_only["priceUSD_hourly"] == 0.01 and hourly_only["priceUSD_monthly"] == 7.3
    assert hourly_only["regions"] == ["ashburn"]
    assert (hourly_only["raw"]["billing"], hourly_only["raw"]["listedPeriod"]) == ("hourly", "hour")


def test_single_location_seller():
    rec = _by_type(_parse()[0])["virtualized-sc-gc-32c-64g-640"]
    assert (rec["vCPU"], rec["memoryGiB"], rec["diskSizeGB"]) == (32, 64.0, 640)
    assert rec["priceUSD_monthly"] == 139.99
    assert rec["regions"] == ["phoenix"]
    assert rec["raw"]["includedTrafficTB"] == "unmetered"


def test_region_pricing_added_when_cities_differ():
    row = "Enzonix,noderings,SC-GC-4C-8G-160,4,shared,8,160,false,Amsterdam,Netherlands,monthly,18,USD,month,18,5,3,true,https://noderings.com/providers/enzonix,2026-12-02"
    text = _csv().replace(
        "Enzonix,noderings,SC-GC-4C-8G-160,4,shared,8,160,false,Amsterdam,Netherlands,monthly,16,USD,month,16,5,3,true,https://noderings.com/providers/enzonix,2026-12-02",
        row,
    )
    rec = _by_type(_parse(text)[0])["enzonix-sc-gc-4c-8g-160"]
    assert rec["priceUSD_monthly"] == 16.0  # cheapest location
    assert rec["regionPricing"] == {
        "amsterdam": round(18 / HOURS_PER_MONTH, 6),
        "ashburn": round(16 / HOURS_PER_MONTH, 6),
    }


def test_skips_bad_rows_and_drops_exact_duplicates():
    lines = _csv().splitlines()
    dup = next(line for line in lines if ",noderings,SC-GC-3C-6G-60," in line)
    bad = [
        "Enzonix,noderings,ZERO-PRICE,1,shared,1,20,false,Ashburn,United States,monthly,0,USD,month,0,1,3,true,x,2026-12-02",
        "Enzonix,noderings,NO-CPU,,shared,1,20,false,Ashburn,United States,monthly,5,USD,month,5,1,3,true,x,2026-12-02",
        "Enzonix,noderings,NO-RAM,1,shared,0,20,false,Ashburn,United States,monthly,5,USD,month,5,1,3,true,x,2026-12-02",
    ]
    records, stats = _parse("\n".join(lines + [dup] + bad) + "\n")
    assert stats["marketplace_rows"] == 21
    assert stats["duplicates"] == 1 and stats["skipped"] == 3
    assert len(records) == 11
    assert len(_by_type(records)["virtualized-sc-gc-3c-6g-60"]["raw"]["offers"]) == 1


def test_seller_prefix_keeps_colliding_plan_names_apart():
    extra = "Otherhost,noderings,SC-GC-2C-4G-40,2,shared,4,40,false,London,United Kingdom,monthly,10,USD,month,10,2,1,true,https://noderings.com/providers/otherhost,2026-12-02"
    records = _by_type(_parse(_csv() + extra + "\n")[0])
    assert records["virtualized-sc-gc-2c-4g-40"]["priceUSD_monthly"] == 12.49
    other = records["otherhost-sc-gc-2c-4g-40"]
    assert (other["family"], other["regions"], other["locationDetails"][0]["countryCode"]) == ("otherhost", ["london"], "GB")


def test_arm_and_dedicated_detection():
    extra = (
        "Armhost,noderings,ARM Ampere 4C,4,dedicated,8,80,false,Frankfurt,Germany,monthly,10,USD,month,10,2,1,true,u,2026-12-02\n"
        "Metal,noderings,Bare Metal E-2236,6,dedicated,32,512,false,Frankfurt,Germany,monthly,60,USD,month,60,10,1,true,u,2026-12-02\n"
    )
    records = _by_type(_parse(_csv() + extra)[0])
    assert records["armhost-arm-ampere-4c"]["architecture"] == "arm64"
    assert records["armhost-arm-ampere-4c"]["type"] == "cloud-server"
    assert records["metal-bare-metal-e-2236"]["type"] == "dedicated-server"


def test_raises_without_marketplace_rows():
    text = "\n".join(line for line in _csv().splitlines() if ",noderings," not in line) + "\n"
    with pytest.raises(RuntimeError, match="no marketplace rows"):
        _parse(text)


def test_raises_when_all_marketplace_rows_unusable():
    text = _header() + "\nEnzonix,noderings,X,0,shared,0,0,false,Ashburn,United States,monthly,0,USD,month,0,1,3,true,x,2026-12-02\n"
    with pytest.raises(RuntimeError, match="unusable"):
        _parse(text)


def test_raises_on_missing_columns():
    text = _csv().replace("monthly_usd_with_ipv4", "monthly_usd", 1)
    with pytest.raises(RuntimeError, match="columns missing"):
        _parse(text)


def test_mapping_covers_fixture_regions():
    import json

    mapping = json.loads((Path(__file__).resolve().parents[1] / "data" / "region_locations.json").read_text(encoding="utf-8"))
    regions = {r for rec in _parse()[0] for r in rec["regions"]}
    assert regions <= set(mapping["regions"]["noderings"])

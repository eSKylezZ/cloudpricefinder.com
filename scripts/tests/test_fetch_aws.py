"""Tests for fetch_aws._merge_regions."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fetch_aws import _merge_regions  # noqa: E402


def _inst(price, commit_price):
    return {
        "instanceType": "m5.large",
        "operatingSystem": "Linux",
        "tenancy": "shared",
        "priceUSD_hourly": price,
        "priceUSD_monthly": price * 730,
        "commitments": [
            {
                "term": "1yr",
                "payment": "no-upfront",
                "product": "reserved-standard",
                "effectiveHourlyUSD": commit_price,
                "savingsVsOnDemandPct": round((1 - commit_price / price) * 100, 2),
            }
        ],
    }


def test_commitments_come_from_the_same_region_as_on_demand():
    # af-south-1 sorts before us-east-1, so it is processed first.
    per_region = {
        "af-south-1": [_inst(0.127, 0.080)],
        "us-east-1": [_inst(0.096, 0.060)],
    }
    [record] = _merge_regions(per_region)

    assert record["priceUSD_hourly"] == 0.096
    assert len(record["commitments"]) == 1
    assert record["commitments"][0]["effectiveHourlyUSD"] == 0.060
    assert set(record["regions"]) == {"af-south-1", "us-east-1"}
    assert "_regionCommitments" not in record


def test_falls_back_to_first_region_when_no_primary_region():
    per_region = {
        "af-south-1": [_inst(0.127, 0.080)],
        "ap-east-1": [_inst(0.130, 0.085)],
    }
    [record] = _merge_regions(per_region)

    assert record["priceUSD_hourly"] == 0.127
    assert record["commitments"][0]["effectiveHourlyUSD"] == 0.080

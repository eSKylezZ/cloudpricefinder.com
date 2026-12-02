"""Spot prices: AWS spot feed parser, aggregate merge, Azure attach."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aggregate  # noqa: E402
import fetch_aws_spot  # noqa: E402
from fetch_azure import attach_spot  # noqa: E402

FEED = {
    "vers": 0.01,
    "config": {
        "rate": "perhr",
        "valueColumns": ["linux", "mswin"],
        "regions": [
            {
                "region": "us-east-1",
                "instanceTypes": [
                    {"type": "generalCurrentGen", "sizes": [
                        {"size": "m5.large", "valueColumns": [
                            {"name": "linux", "prices": {"USD": "0.0434"}},
                            {"name": "mswin", "prices": {"USD": "0.1311"}},
                        ]},
                        {"size": "c7g.xlarge", "valueColumns": [
                            {"name": "linux", "prices": {"USD": "0.0682"}},
                            {"name": "mswin", "prices": {"USD": "N/A*"}},
                        ]},
                    ]},
                ],
            },
            {"region": "eu-ireland", "instanceTypes": [{"type": "x", "sizes": [
                {"size": "m5.large", "valueColumns": [{"name": "linux", "prices": {"USD": "0.05"}}]},
            ]}]},
            {"region": "ap-empty-1", "instanceTypes": [{"type": "x", "sizes": []}]},
        ],
    },
}


def test_parse_jsonp_and_feed():
    text = "callback(" + json.dumps(FEED) + ");"
    regions = fetch_aws_spot.parse_spot_feed(fetch_aws_spot.parse_jsonp(text))
    assert regions == {
        "us-east-1": {"m5.large|Linux": 0.0434, "m5.large|Windows": 0.1311, "c7g.xlarge|Linux": 0.0682},
        "eu-west-1": {"m5.large|Linux": 0.05},  # legacy name mapped; N/A and empty regions dropped
    }


def test_parse_jsonp_rejects_plain_text():
    with pytest.raises(ValueError):
        fetch_aws_spot.parse_jsonp("<html>error</html>")


def test_validate_rejects_truncated_feed():
    with pytest.raises(RuntimeError):
        fetch_aws_spot.validate({"us-east-1": {"m5.large|Linux": 0.04}})


def _aws(**over):
    rec = {
        "provider": "aws", "instanceType": "m5.large", "operatingSystem": "Linux", "tenancy": "shared",
        "priceUSD_hourly": 0.096, "regions": ["eu-west-1", "us-east-1"],
        "regionPricing": {"eu-west-1": 0.107, "us-east-1": 0.096},
    }
    rec.update(over)
    return rec


SPOT = {"us-east-1": {"m5.large|Linux": 0.0434, "m5.large|Windows": 0.1311}, "eu-west-1": {"m5.large|Linux": 0.05}}


def test_apply_aws_spot_headline_and_regions():
    recs = [
        _aws(),
        _aws(operatingSystem="Windows", priceUSD_hourly=0.188, regionPricing={"us-east-1": 0.188}),
        _aws(tenancy="dedicated"),                       # dedicated: never spot
        _aws(operatingSystem="RHEL"),                    # not in the feed
        _aws(spotPriceUSD_hourly=9.9, spotRegionPricing={"x": 1}, instanceType="zz.large"),  # stale fields cleared
    ]
    assert aggregate.apply_aws_spot(recs, SPOT) == 2
    assert recs[0]["spotPriceUSD_hourly"] == 0.0434
    assert recs[0]["spotRegionPricing"] == {"eu-west-1": 0.05, "us-east-1": 0.0434}
    assert recs[1]["spotPriceUSD_hourly"] == 0.1311
    assert recs[1]["spotRegionPricing"] == {"us-east-1": 0.1311}  # eu-west-1 has no Windows spot
    for r in recs[2:]:
        assert "spotPriceUSD_hourly" not in r and "spotRegionPricing" not in r


def test_apply_aws_spot_needs_headline_region():
    # Headline is us-east-1 but only eu-west-1 sells spot: per-region kept, no headline.
    rec = _aws()
    assert aggregate.apply_aws_spot([rec], {"eu-west-1": {"m5.large|Linux": 0.05}}) == 0
    assert "spotPriceUSD_hourly" not in rec
    assert rec["spotRegionPricing"] == {"eu-west-1": 0.05}


def test_write_spot_region_files_and_reload(tmp_path, monkeypatch):
    monkeypatch.setattr(aggregate, "SPOT_PRICES_DIR", tmp_path / "regions-spot")
    monkeypatch.setattr(aggregate, "DATA_DIR", tmp_path)
    recs = [_aws(), _aws(operatingSystem="Windows")]
    aggregate.apply_aws_spot(recs, SPOT)
    written = aggregate.write_region_prices({"aws": recs, "oci": [{"instanceType": "x"}]},
                                            "spotRegionPricing", aggregate.SPOT_PRICES_DIR)
    assert written == {"aws": ["eu-west-1", "us-east-1"]}
    us = json.loads((tmp_path / "regions-spot" / "aws" / "us-east-1.json").read_text())
    assert us == {"m5.large|Linux|shared": 0.0434, "m5.large|Windows|shared": 0.1311}
    (tmp_path / "index.json").write_text(json.dumps({"providers": [{"id": "aws", "spotAsOf": "2026-12-01T00:00:00Z"}]}))
    snap = aggregate.load_published_spot("aws")
    assert snap == {"fetchedAt": "2026-12-01T00:00:00Z", "regions": {
        "eu-west-1": {"m5.large|Linux": 0.05},
        "us-east-1": {"m5.large|Linux": 0.0434, "m5.large|Windows": 0.1311},
    }}
    assert aggregate.load_published_spot("gcp") is None


def test_spot_region_pricing_stripped_from_family_files():
    assert "spotRegionPricing" in aggregate.FAMILY_STRIP


def test_merge_instances_unions_spot_regions():
    a = {"instanceType": "D2s", "regions": ["eastus"], "spotRegionPricing": {"eastus": 0.01}, "spotPriceUSD_hourly": 0.01}
    b = {"instanceType": "D2s", "regions": ["westus"], "spotRegionPricing": {"westus": 0.02, "eastus": 0.5}}
    (merged,) = aggregate.merge_instances([a, b])
    assert merged["spotRegionPricing"] == {"eastus": 0.01, "westus": 0.02}
    assert merged["spotPriceUSD_hourly"] == 0.01


def test_azure_attach_spot():
    spot = {("Linux", "Standard_D2s_v5", "eastus"): 0.0192, ("Linux", "Standard_D2s_v5", "westeurope"): 0.021,
            ("Windows", "Standard_D2s_v5", "eastus"): 0.05, ("Linux", "Standard_D2s_v5", "nowhere"): 0.001}
    agg: dict = {}
    attach_spot(agg, spot, "Linux", "Standard_D2s_v5", "eastus", {"eastus": {}, "westeurope": {}})
    assert agg == {"spotRegionPricing": {"eastus": 0.0192, "westeurope": 0.021}, "spotPriceUSD_hourly": 0.0192}
    # Canonical region without spot: per-region only.
    agg2: dict = {}
    attach_spot(agg2, spot, "Linux", "Standard_D2s_v5", "centralus", {"centralus": {}, "westeurope": {}})
    assert agg2 == {"spotRegionPricing": {"westeurope": 0.021}}
    agg3: dict = {}
    attach_spot(agg3, spot, "Linux", "Standard_X", "eastus", {"eastus": {}})
    assert agg3 == {}

"""Per-region price files and locations.json (aggregate.py)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aggregate  # noqa: E402


def test_region_price_key_defaults():
    assert aggregate.region_price_key({"instanceType": "m5.large"}) == "m5.large|Linux|shared"
    assert aggregate.region_price_key(
        {"instanceType": "m5.large", "operatingSystem": "Windows", "tenancy": "dedicated"}
    ) == "m5.large|Windows|dedicated"


def test_write_region_prices(tmp_path, monkeypatch):
    monkeypatch.setattr(aggregate, "REGION_PRICES_DIR", tmp_path)
    raw = {
        "aws": [
            {"instanceType": "m5.large", "regionPricing": {"us-east-1": 0.096, "eu-west-2": {"priceUSD_hourly": 0.111}}},
            {"instanceType": "m5.large", "operatingSystem": "Windows", "regionPricing": {"us-east-1": 0.188}},
        ],
        "oci": [{"instanceType": "VM.Standard.E5.Flex"}],  # flat pricing: no files
    }
    written = aggregate.write_region_prices(raw)
    assert written == {"aws": ["eu-west-2", "us-east-1"]}
    us = json.loads((tmp_path / "aws" / "us-east-1.json").read_text())
    assert us == {"m5.large|Linux|shared": 0.096, "m5.large|Windows|shared": 0.188}
    assert not (tmp_path / "oci").exists()


def test_build_locations(tmp_path, monkeypatch):
    src = tmp_path / "region_locations.json"
    src.write_text(json.dumps({
        "locations": {"london": {"name": "London", "country": "United Kingdom", "countryCode": "GB", "continent": "Europe"}},
        "regions": {"aws": {"eu-west-2": "london", "us-east-1": "virginia-us"}, "azure": {"uksouth": "london"}},
    }))
    monkeypatch.setattr(aggregate, "LOCATIONS_SRC", src)
    index = {"providers": [
        {"id": "aws", "regions": ["eu-west-2", "us-east-1"]},
        {"id": "azure", "regions": ["uksouth", "eastus"]},
    ]}
    out = aggregate.build_locations(index)
    assert out == {"locations": {"london": {
        "name": "London", "country": "United Kingdom", "countryCode": "GB", "continent": "Europe",
        "regions": {"aws": ["eu-west-2"], "azure": ["uksouth"]},
    }}}

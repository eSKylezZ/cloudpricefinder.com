"""Tests for the AWS unchanged-version skip in fetch_aws."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.fetch_aws import _version_from_url  # noqa: E402


def test_version_from_ec2_url():
    url = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/20261201195509/us-east-1/index.json"
    assert _version_from_url(url, "AmazonEC2") == "20261201195509"


def test_version_from_savings_plan_url():
    url = "/savingsPlan/v1.0/aws/AWSComputeSavingsPlan/20261201191703/us-west-2-den-1/index.json"
    assert _version_from_url(url, "AWSComputeSavingsPlan") == "20261201191703"


def test_current_url_has_no_version():
    assert _version_from_url("/offers/v1.0/aws/AmazonEC2/current/us-east-1/index.json", "AmazonEC2") is None


def test_price_usd_handles_partition_currencies(monkeypatch):
    import scripts.fetch_aws as fa
    monkeypatch.setattr(fa, "convert_currency", lambda amount, cur, to="USD": amount * {"EUR": 1.1, "CNY": 0.14}[cur])
    assert fa._price_usd({"USD": "0.096"}) == 0.096
    assert abs(fa._price_usd({"EUR": "0.10"}) - 0.11) < 1e-9
    assert abs(fa._price_usd({"CNY": "1.0"}) - 0.14) < 1e-9
    assert fa._price_usd({}) == 0.0

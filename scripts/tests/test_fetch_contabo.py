"""Tests for fetch_contabo.parse_contabo against a trimmed copy of the real pricing page."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.fetch_contabo import parse_contabo  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "contabo"
TS = "2026-12-02T18:00:00+00:00"


def _html(name="pricing.html"):
    return (FIXTURES / name).read_text(encoding="utf-8")


def _by_type(records):
    return {r["instanceType"]: r for r in records}


def test_counts_and_families():
    records = parse_contabo(_html(), TS)
    assert len(records) == 26
    fam = {}
    for r in records:
        fam[r["family"]] = fam.get(r["family"], 0) + 1
    assert fam == {"cloud-vps": 6, "cloud-vps-plus": 6, "cloud-vds": 5, "storage-vps": 5, "dedicated": 4}
    assert all(r["provider"] == "contabo" and r["lastUpdated"] == TS for r in records)
    assert {r["type"] for r in records if r["family"] == "dedicated"} == {"dedicated-server"}


def test_cloud_vps_4_uses_contabo_usd_list_price_and_24m_commitment():
    # Row: data-sort-prices {"EUR":5.50,"USD":6.60,...}; rendered 24-month rate EUR 4.40 (20% off).
    rec = _by_type(parse_contabo(_html(), TS))["cloud-vps-4"]
    assert (rec["vCPU"], rec["memoryGiB"], rec["diskSizeGB"]) == (4, 8.0, 100)
    assert rec["priceUSD_monthly"] == 6.6
    assert rec["priceUSD_hourly"] == round(6.6 / HOURS_PER_MONTH, 6)
    [c] = rec["commitments"]
    assert c["term"] == "2yr" and c["savingsVsOnDemandPct"] == 20.0
    assert c["priceUSD_hourly"] == round(6.6 * 0.8 / HOURS_PER_MONTH, 6)


def test_vds_and_dedicated_specs():
    recs = _by_type(parse_contabo(_html(), TS))
    vds = recs["cloud-vds-m"]
    assert (vds["vCPU"], vds["memoryGiB"], vds["diskSizeGB"], vds["priceUSD_monthly"]) == (8, 32.0, 240, 81.5)
    genoa = recs["amd-genoa-24-cores"]
    assert (genoa["vCPU"], genoa["memoryGiB"], genoa["diskSizeGB"]) == (24, 128.0, 2000)
    assert genoa["priceUSD_monthly"] == 239.0
    assert genoa["raw"]["cpuModel"] == "AMD EPYC 9224"
    assert genoa["raw"]["soldOut"] is True
    assert genoa["commitments"][0]["savingsVsOnDemandPct"] == 10.0


def test_structure_changed_raises():
    with pytest.raises(RuntimeError, match="pricing tables"):
        parse_contabo(_html("broken.html"), TS)


def test_missing_embedded_prices_raises():
    html = _html().replace("data-sort-prices", "data-other", 1)
    with pytest.raises(RuntimeError, match="data-sort-prices"):
        parse_contabo(html, TS)


def test_implausible_price_raises():
    html = _html().replace('"USD":6600000', '"USD":0', 1)
    with pytest.raises(RuntimeError, match="implausible"):
        parse_contabo(html, TS)


def test_vat_inclusive_render_drops_commitment_not_list_price():
    # If the rendered price ever exceeds list (e.g. a VAT-inclusive locale), no commitment is invented.
    html = _html().replace('<div class="pre-decimal-col">4</div>', '<div class="pre-decimal-col">9</div>', 1)
    rec = _by_type(parse_contabo(html, TS))["cloud-vps-4"]
    assert rec["commitments"] == [] and rec["priceUSD_monthly"] == 6.6

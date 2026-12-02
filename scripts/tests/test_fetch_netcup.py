"""Tests for fetch_netcup.parse_netcup against trimmed copies of the real product pages."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.fetch_netcup import devalue_unflatten, parse_netcup  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "netcup"
TS = "2026-12-02T18:00:00+00:00"
RATE = 1.10  # fixed EUR->USD for deterministic tests


def _pages(**override):
    pages = {k: (FIXTURES / f"{k}.html").read_text(encoding="utf-8") for k in ("vps", "arm", "root")}
    pages.update(override)
    return pages


def _by_type(records):
    return {r["instanceType"]: r for r in records}


def test_counts_and_families():
    records = parse_netcup(_pages(), RATE, TS)
    assert len(records) == 17
    fam = {}
    for r in records:
        fam[r["family"]] = fam.get(r["family"], 0) + 1
    assert fam == {"vps": 5, "vps-arm": 5, "root-server": 7}
    assert all(r["provider"] == "netcup" and r["lastUpdated"] == TS for r in records)


def test_vps_500_price_includes_ipv4_and_matches_page():
    # Page: 1M "no preference" product EUR 7.48 net + EUR 0.50 IPv4 = 7.98 net
    # (the card's struck-through "€9.50 incl. 19% VAT").
    rec = _by_type(parse_netcup(_pages(), RATE, TS))["vps-500-g12.5"]
    assert rec["raw"]["priceEUR_monthly"] == 7.98
    assert rec["raw"]["ipv4AddonEUR"] == 0.5
    assert rec["priceUSD_monthly"] == round(7.98 * RATE, 4)
    assert rec["priceUSD_hourly"] == round(rec["priceUSD_monthly"] / HOURS_PER_MONTH, 6)
    assert (rec["vCPU"], rec["memoryGiB"], rec["diskSizeGB"]) == (2, 4.0, 64)
    assert rec["architecture"] == "x86_64" and rec["type"] == "cloud-server"
    assert "nue" in rec["regions"] and "eu" not in rec["regions"]
    terms = {c["term"]: c for c in rec["commitments"]}
    # 12M: 6.44 + 0.50 = 6.94 ; 24M: 5.40 + 0.50 = 5.90
    assert terms["1yr"]["priceUSD_hourly"] == round(6.94 * RATE / HOURS_PER_MONTH, 6)
    assert terms["2yr"]["priceUSD_hourly"] == round(5.90 * RATE / HOURS_PER_MONTH, 6)
    assert terms["2yr"]["payment"] == "no-upfront" and terms["2yr"]["product"] == "reserved"


def test_arm_and_root_server_specs():
    recs = _by_type(parse_netcup(_pages(), RATE, TS))
    arm = recs["vps-1000-arm-g12.5"]
    assert arm["architecture"] == "arm64" and arm["family"] == "vps-arm"
    rs = recs["rs-12000-g12.5"]
    assert (rs["vCPU"], rs["memoryGiB"], rs["diskSizeGB"]) == (20, 96.0, 1500)
    assert rs["raw"]["dedicatedCores"] is True
    assert rs["raw"]["priceEUR_monthly"] == 209.6  # 209.10 + 0.50


def test_devalue_references_and_wrappers():
    arr = [{"a": 1, "b": 2}, ["Reactive", 3], [4, 4], "x", 7]
    out = devalue_unflatten(arr)
    assert out == {"a": "x", "b": [7, 7]}


def test_structure_changed_raises():
    with pytest.raises(RuntimeError, match="product cards"):
        parse_netcup(_pages(vps=(FIXTURES / "broken.html").read_text(encoding="utf-8")), RATE, TS)


def test_missing_payload_raises():
    with pytest.raises(RuntimeError, match="__NUXT_DATA__ not found"):
        parse_netcup(_pages(root="<html><body><h3>RS 500 G12.5</h3></body></html>"), RATE, TS)


def test_inconsistent_card_prices_raise():
    # A rendered card price far off the embedded product price must abort, not publish.
    vps = _pages()["vps"].replace("€8.26", "€18.26", 1)
    with pytest.raises(RuntimeError, match="inconsistent"):
        parse_netcup(_pages(vps=vps), RATE, TS)


def test_implausible_rate_raises():
    with pytest.raises(RuntimeError, match="EUR->USD"):
        parse_netcup(_pages(), 0.0, TS)

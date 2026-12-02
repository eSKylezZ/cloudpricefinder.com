"""Tests for fetch_kamatera.parse_kamatera against a trimmed copy of the real pricing page."""

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.fetch_kamatera import extract_kamatera_data, parse_kamatera  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "kamatera"
TS = "2026-12-02T18:00:00+00:00"


def _html(name="pricing.html"):
    return (FIXTURES / name).read_text(encoding="utf-8")


def _by_type(records):
    return {r["instanceType"]: r for r in records}


def test_counts_and_families():
    records = parse_kamatera(_html(), TS)
    assert len(records) == 158
    families = {r["family"] for r in records}
    assert families == {"availability", "general-purpose", "burstable", "dedicated"}
    assert all(r["provider"] == "kamatera" and r["type"] == "cloud-server" for r in records)
    assert all(r["lastUpdated"] == TS and r["commitments"] == [] for r in records)


def test_preset_cards_match_published_prices():
    # The page's "Recommended" cards: Basic $4, Standard $25, Pro $39 per month.
    recs = _by_type(parse_kamatera(_html(), TS))
    basic, standard, pro = recs["A1-1GB"], recs["B2-2GB"], recs["B2-4GB"]
    assert basic["priceUSD_monthly"] == 4.0
    assert standard["priceUSD_monthly"] == 25.0
    assert pro["priceUSD_monthly"] == 39.0
    assert pro["vCPU"] == 2 and pro["memoryGiB"] == 4 and pro["diskSizeGB"] == 20
    assert basic["priceUSD_hourly"] == round(4.0 / HOURS_PER_MONTH, 6)
    assert "US-NY2" in basic["regions"] and len(basic["regions"]) >= 10


def test_dedicated_config_price_is_sum_of_options():
    # 4 dedicated cores ($85) + 16 GB RAM for type D + 20 GB disk ($6)
    data = extract_kamatera_data(_html())
    ram_d16 = next(r["price"] for r in data["ramMB"]["D"] if r["value"] == "16384")
    rec = _by_type(parse_kamatera(_html(), TS))["D4-16GB"]
    assert rec["priceUSD_monthly"] == 85 + ram_d16 + 6
    assert rec["family"] == "dedicated"


def test_structure_changed_raises():
    with pytest.raises(RuntimeError, match="KAMATERA_DATA not found"):
        parse_kamatera(_html("broken.html"), TS)


def _mutate(fn):
    html = _html()
    m = re.search(r"var KAMATERA_DATA = (\{.*\});", html, re.S)
    data = json.loads(m.group(1))
    fn(data)
    return html[:m.start(1)] + json.dumps(data) + html[m.end(1):]


def test_too_few_plans_raises():
    html = _mutate(lambda d: d.update(cpuOptions=d["cpuOptions"][:5]))
    with pytest.raises(RuntimeError, match="floor"):
        parse_kamatera(html, TS)


def test_implausible_price_raises():
    def zero_prices(d):
        for c in d["cpuOptions"]:
            c["price"] = -100
    with pytest.raises(RuntimeError, match="implausible price"):
        parse_kamatera(_mutate(zero_prices), TS)

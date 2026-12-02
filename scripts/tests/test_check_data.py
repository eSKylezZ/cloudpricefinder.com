"""Tests for scripts/check_data.py."""

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from check_data import check  # noqa: E402

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
FRESH = "2026-12-06T04:00:00+00:00"
OLD = "2026-05-14T19:00:00+00:00"


def idx(**providers):
    return {"providers": [{"id": pid, "instanceCount": n, "lastUpdated": ts} for pid, (n, ts) in providers.items()]}


def test_passes_on_normal_refresh():
    ok, problems, report = check(idx(aws=(7800, FRESH), gcp=(190, FRESH)),
                                 idx(aws=(7762, OLD), gcp=(185, OLD)), now=NOW)
    assert ok, problems
    assert "All checks passed" in report


def test_fails_when_provider_disappears():
    ok, problems, _ = check(idx(aws=(7800, FRESH)), idx(aws=(7762, OLD), gcp=(185, OLD)), now=NOW)
    assert not ok
    assert any("`gcp`" in p and "missing" in p for p in problems)


def test_fails_on_large_drop():
    ok, problems, _ = check(idx(aws=(3000, FRESH)), idx(aws=(7762, OLD)), now=NOW)
    assert not ok
    assert any("dropped" in p for p in problems)


def test_stale_provider_is_warning_not_failure():
    ok, problems, report = check(idx(aws=(7800, FRESH), gcp=(185, OLD)),
                                 idx(aws=(7762, OLD), gcp=(185, OLD)), now=NOW)
    assert ok, problems
    assert "Stale providers" in report and "`gcp`" in report


def test_fails_when_empty():
    ok, problems, _ = check({"providers": []}, None, now=NOW)
    assert not ok


def test_failed_fetch_flagged_stale_with_reason():
    ok, _, report = check(idx(aws=(7800, FRESH), gcp=(185, FRESH)), idx(aws=(7762, OLD), gcp=(185, OLD)),
                          now=NOW, fetch_errors={"gcp": "GCP authentication failed"})
    assert ok
    assert "`gcp`: GCP authentication failed" in report


def test_monthly_provider_within_backstop_not_stale():
    # AWS only re-downloads when AWS publishes (~monthly): 3 weeks old is fine.
    three_weeks = "2026-11-15T00:00:00+00:00"
    ok, _, report = check(idx(aws=(7800, three_weeks)), idx(aws=(7762, OLD)), now=NOW)
    assert ok and "Stale providers" not in report


def test_products_missing_category_fails():
    from check_data import check_products
    before = {"providers": {"aws": {"ai": {"count": 150}, "database": {"count": 1800}}}}
    after = {"providers": {"aws": {"database": {"count": 1790}}, "anthropic": {"ai": {"count": 22}}}}
    problems, report = check_products(after, before)
    assert any("aws/ai" in p and "missing" in p for p in problems)
    assert "🆕 new" in report  # anthropic/ai is new, not a problem
    assert len(problems) == 1


def test_os_premium_check_catches_licence_missing(tmp_path):
    import json as _json
    from check_data import check_os_premiums
    fam = tmp_path / "aws"
    fam.mkdir()
    rows = []
    for n in range(40):
        rows.append({"instanceType": f"m{n}.large", "operatingSystem": "Linux", "tenancy": "shared", "priceUSD_hourly": 0.1})
        # Windows priced like Linux for half the types (licence missing)
        rows.append({"instanceType": f"m{n}.large", "operatingSystem": "Windows", "tenancy": "shared",
                     "priceUSD_hourly": 0.1 if n % 2 else 0.19})
    (fam / "m.json").write_text(_json.dumps(rows), encoding="utf-8")
    problems, report = check_os_premiums(tmp_path)
    assert problems and "priced exactly like Linux" in problems[0]

    for r in rows:
        if r["operatingSystem"] == "Windows":
            r["priceUSD_hourly"] = 0.19
    (fam / "m.json").write_text(_json.dumps(rows), encoding="utf-8")
    problems, _ = check_os_premiums(tmp_path)
    assert problems == []

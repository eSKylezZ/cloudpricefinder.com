#!/usr/bin/env python3
"""
Data-quality gate for a pricing refresh.

Compares a freshly aggregated data/index.json against the previously
published one and fails (exit 1) if the refresh looks broken:

  - no instances at all
  - a provider that was published before is now missing
  - a provider's instance count dropped by more than --max-drop (default 30%)

Providers are reported as stale (a warning, not a failure — aggregate.py
reuses published data when a fetch fails, so the site keeps working) when
their fetch failed this run (errors in the orchestrator's --summary file) or,
as a backstop, when their newest record is older than --stale-days. AWS
legitimately ages up to ~5 weeks: it is only re-downloaded when AWS
publishes a new price version (about monthly).

Writes a Markdown report to stdout, to --report if given, and to
$GITHUB_STEP_SUMMARY when running in GitHub Actions.

Usage:
    python scripts/check_data.py --baseline /tmp/index.before.json         [--summary data/summary.json] [--report report.md]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INDEX = REPO_ROOT / "data" / "index.json"
DEFAULT_PRODUCTS_INDEX = REPO_ROOT / "data" / "products" / "index.json"


def _load(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _providers(index: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not index:
        return {}
    return {p["id"]: p for p in index.get("providers", [])}


def _age_days(ts: str | None, now: datetime) -> float | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (now - dt).total_seconds() / 86400


def check(
    new_index: dict[str, Any],
    baseline: dict[str, Any] | None,
    max_drop: float = 0.30,
    stale_days: float = 45.0,
    now: datetime | None = None,
    fetch_errors: dict[str, str] | None = None,
) -> tuple[bool, list[str], str]:
    """Return (ok, problems, markdown_report)."""
    now = now or datetime.now(timezone.utc)
    new = _providers(new_index)
    old = _providers(baseline)
    problems: list[str] = []
    stale: list[str] = []
    fetch_errors = fetch_errors or {}

    if sum(p.get("instanceCount", 0) for p in new.values()) == 0:
        problems.append("No instances in the new index.")

    for pid in sorted(set(old) - set(new)):
        problems.append(f"Provider `{pid}` was published before but is missing now.")

    rows = []
    for pid in sorted(set(new) | set(old)):
        before = old.get(pid, {}).get("instanceCount")
        after = new.get(pid, {}).get("instanceCount")
        change = ""
        if before and after is not None:
            delta = (after - before) / before
            change = f"{delta:+.0%}"
            if delta < -max_drop:
                problems.append(
                    f"`{pid}` instance count dropped {before} → {after} ({delta:.0%}), "
                    f"more than the {max_drop:.0%} limit."
                )
        age = _age_days(new.get(pid, {}).get("lastUpdated"), now)
        if pid in new and (pid in fetch_errors or age is None or age > stale_days):
            stale.append(pid)
        fetched = new.get(pid, {}).get("lastUpdated") or "—"
        status = "⚠️ stale" if pid in stale else ("❌ missing" if pid not in new else "✅")
        rows.append(f"| {pid} | {before if before is not None else '—'} | "
                    f"{after if after is not None else '—'} | {change or '—'} | {fetched[:10]} | {status} |")

    lines = [
        "## Pricing data refresh",
        "",
        "| Provider | Before | After | Change | Data as of | Status |",
        "|---|---:|---:|---:|---|---|",
        *rows,
        "",
    ]
    if stale:
        lines.append("**Stale providers** (previously published data kept):")
        for p in stale:
            reason = fetch_errors.get(p) or f"no fresh data in {stale_days:g} days"
            lines.append(f"- `{p}`: {str(reason)[:200]}")
        lines.append("")
    if problems:
        lines.append("### ❌ Checks failed")
        lines.extend(f"- {p}" for p in problems)
    else:
        lines.append("✅ All checks passed.")
    return not problems, problems, "\n".join(lines) + "\n"


def check_products(
    new_products: dict[str, Any] | None,
    baseline: dict[str, Any] | None,
    max_drop: float = 0.30,
) -> tuple[list[str], str]:
    """Compare data/products/index.json ({providers: {p: {category: {count}}}})."""
    def flat(idx: dict[str, Any] | None) -> dict[tuple[str, str], int]:
        out: dict[tuple[str, str], int] = {}
        for prov, cats in ((idx or {}).get("providers") or {}).items():
            for cat, meta in (cats or {}).items():
                out[(prov, cat)] = int((meta or {}).get("count", 0))
        return out

    new, old = flat(new_products), flat(baseline)
    if not new and not old:
        return [], ""
    problems: list[str] = []
    rows = []
    for key in sorted(set(new) | set(old)):
        before, after = old.get(key), new.get(key)
        status = "✅"
        if after is None:
            status = "❌ missing"
            problems.append(f"Product category `{key[0]}/{key[1]}` was published before but is missing now.")
        elif before and (after - before) / before < -max_drop:
            status = "❌ dropped"
            problems.append(f"`{key[0]}/{key[1]}` products dropped {before} → {after}.")
        elif before is None:
            status = "🆕 new"
        rows.append(f"| {key[0]} | {key[1]} | {before if before is not None else '—'} | "
                    f"{after if after is not None else '—'} | {status} |")
    lines = [
        "### Products (storage, databases, AI)", "",
        "| Provider | Category | Before | After | Status |", "|---|---|---:|---:|---|", *rows, "",
    ]
    return problems, "\n".join(lines) + "\n"


def check_os_premiums(
    families_dir: Path, max_cheaper_share: float = 0.01, max_equal_share: float = 0.05
) -> tuple[list[str], str]:
    """Price sanity: a Windows/RHEL/SUSE row should never be cheaper than the
    Linux row for the same instance type and tenancy, and Windows should
    (almost) never cost exactly the same as Linux — both signal that a fetcher
    picked a partial SKU (licence-only or infrastructure-only)."""
    if not families_dir.is_dir():
        return [], ""
    problems: list[str] = []
    rows = []
    for prov_dir in sorted(p for p in families_dir.iterdir() if p.is_dir()):
        recs = []
        for f in prov_dir.glob("*.json"):
            with open(f, encoding="utf-8") as fh:
                recs.extend(json.load(fh))
        linux = {(r.get("instanceType"), r.get("tenancy", "shared")): r.get("priceUSD_hourly")
                 for r in recs if r.get("operatingSystem", "Linux") == "Linux"}
        other = [r for r in recs if r.get("operatingSystem") not in (None, "Linux", "macOS")]
        if not other:
            continue
        cheaper, windows_equal, windows_total = [], 0, 0
        for r in other:
            base = linux.get((r.get("instanceType"), r.get("tenancy", "shared")))
            price = r.get("priceUSD_hourly") or 0
            if not base:
                continue
            if price < base * 0.99:
                cheaper.append(f"{r.get('instanceType')} {r.get('operatingSystem')} ${price} < Linux ${base}")
            if r.get("operatingSystem") == "Windows":
                windows_total += 1
                if abs(price - base) < 1e-9:
                    windows_equal += 1
        equal_share = windows_equal / windows_total if windows_total else 0.0
        status = "✅"
        if len(cheaper) > max(2, max_cheaper_share * len(other)):
            status = "❌"
            problems.append(f"`{prov_dir.name}`: {len(cheaper)} non-Linux rows cheaper than Linux, e.g. {cheaper[0]}")
        if windows_total >= 20 and equal_share > max_equal_share:
            status = "❌"
            problems.append(
                f"`{prov_dir.name}`: {windows_equal}/{windows_total} Windows rows priced exactly like Linux "
                f"({equal_share:.0%}) — licence missing?"
            )
        rows.append(f"| {prov_dir.name} | {len(other)} | {len(cheaper)} | {windows_equal}/{windows_total} | {status} |")
    if not rows:
        return problems, ""
    lines = ["### OS price sanity", "",
             "| Provider | Non-Linux rows | Cheaper than Linux | Windows = Linux | Status |",
             "|---|---:|---:|---:|---|", *rows, ""]
    return problems, "\n".join(lines) + "\n"


def unmapped_regions(index: dict[str, Any], mapping_path: Path) -> list[str]:
    """Regions with no entry in the location map (they can't be picked by location)."""
    mapping = _load(mapping_path) or {}
    regions = mapping.get("regions", {})
    return [
        f"{p['id']}:{r}"
        for p in index.get("providers", [])
        for r in p.get("regions") or []
        if r not in regions.get(p["id"], {})
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX, help="new index.json (default: data/index.json)")
    parser.add_argument("--baseline", type=Path, help="previously published index.json to compare against")
    parser.add_argument("--report", type=Path, help="also write the Markdown report here")
    parser.add_argument("--max-drop", type=float, default=0.30, help="max allowed per-provider drop (0.30 = 30%%)")
    parser.add_argument("--stale-days", type=float, default=45.0, help="flag providers older than this many days")
    parser.add_argument("--summary", type=Path, help="orchestrator summary.json; providers with errors are flagged stale")
    parser.add_argument("--products-index", type=Path, default=DEFAULT_PRODUCTS_INDEX, help="new products/index.json")
    parser.add_argument("--products-baseline", type=Path, help="previously published products/index.json")
    args = parser.parse_args()

    new_index = _load(args.index)
    if new_index is None:
        print(f"ERROR: {args.index} not found", file=sys.stderr)
        return 1
    summary = _load(args.summary) or {}
    errors = summary.get("errors") if isinstance(summary.get("errors"), dict) else {}
    ok, _problems, report = check(
        new_index, _load(args.baseline), args.max_drop, args.stale_days, fetch_errors=errors
    )
    os_problems, os_report = check_os_premiums(args.index.parent / "families")
    if os_report:
        report += "\n" + os_report
    if os_problems:
        ok = False
        report += "\n### ❌ OS price checks failed\n" + "".join(f"- {p}\n" for p in os_problems)
    if args.products_baseline:
        p_problems, p_report = check_products(_load(args.products_index), _load(args.products_baseline), args.max_drop)
        report += "\n" + p_report
        if p_problems:
            ok = False
            report += "\n### ❌ Product checks failed\n" + "".join(f"- {p}\n" for p in p_problems)

    # Informational only: a provider launching a region must not block fresh prices.
    unmapped = unmapped_regions(new_index, Path(__file__).resolve().parent / "data" / "region_locations.json")
    # Vast.ai regions are wherever its hosts happen to be that day. Counting them
    # in one line keeps a real new cloud region from being buried in the list.
    vast = [r for r in unmapped if r.startswith("vast:")]
    unmapped = [r for r in unmapped if r not in vast]
    if vast:
        report += f"\n{len(vast)} Vast.ai host place(s) aren't in the location map (not a problem).\n"
    if unmapped:
        report += (
            "\n### ℹ️ Regions without a location\n"
            "Add these to `scripts/data/region_locations.json` so they appear in the location picker:\n"
            + "".join(f"- `{r}`\n" for r in unmapped[:50])
        )

    print(report)
    if args.report:
        args.report.write_text(report, encoding="utf-8")
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write(report)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

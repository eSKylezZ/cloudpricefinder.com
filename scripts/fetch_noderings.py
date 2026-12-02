#!/usr/bin/env python3
"""
NodeRings Marketplace VPS Fetcher for CloudPriceFinder v3.

NodeRings publishes a public, keyless VPS price index as CSV
(https://noderings.com/vps-price-index.csv, page: /vps-price-index) and
invited us to use it (repo issue #29). The index covers budget providers and
hyperscalers as well as the plans sold through the NodeRings marketplace; only
the marketplace rows (``provider_type == "noderings"``) are published here, as
provider ``noderings`` - a marketplace like Vast.ai, where the CSV's
``provider`` column is the seller (the host behind the plan).

CSV columns used (one row per plan x city x billing option):
    provider, provider_type, plan, vcpus, vcpu_type, memory_gb, disk_gb,
    city, country, billing (monthly|hourly), listed_price, listed_currency,
    listed_period (month|hour), monthly_usd_with_ipv4, included_traffic_tb,
    overage_usd_per_tb, ipv4_included, source (seller page URL), checked (date)

Record shape:
    * One record per seller plan (seller + plan + specs). Locations where the
      same plan is sold are collapsed into one record with several regions;
      ``regionPricing`` is added only when the price differs by location
      (aggregate.py's convention for per-location prices, as for Vast.ai).
    * instanceType = slug of "<seller>-<plan>" - always seller-prefixed, so
      slugs stay stable when two sellers list the same plan name (NodeRings
      plan names such as "SC-GC-2C-4G-40" are a shared naming scheme).
    * family = seller slug.
    * priceUSD_monthly = cheapest monthly-billed ``monthly_usd_with_ipv4`` (the
      monthly price including an IPv4 address); hourly-billed rows' monthly
      equivalent is used only when a plan has no monthly billing.
    * priceUSD_hourly = cheapest listed hourly price when the plan is offered
      with hourly billing (USD), else priceUSD_monthly / 730.44.
    * memory_gb is treated as GiB, as the other fetchers do with "GB" specs.
    * region codes are city slugs (e.g. "ashburn"); map new ones in
      scripts/data/region_locations.json under "noderings".

Rows with a missing/zero price or spec are skipped (counted); exact duplicate
rows are dropped. Raises if the CSV is unreachable, lacks required columns or
has no usable marketplace rows - the orchestrator then keeps published data.

Usage:
    python scripts/fetch_noderings.py [--output PATH]
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.data_validator import validate_instance_data
from scripts.utils.http_client import HOURS_PER_MONTH, USER_AGENT, make_session, redact

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fetch_noderings")

CSV_URL = "https://noderings.com/vps-price-index.csv"
PAGE_URL = "https://noderings.com/vps-price-index"
SOURCE = "noderings_vps_price_index"
MARKETPLACE_TYPE = "noderings"
REQUEST_TIMEOUT = 60
MAX_RETRIES = 3
RETRY_BACKOFF = 5
MAX_MONTHLY_USD = 20000.0

REQUIRED_COLUMNS = (
    "provider", "provider_type", "plan", "vcpus", "vcpu_type", "memory_gb", "disk_gb",
    "city", "country", "billing", "listed_price", "listed_currency", "listed_period",
    "monthly_usd_with_ipv4", "included_traffic_tb", "source", "checked",
)

_DEDICATED_RE = re.compile(r"dedicated[\s_-]*server|bare[\s_-]*metal|\bdedi\b", re.I)
_ARM_RE = re.compile(r"\b(arm|arm64|aarch64|ampere|graviton|neoverse)\b", re.I)

_MARKETPLACE_NOTE = (
    "NodeRings is a marketplace; plans are sold by independent sellers. "
    "Monthly prices include an IPv4 address (NodeRings VPS price index)."
)

# Country name (as written in the CSV) -> ISO 3166-1 alpha-2.
COUNTRY_CODES: Dict[str, str] = {
    "Australia": "AU", "Austria": "AT", "Belgium": "BE", "Brazil": "BR", "Bulgaria": "BG",
    "Canada": "CA", "Chile": "CL", "Czech Republic": "CZ", "Czechia": "CZ", "Denmark": "DK",
    "Finland": "FI", "France": "FR", "Germany": "DE", "Hong Kong": "HK", "India": "IN",
    "Indonesia": "ID", "Ireland": "IE", "Israel": "IL", "Italy": "IT", "Japan": "JP",
    "Lithuania": "LT", "Luxembourg": "LU", "Malaysia": "MY", "Mexico": "MX", "Netherlands": "NL",
    "New Zealand": "NZ", "Norway": "NO", "Poland": "PL", "Portugal": "PT", "Romania": "RO",
    "Saudi Arabia": "SA", "Singapore": "SG", "South Africa": "ZA", "South Korea": "KR",
    "Spain": "ES", "Sweden": "SE", "Switzerland": "CH", "Taiwan": "TW", "Thailand": "TH",
    "Turkey": "TR", "United Arab Emirates": "AE", "United Kingdom": "GB", "United States": "US",
    "Vietnam": "VN",
}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _get_csv(session: requests.Session, url: str = CSV_URL) -> str:
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = session.get(url, timeout=REQUEST_TIMEOUT, headers={"Accept": "text/csv"})
            r.raise_for_status()
            r.encoding = "utf-8"
            return r.text
        except requests.RequestException as exc:
            if attempt == MAX_RETRIES:
                raise
            wait = RETRY_BACKOFF * (2 ** (attempt - 1))
            logger.warning(f"Attempt {attempt}/{MAX_RETRIES} failed for {redact(url)}: {redact(exc)}. "
                           f"Retrying in {wait:.0f}s...")
            time.sleep(wait)
    raise RuntimeError(f"Failed to fetch {url}")


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _num(value: Optional[str]) -> Optional[float]:
    try:
        v = float((value or "").strip())
    except ValueError:
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def _traffic(value: str) -> Any:
    """included_traffic_tb: a number of TB, 'unmetered', or empty (unknown)."""
    v = (value or "").strip().lower()
    if not v:
        return None
    n = _num(v)
    return n if n is not None else v


def _parse_row(row: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """Normalise one marketplace CSV row into an offer, or None if unusable."""
    seller = (row.get("provider") or "").strip()
    plan = (row.get("plan") or "").strip()
    city = (row.get("city") or "").strip()
    country = (row.get("country") or "").strip()
    vcpus = _num(row.get("vcpus"))
    mem = _num(row.get("memory_gb"))
    disk = _num(row.get("disk_gb"))
    monthly = _num(row.get("monthly_usd_with_ipv4"))
    listed = _num(row.get("listed_price"))
    if not (seller and plan and city):
        return None
    if not vcpus or vcpus <= 0 or not mem or mem <= 0 or not disk or disk <= 0:
        return None
    if not monthly or not (0 < monthly < MAX_MONTHLY_USD):
        return None
    billing = (row.get("billing") or "").strip().lower()
    currency = (row.get("listed_currency") or "").strip().upper()
    period = (row.get("listed_period") or "").strip().lower()
    hourly = None
    if billing == "hourly" and period == "hour" and currency == "USD" and listed and listed > 0:
        hourly = listed
    return {
        "seller": seller,
        "plan": plan,
        "vcpus": int(vcpus) if float(vcpus).is_integer() else vcpus,
        "memoryGiB": mem,
        "diskGB": int(disk) if float(disk).is_integer() else disk,
        "vcpuType": (row.get("vcpu_type") or "").strip().lower(),
        "city": city,
        "country": country,
        "region": slugify(city),
        "billing": billing,
        "listedPrice": listed,
        "currency": currency,
        "listedPeriod": period,
        "monthlyUSD": monthly,
        "hourlyUSD": hourly,
        "includedTrafficTB": _traffic(row.get("included_traffic_tb", "")),
        "overageUSDperTB": _num(row.get("overage_usd_per_tb")),
        "ipv4Included": (row.get("ipv4_included") or "").strip().lower() == "true",
        "diskAdded": (row.get("disk_added") or "").strip().lower() == "true",
        "sourceUrl": (row.get("source") or "").strip(),
        "checkDate": (row.get("checked") or "").strip(),
    }


def _effective_hourly(offer: Dict[str, Any]) -> float:
    return offer["hourlyUSD"] if offer["hourlyUSD"] else offer["monthlyUSD"] / HOURS_PER_MONTH


def _build_record(offers: List[Dict[str, Any]], instance_type: str, fetched_at: str) -> Dict[str, Any]:
    first = offers[0]
    seller, plan = first["seller"], first["plan"]
    monthly_billed = [o for o in offers if o["billing"] != "hourly"]
    hourly_billed = [o for o in offers if o["hourlyUSD"]]
    headline = min(monthly_billed or offers, key=lambda o: o["monthlyUSD"])
    monthly = headline["monthlyUSD"]
    hourly_offer = min(hourly_billed, key=lambda o: o["hourlyUSD"]) if hourly_billed else None
    hourly = hourly_offer["hourlyUSD"] if hourly_offer else monthly / HOURS_PER_MONTH

    regions = sorted({o["region"] for o in offers})
    per_region = {r: round(min(_effective_hourly(o) for o in offers if o["region"] == r), 6) for r in regions}
    location_details = []
    for r in regions:
        o = next(o for o in offers if o["region"] == r)
        location_details.append({
            "code": r,
            "city": o["city"],
            "country": o["country"],
            "countryCode": COUNTRY_CODES.get(o["country"]),
            "region": r,
        })

    text = f"{plan} {first['vcpuType']}"
    arch = "arm64" if _ARM_RE.search(text) else "x86_64"
    rec_type = "dedicated-server" if _DEDICATED_RE.search(plan) else "cloud-server"
    vcpu_label = f"{first['vcpuType']} vCPU" if first["vcpuType"] else "vCPU"
    traffic = headline["includedTrafficTB"]
    traffic_txt = ("unmetered traffic" if traffic == "unmetered"
                   else f"{traffic:g} TB traffic" if isinstance(traffic, float) else None)
    cities = ", ".join(sorted({o["city"] for o in offers}))
    desc = (f"NodeRings marketplace - {plan} by {seller}: {first['vcpus']} {vcpu_label}, "
            f"{first['memoryGiB']:g} GB RAM, {first['diskGB']} GB disk"
            + (f", {traffic_txt}" if traffic_txt else "")
            + f" ({cities}). Monthly price includes IPv4")
    if hourly_offer:
        desc += f"; hourly billing ${hourly_offer['hourlyUSD']:g}/hr in {hourly_offer['city']}"

    record: Dict[str, Any] = {
        "provider": "noderings",
        "type": rec_type,
        "instanceType": instance_type,
        "family": slugify(seller),
        "architecture": arch,
        "vCPU": first["vcpus"],
        "memoryGiB": first["memoryGiB"],
        "diskSizeGB": first["diskGB"],
        "priceUSD_hourly": round(hourly, 6),
        "priceUSD_monthly": round(monthly, 2),
        "regions": regions,
        "locationDetails": location_details,
        "commitments": [],
        "source": SOURCE,
        "description": desc,
        "lastUpdated": fetched_at,
        "operatingSystem": "Linux",
        "tenancy": "shared",
        "raw": {
            "seller": seller,
            "plan": plan,
            "sourceUrl": headline["sourceUrl"],
            "checkDate": max(o["checkDate"] for o in offers),
            "vcpu_type": first["vcpuType"],
            "includedTrafficTB": traffic,
            "overageUSDperTB": headline["overageUSDperTB"],
            "ipv4Included": headline["ipv4Included"],
            "billing": headline["billing"],
            "listedPrice": headline["listedPrice"],
            "currency": headline["currency"],
            "listedPeriod": headline["listedPeriod"],
            "priceIncludesIPv4": True,
            "offers": [
                {k: o[k] for k in ("city", "country", "region", "billing", "listedPrice", "currency",
                                   "listedPeriod", "monthlyUSD", "includedTrafficTB", "overageUSDperTB")}
                for o in sorted(offers, key=lambda o: (o["region"], o["billing"], o["monthlyUSD"]))
            ],
            "indexUrl": PAGE_URL,
            "note": _MARKETPLACE_NOTE,
        },
    }
    if len(set(per_region.values())) > 1:
        record["regionPricing"] = per_region
    return record


# ---------------------------------------------------------------------------
# Main parser
# ---------------------------------------------------------------------------

def parse_noderings(csv_text: str, fetched_at: str) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Parse the price-index CSV into marketplace records. Raises RuntimeError on bad input."""
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("﻿")))
    columns = [c.strip() for c in (reader.fieldnames or [])]
    missing = [c for c in REQUIRED_COLUMNS if c not in columns]
    if missing:
        raise RuntimeError(f"NodeRings: CSV columns missing: {missing} (got {columns})")
    reader.fieldnames = columns

    stats: Counter = Counter()
    seen_rows = set()
    groups: Dict[Tuple, List[Dict[str, Any]]] = {}
    for row in reader:
        stats["rows"] += 1
        if (row.get("provider_type") or "").strip().lower() != MARKETPLACE_TYPE:
            continue
        stats["marketplace_rows"] += 1
        key = tuple((k, (v or "").strip()) for k, v in sorted(row.items(), key=lambda kv: str(kv[0])))
        if key in seen_rows:
            stats["duplicates"] += 1
            continue
        seen_rows.add(key)
        offer = _parse_row(row)
        if offer is None:
            stats["skipped"] += 1
            logger.warning(f"NodeRings: skipping row with missing/zero price or specs: "
                           f"{row.get('provider')!r} {row.get('plan')!r} {row.get('city')!r}")
            continue
        gkey = (offer["seller"].lower(), offer["plan"].lower(), offer["vcpus"], offer["memoryGiB"],
                offer["diskGB"], offer["vcpuType"])
        groups.setdefault(gkey, []).append(offer)

    if stats["marketplace_rows"] == 0:
        raise RuntimeError(f"NodeRings: no marketplace rows (provider_type={MARKETPLACE_TYPE!r}) "
                           f"in {stats['rows']} CSV rows")
    if not groups:
        raise RuntimeError(f"NodeRings: all {stats['marketplace_rows']} marketplace rows were unusable")

    # instanceType: seller-plan slug; a spec suffix only if one seller lists
    # the same plan name with different specs.
    base_counts = Counter(slugify(f"{g[0]['seller']}-{g[0]['plan']}") for g in groups.values())
    records = []
    for offers in groups.values():
        o = offers[0]
        slug = slugify(f"{o['seller']}-{o['plan']}")
        if base_counts[slug] > 1:
            slug = slugify(f"{slug}-{o['vcpus']}c-{o['memoryGiB']:g}g-{o['diskGB']}gb-{o['vcpuType']}")
        records.append(_build_record(offers, slug, fetched_at))
    records.sort(key=lambda r: (r["family"], r["vCPU"], r["memoryGiB"], r["instanceType"]))

    names = [r["instanceType"] for r in records]
    if len(set(names)) != len(names):
        raise RuntimeError("NodeRings: duplicate instanceType slugs")
    stats["records"] = len(records)
    stats["sellers"] = len({r["family"] for r in records})
    stats["locations"] = len({reg for r in records for reg in r["regions"]})
    return records, dict(stats)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def fetch_noderings_data() -> List[Dict[str, Any]]:
    """Entry point for the orchestrator. Raises on any fetch/parse failure."""
    session = make_session(USER_AGENT)
    text = _get_csv(session)
    fetched_at = datetime.now(timezone.utc).isoformat()
    records, stats = parse_noderings(text, fetched_at)
    valid = [r for r in records if validate_instance_data(r)]
    if not valid:
        raise RuntimeError("NodeRings: no records passed validation")
    logger.info(f"NodeRings: {stats['rows']} CSV rows, {stats['marketplace_rows']} marketplace rows "
                f"({stats.get('duplicates', 0)} duplicate, {stats.get('skipped', 0)} skipped) -> "
                f"{len(valid)} plans from {stats['sellers']} sellers in {stats['locations']} locations")
    return valid


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="NodeRings marketplace VPS fetcher (CloudPriceFinder v3)")
    parser.add_argument("--output", default="data/providers/noderings.raw.json",
                        help="Output JSON file path (default: data/providers/noderings.raw.json)")
    args = parser.parse_args(argv)

    try:
        records = fetch_noderings_data()
    except Exception as exc:
        logger.error(f"NodeRings fetch failed: {redact(exc)}")
        return 1

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(records, f, indent=2, ensure_ascii=False)
    logger.info(f"Wrote {len(records)} instances to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

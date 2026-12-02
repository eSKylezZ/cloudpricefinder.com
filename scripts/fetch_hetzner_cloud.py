#!/usr/bin/env python3
"""
Hetzner Cloud fetcher for CloudPriceFinder v3.

Two data paths, chosen by whether HCLOUD_TOKEN is set:

1. Official API (preferred, HCLOUD_TOKEN set; Bearer auth)
   Docs: https://docs.hetzner.cloud/reference/cloud  (OpenAPI: https://docs.hetzner.cloud/cloud.spec.json)
       GET https://api.hetzner.cloud/v1/server_types   (page/per_page pagination, per_page max 50)
       GET https://api.hetzner.cloud/v1/locations      (city / country per location name)
   Each server type carries a ``prices`` list with one entry per location;
   ``price_hourly`` / ``price_monthly`` are EUR strings with ``net`` and
   ``gross`` variants. We use **net** (excl. VAT) prices, which is what every
   other provider in this dataset quotes. Deprecated types are skipped.

2. Public pricing pages (fallback, no token)
       https://www.hetzner.com/cloud/cost-optimized/
       https://www.hetzner.com/cloud/regular-performance/
       https://www.hetzner.com/cloud/general-purpose/
   Server-rendered plan tables (``div.cloud-matrix-product`` rows). Each row
   states the cheapest ("from") monthly + hourly price and, per location
   group, the monthly price. robots.txt allows these paths (``Allow: /``) and
   the Hetzner terms (https://www.hetzner.com/legal/terms-and-conditions/)
   contain no clause against automated access. Three GETs per run.

Prices are converted EUR -> USD with scripts.utils.currency_converter.
Headline price = cheapest location; ``regionPricing`` holds every location.

Usage:
    python scripts/fetch_hetzner_cloud.py [--output PATH]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.currency_converter import convert_currency
from scripts.utils.http_client import HOURS_PER_MONTH, USER_AGENT, get_json, make_session, redact

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("fetch_hetzner_cloud")

PROVIDER = "hetzner"
TOKEN_ENV = "HCLOUD_TOKEN"
API_BASE = "https://api.hetzner.cloud/v1"
PER_PAGE = 50  # documented maximum
PRICING_PAGES = {
    "cost-optimized": "https://www.hetzner.com/cloud/cost-optimized/",
    "regular-performance": "https://www.hetzner.com/cloud/regular-performance/",
    "general-purpose": "https://www.hetzner.com/cloud/general-purpose/",
}
# Plan tables on the general-purpose page are dedicated vCPU (CCX); the others shared.
PAGE_CPU_TYPE = {"cost-optimized": "shared", "regular-performance": "shared", "general-purpose": "dedicated"}
MIN_PLANS_API = 15
MIN_PLANS_PAGE = 15

# Fallback location metadata for the HTML path (and for API locations the
# /locations call does not return). Names match the API's location names.
KNOWN_LOCATIONS: Dict[str, Dict[str, str]] = {
    "fsn1": {"city": "Falkenstein", "country": "Germany", "countryCode": "DE", "region": "eu-central"},
    "nbg1": {"city": "Nuremberg", "country": "Germany", "countryCode": "DE", "region": "eu-central"},
    "hel1": {"city": "Helsinki", "country": "Finland", "countryCode": "FI", "region": "eu-central"},
    "ash": {"city": "Ashburn, VA", "country": "United States", "countryCode": "US", "region": "us-east"},
    "hil": {"city": "Hillsboro, OR", "country": "United States", "countryCode": "US", "region": "us-west"},
    "sin": {"city": "Singapore", "country": "Singapore", "countryCode": "SG", "region": "ap-southeast"},
}
_COUNTRY_NAMES = {"DE": "Germany", "FI": "Finland", "US": "United States", "SG": "Singapore"}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _eur_to_usd_rate() -> float:
    rate = float(convert_currency(1.0, "EUR"))
    if not 0.5 < rate < 2.0:
        raise RuntimeError(f"Implausible EUR->USD rate {rate}")
    return rate


def _family(name: str, cpu_type: str) -> str:
    """'cx23' + shared -> 'cx-shared'; 'ccx13' + dedicated -> 'ccx-dedicated'."""
    prefix = re.match(r"[a-z]+", name.lower())
    return f"{prefix.group(0) if prefix else name.lower()}-{cpu_type}"


def _location_details(codes: List[str], lookup: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for code in codes:
        meta = lookup.get(code) or KNOWN_LOCATIONS.get(code) or {}
        out.append({
            "code": code,
            "city": meta.get("city", code),
            "country": meta.get("country", "Unknown"),
            "countryCode": meta.get("countryCode", ""),
            "region": meta.get("region", code),
        })
    return out


def _build_record(
    *,
    name: str,
    cpu_type: str,
    arch: str,
    vcpu: int,
    memory_gib: float,
    disk_gb: float,
    loc_prices_eur: Dict[str, Tuple[float, float]],
    rate: float,
    location_lookup: Dict[str, Dict[str, Any]],
    source: str,
    data_source: str,
    fetched_at: str,
    description: str,
) -> Dict[str, Any]:
    """loc_prices_eur: {location: (hourly_eur, monthly_eur)}; headline = cheapest location."""
    cheapest = min(loc_prices_eur, key=lambda loc: (loc_prices_eur[loc][0], loc))
    hourly_eur, monthly_eur = loc_prices_eur[cheapest]
    regions = sorted(loc_prices_eur)
    return {
        "provider": PROVIDER,
        "type": "cloud-server",
        "instanceType": name.lower(),
        "family": _family(name, cpu_type),
        "architecture": arch,
        "vCPU": int(vcpu),
        "memoryGiB": float(memory_gib),
        "diskSizeGB": disk_gb,
        "priceUSD_hourly": round(hourly_eur * rate, 6),
        "priceUSD_monthly": round(monthly_eur * rate, 2),
        "originalPrice": {"hourly": hourly_eur, "monthly": monthly_eur, "currency": "EUR"},
        "regions": regions,
        "regionPricing": {loc: round(loc_prices_eur[loc][0] * rate, 6) for loc in regions},
        "locationDetails": _location_details(regions, location_lookup),
        "commitments": [],
        "source": source,
        "dataSource": data_source,
        "description": description,
        "lastUpdated": fetched_at,
        "operatingSystem": "Linux",
        "tenancy": "dedicated" if cpu_type == "dedicated" else "shared",
    }


def _check_plausible(rec: Dict[str, Any]) -> Optional[str]:
    """Return a reason string if the record looks wrong, else None."""
    if not 0 < rec["vCPU"] <= 512:
        return f"vCPU {rec['vCPU']}"
    if not 0 < rec["memoryGiB"] <= 4096:
        return f"memoryGiB {rec['memoryGiB']}"
    if not 0.0005 <= rec["priceUSD_hourly"] <= 50:
        return f"hourly {rec['priceUSD_hourly']}"
    # Hetzner bills hourly up to a monthly cap, so monthly sits between
    # ~500 and ~HOURS_PER_MONTH hours' worth of the hourly rate.
    ratio = rec["priceUSD_monthly"] / rec["priceUSD_hourly"]
    if not 400 <= ratio <= HOURS_PER_MONTH + 10:
        return f"monthly/hourly ratio {ratio:.0f}"
    if rec["architecture"] not in ("x86_64", "arm64"):
        return f"architecture {rec['architecture']}"
    return None


# ---------------------------------------------------------------------------
# API path
# ---------------------------------------------------------------------------

def _api_list(session: requests.Session, path: str, key: str) -> List[Dict[str, Any]]:
    """Fetch every page of a Hetzner list endpoint (meta.pagination.next_page)."""
    items: List[Dict[str, Any]] = []
    page: Optional[int] = 1
    seen = set()
    while page and page not in seen:
        seen.add(page)
        data = get_json(session, f"{API_BASE}{path}", {"page": page, "per_page": PER_PAGE})
        if not isinstance(data, dict) or key not in data:
            raise RuntimeError(f"Hetzner API {path}: unexpected response (no '{key}')")
        items.extend(data[key])
        page = ((data.get("meta") or {}).get("pagination") or {}).get("next_page")
    return items


def _api_record(st: Dict[str, Any], rate: float, lookup: Dict[str, Dict[str, Any]], fetched_at: str) -> Optional[Dict[str, Any]]:
    if st.get("deprecation") or st.get("deprecated"):
        return None
    deprecated_locs = {
        loc.get("name") for loc in st.get("locations") or [] if loc.get("deprecation")
    }
    prices: Dict[str, Tuple[float, float]] = {}
    for p in st.get("prices") or []:
        loc = p.get("location")
        if not loc or loc in deprecated_locs:
            continue
        hourly = float((p.get("price_hourly") or {}).get("net") or 0)
        monthly = float((p.get("price_monthly") or {}).get("net") or 0)
        if hourly > 0:
            prices[loc] = (hourly, monthly if monthly > 0 else hourly * HOURS_PER_MONTH)
    if not prices:
        return None
    cpu_type = st.get("cpu_type") or "shared"
    arch = "arm64" if st.get("architecture") == "arm" else "x86_64"
    name = st["name"]
    desc = f"Hetzner {name.upper()} — {st.get('cores')} {cpu_type} vCPU, {st.get('memory'):g} GB RAM, {st.get('disk')} GB disk"
    return _build_record(
        name=name, cpu_type=cpu_type, arch=arch, vcpu=int(st.get("cores") or 0),
        memory_gib=float(st.get("memory") or 0), disk_gb=st.get("disk") or 0,
        loc_prices_eur=prices, rate=rate, location_lookup=lookup,
        source="hetzner_cloud_api", data_source="api", fetched_at=fetched_at, description=desc,
    )


def _fetch_api(token: str) -> List[Dict[str, Any]]:
    session = make_session()
    session.headers["Authorization"] = f"Bearer {token}"
    try:
        locations = _api_list(session, "/locations", "locations")
        server_types = _api_list(session, "/server_types", "server_types")
    except requests.RequestException as exc:
        raise RuntimeError(f"Hetzner API request failed: {redact(exc)}") from None
    lookup = {}
    for loc in locations:
        cc = (loc.get("country") or "").upper()
        lookup[loc["name"]] = {
            "city": loc.get("city") or loc["name"],
            "country": _COUNTRY_NAMES.get(cc, cc or "Unknown"),
            "countryCode": cc,
            "region": loc.get("network_zone") or loc["name"],
        }
    rate = _eur_to_usd_rate()
    fetched_at = datetime.now(timezone.utc).isoformat()
    records = []
    for st in server_types:
        rec = _api_record(st, rate, lookup, fetched_at)
        if rec is None:
            continue
        reason = _check_plausible(rec)
        if reason:
            logger.warning(f"Dropping implausible API record {rec['instanceType']}: {reason}")
            continue
        records.append(rec)
    logger.info(f"Hetzner API: {len(server_types)} server types -> {len(records)} records")
    if len(records) < MIN_PLANS_API:
        raise RuntimeError(f"Hetzner API returned too few plans ({len(records)} < {MIN_PLANS_API})")
    return records


# ---------------------------------------------------------------------------
# Pricing-page path
# ---------------------------------------------------------------------------

_EUR_RE = re.compile(r"€\s*([\d,]+(?:\.\d+)?)\s+per\s+(month|hour)")


def _parse_eur(text: str, unit: str) -> float:
    m = _EUR_RE.search(text or "")
    if not m or m.group(2) != unit:
        raise RuntimeError(f"Hetzner page: cannot parse {unit} price from {text!r}")
    return float(m.group(1).replace(",", ""))


def _first_int(text: str) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)", text or "")
    if not m:
        raise RuntimeError(f"Hetzner page: no number in {text!r}")
    return float(m.group(1))


def parse_pricing_page(html: str, page_key: str) -> List[Dict[str, Any]]:
    """Parse one plan page into raw rows (EUR). Raises if the layout changed."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select("div.cloud-matrix-product")
    if not rows:
        raise RuntimeError(f"Hetzner page {page_key}: no plan rows (div.cloud-matrix-product) — layout changed?")
    out = []
    for row in rows:
        def cell(cls: str) -> str:
            el = row.select_one(f".cell.{cls}")
            if el is None:
                raise RuntimeError(f"Hetzner page {page_key}: row without .{cls}")
            return " ".join(el.get_text(" ", strip=True).split())

        name = cell("name-cell")
        cpu_text = cell("cpu-cell")
        month_el = row.select_one(".month-price-cell .visually-hidden")
        hour_el = row.select_one(".hour-price-cell .visually-hidden")
        if month_el is None or hour_el is None or not re.fullmatch(r"[A-Za-z]+\d+", name):
            raise RuntimeError(f"Hetzner page {page_key}: malformed row {name!r}")
        from_monthly = _parse_eur(month_el.get_text(), "month")
        from_hourly = _parse_eur(hour_el.get_text(), "hour")
        # Per-location monthly prices live in the expandable details box.
        loc_monthly: Dict[str, float] = {}
        for pc in row.select(".product-details-container ho-price-container[location]"):
            text = pc.get_text(" ", strip=True)
            if "per month" not in text or pc.get("location") in (None, "", "ALL"):
                continue  # traffic / IP add-on prices
            price = _parse_eur(text, "month")
            for loc in pc["location"].split(","):
                loc = loc.strip().lower()
                if loc:
                    loc_monthly[loc] = price
        if not loc_monthly:
            raise RuntimeError(f"Hetzner page {page_key}: no per-location prices for {name}")
        out.append({
            "name": name.lower(),
            "vcpu": int(_first_int(cpu_text)),
            "arm": "ampere" in cpu_text.lower(),
            "cpu_text": cpu_text,
            "memory_gb": _first_int(cell("ram-cell")),
            "disk_gb": _first_int(cell("drive-cell")),
            "from_monthly": from_monthly,
            "from_hourly": from_hourly,
            "loc_monthly": loc_monthly,
            "page": page_key,
        })
    return out


def _page_record(row: Dict[str, Any], rate: float, fetched_at: str) -> Dict[str, Any]:
    if abs(min(row["loc_monthly"].values()) - row["from_monthly"]) > 0.011:
        raise RuntimeError(
            f"Hetzner page: {row['name']} 'from' price {row['from_monthly']} is not the cheapest location price"
        )
    # The page states an hourly rate only for the cheapest location. Hetzner's
    # hourly rate is a fixed fraction of the monthly cap, so other locations'
    # hourly rate = headline hourly x (location monthly / headline monthly).
    factor = row["from_hourly"] / row["from_monthly"]
    prices = {loc: (round(m * factor, 4), m) for loc, m in row["loc_monthly"].items()}
    cheapest = min(prices, key=lambda loc: (prices[loc][1], loc))
    prices[cheapest] = (row["from_hourly"], row["from_monthly"])  # exact page values
    cpu_type = PAGE_CPU_TYPE[row["page"]]
    desc = (f"Hetzner {row['name'].upper()} — {row['vcpu']} {cpu_type} vCPU ({row['cpu_text'].split(' ', 1)[-1]}), "
            f"{row['memory_gb']:g} GB RAM, {row['disk_gb']:g} GB disk")
    return _build_record(
        name=row["name"], cpu_type=cpu_type, arch="arm64" if row["arm"] else "x86_64",
        vcpu=row["vcpu"], memory_gib=row["memory_gb"], disk_gb=row["disk_gb"],
        loc_prices_eur=prices, rate=rate, location_lookup={},
        source=PRICING_PAGES[row["page"]], data_source="pricing-page", fetched_at=fetched_at, description=desc,
    )


def _fetch_pages() -> List[Dict[str, Any]]:
    session = make_session(USER_AGENT)
    session.headers["Accept"] = "text/html"
    rows: List[Dict[str, Any]] = []
    for key, url in PRICING_PAGES.items():
        try:
            r = session.get(url, timeout=60)
            r.raise_for_status()
        except requests.RequestException as exc:
            raise RuntimeError(f"Hetzner pricing page {key} failed: {redact(exc)}") from None
        rows.extend(parse_pricing_page(r.text, key))
    return build_page_records(rows)


def build_page_records(rows: List[Dict[str, Any]], fetched_at: Optional[str] = None) -> List[Dict[str, Any]]:
    rate = _eur_to_usd_rate()
    fetched_at = fetched_at or datetime.now(timezone.utc).isoformat()
    by_name: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        rec = _page_record(row, rate, fetched_at)
        reason = _check_plausible(rec)
        if reason:
            raise RuntimeError(f"Hetzner page: implausible values for {rec['instanceType']}: {reason}")
        by_name[rec["instanceType"]] = rec
    records = list(by_name.values())
    logger.info(f"Hetzner pricing pages: {len(records)} plans")
    if len(records) < MIN_PLANS_PAGE:
        raise RuntimeError(f"Hetzner pricing pages: too few plans ({len(records)} < {MIN_PLANS_PAGE})")
    return records


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def fetch_hetzner_cloud_data() -> List[Dict[str, Any]]:
    """Orchestrator entry point: API when HCLOUD_TOKEN is set, else the public pricing pages."""
    token = os.environ.get(TOKEN_ENV, "").strip()
    if token:
        logger.info("Hetzner: using the Cloud API (HCLOUD_TOKEN set)")
        return _fetch_api(token)
    logger.info("Hetzner: HCLOUD_TOKEN not set — using the public pricing pages")
    return _fetch_pages()


fetch_hetzner_data = fetch_hetzner_cloud_data


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Hetzner Cloud pricing fetcher (CloudPriceFinder v3)")
    parser.add_argument("--output", default="data/providers/hetzner.raw.json",
                        help="Output JSON file path (default: data/providers/hetzner.raw.json)")
    args = parser.parse_args(argv)
    try:
        records = fetch_hetzner_cloud_data()
    except RuntimeError as exc:
        logger.error(str(exc))
        return 1
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info(f"Wrote {len(records)} instances to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

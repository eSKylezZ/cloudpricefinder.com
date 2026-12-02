#!/usr/bin/env python3
"""
UpCloud fetcher for CloudPriceFinder v3.

Official API only — HTTP Basic auth with an API (sub)account:
UPCLOUD_USERNAME / UPCLOUD_PASSWORD.
    GET https://api.upcloud.com/1.3/plan    (https://developers.upcloud.com/1.3/7-plans/)
    GET https://api.upcloud.com/1.3/price   (https://developers.upcloud.com/1.3/4-pricing/)
    GET https://api.upcloud.com/1.3/zone    (https://developers.upcloud.com/1.3/5-zones/)
    GET https://api.upcloud.com/1.3/account/details/{username}  (account currency,
        https://developers.upcloud.com/1.3/3-accounts/)

Price units: /1.3/price returns, per zone, ``server_plan_<NAME>`` entries with
``amount`` (units) and ``price`` "in the currency used by the account". The
docs do not name the unit; the documented example (server_plan_1xCPU-2GB:
2.2321) only matches the published EUR 15/month plan as **cents per hour**
(2.2321 c x 672 h = EUR 15.00), so price / amount / 100 = currency per hour.
UpCloud bills by the hour up to 28 days (672 h) per month (stated on
https://upcloud.com/pricing/), so monthly = hourly x 672.
The account currency (EUR/GBP/USD/SGD) is read from account details and
converted to USD. Headline price = cheapest public zone; regionPricing has all.

No pricing-page fallback: UpCloud's Terms of Service
(https://upcloud.com/terms-of-service/, s.14.1 (iii)) prohibit using "any data
mining, robots, scraping, or similar data gathering or extraction methods".

Usage:
    python scripts/fetch_upcloud.py [--output PATH]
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
from typing import Any, Dict, List, Optional

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.currency_converter import convert_currency
from scripts.utils.http_client import get_json, make_session, redact

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("fetch_upcloud")

PROVIDER = "upcloud"
USER_ENV = "UPCLOUD_USERNAME"
PASS_ENV = "UPCLOUD_PASSWORD"
API_BASE = "https://api.upcloud.com/1.3"
BILLING_HOURS_PER_MONTH = 672  # UpCloud caps monthly billing at 28 days
MIN_PLANS = 20

_FAMILY_PREFIX = {
    "DEV": "developer", "HICPU": "high-cpu", "HIMEM": "high-memory", "GPU": "gpu",
    "CLOUDNATIVE": "cloud-native", "STARTER": "starter",
}
_COUNTRY = {
    "fi": ("Finland", "FI"), "de": ("Germany", "DE"), "nl": ("Netherlands", "NL"), "uk": ("United Kingdom", "GB"),
    "us": ("United States", "US"), "sg": ("Singapore", "SG"), "es": ("Spain", "ES"), "pl": ("Poland", "PL"),
    "se": ("Sweden", "SE"), "au": ("Australia", "AU"), "dk": ("Denmark", "DK"), "no": ("Norway", "NO"),
}
_GPU_MEMORY_GIB = {"NVIDIA L40S": 48, "NVIDIA L4": 24, "NVIDIA H100": 80, "NVIDIA A100": 80, "NVIDIA H200": 141}


def _family(name: str) -> str:
    prefix = name.split("-", 1)[0].upper()
    if prefix in _FAMILY_PREFIX:
        return _FAMILY_PREFIX[prefix]
    return "general-purpose" if re.match(r"\d+xCPU", name) else name.split("-", 1)[0].lower()


def _zone_details(zone_id: str, zones: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    z = zones.get(zone_id, {})
    country, cc = _COUNTRY.get(zone_id.split("-", 1)[0], ("Unknown", ""))
    city = re.sub(r"\s*#\d+$", "", z.get("description") or zone_id)
    return {"code": zone_id, "city": city, "country": country, "countryCode": cc, "region": zone_id}


def build_records(
    plans: List[Dict[str, Any]],
    price_zones: List[Dict[str, Any]],
    zones: Dict[str, Dict[str, Any]],
    rate_to_usd: float,
    currency: str,
    fetched_at: str,
) -> List[Dict[str, Any]]:
    """Join /plan, /price and /zone responses into CloudInstance records."""
    public = {zid for zid, z in zones.items() if z.get("public", "yes") == "yes"}
    records = []
    for plan in plans:
        name = plan.get("name")
        if not name:
            continue
        key = f"server_plan_{name}"
        hourly_by_zone: Dict[str, float] = {}
        for pz in price_zones:
            zid = pz.get("name")
            entry = pz.get(key)
            if not zid or zid not in public or not entry:
                continue
            amount = float(entry.get("amount") or 1)
            cents = float(entry.get("price") or 0)
            if cents > 0:
                hourly_by_zone[zid] = cents / amount / 100.0  # cents/hour -> currency/hour
        vcpu = int(plan.get("core_number") or 0)
        mem_gib = float(plan.get("memory_amount") or 0) / 1024  # memory_amount is MB
        if not hourly_by_zone or vcpu <= 0 or mem_gib <= 0:
            continue
        cheapest = min(hourly_by_zone, key=lambda z: (hourly_by_zone[z], z))
        hourly = hourly_by_zone[cheapest]
        regions = sorted(hourly_by_zone)
        family = _family(name)
        rec: Dict[str, Any] = {
            "provider": PROVIDER,
            "type": "cloud-server",
            "instanceType": name,
            "family": family,
            "architecture": "x86_64",
            "vCPU": vcpu,
            "memoryGiB": mem_gib,
            "diskSizeGB": plan.get("storage_size") or 0,
            "priceUSD_hourly": round(hourly * rate_to_usd, 6),
            "priceUSD_monthly": round(hourly * BILLING_HOURS_PER_MONTH * rate_to_usd, 2),
            "originalPrice": {"hourly": round(hourly, 6), "monthly": round(hourly * BILLING_HOURS_PER_MONTH, 2),
                              "currency": currency},
            "regions": regions,
            "regionPricing": {z: round(hourly_by_zone[z] * rate_to_usd, 6) for z in regions},
            "locationDetails": [_zone_details(z, zones) for z in regions],
            "commitments": [],
            "source": "upcloud_api",
            "dataSource": "api",
            "description": f"UpCloud {name} — {vcpu} vCPU, {mem_gib:g} GiB RAM, "
                           f"{plan.get('storage_size') or 0} GB {plan.get('storage_tier') or ''} storage".rstrip(),
            "lastUpdated": fetched_at,
            "operatingSystem": "Linux",
            "tenancy": "shared",
        }
        if plan.get("gpu_amount"):
            gpu_type = plan.get("gpu_model") or "GPU"
            count = int(plan["gpu_amount"])
            rec["gpu"] = {"count": count, "type": gpu_type, "memoryGiB": _GPU_MEMORY_GIB.get(gpu_type, 0) * count}
        records.append(rec)
    return records


def _plausible(rec: Dict[str, Any]) -> bool:
    return 0 < rec["vCPU"] <= 512 and 0 < rec["memoryGiB"] <= 8192 and 0.0005 <= rec["priceUSD_hourly"] <= 200


def fetch_upcloud_data() -> List[Dict[str, Any]]:
    """Orchestrator entry point. Raises RuntimeError when credentials are missing or data looks wrong."""
    user = os.environ.get(USER_ENV, "").strip()
    password = os.environ.get(PASS_ENV, "").strip()
    if not user or not password:
        raise RuntimeError(f"UpCloud token not set ({USER_ENV} / {PASS_ENV})")
    session = make_session()
    session.auth = (user, password)
    try:
        plans = get_json(session, f"{API_BASE}/plan")["plans"]["plan"]
        price_zones = get_json(session, f"{API_BASE}/price")["prices"]["zone"]
        zones = {z["id"]: z for z in get_json(session, f"{API_BASE}/zone")["zones"]["zone"]}
    except requests.RequestException as exc:
        raise RuntimeError(f"UpCloud API request failed: {redact(exc)}") from None
    except (KeyError, TypeError) as exc:
        raise RuntimeError(f"UpCloud API: unexpected response structure ({exc!r})") from None

    currency = os.environ.get("UPCLOUD_CURRENCY", "").strip().upper()
    if not currency:
        try:
            details = get_json(session, f"{API_BASE}/account/details/{user}")
            currency = str(details["account"]["currency"]).upper()
        except (requests.RequestException, KeyError, TypeError) as exc:
            currency = "EUR"
            logger.warning(f"UpCloud: could not read account currency ({type(exc).__name__}); assuming EUR")
    rate = 1.0 if currency == "USD" else float(convert_currency(1.0, currency))
    if not 0.3 < rate < 3.0:
        raise RuntimeError(f"Implausible {currency}->USD rate {rate}")

    fetched_at = datetime.now(timezone.utc).isoformat()
    records = [r for r in build_records(plans, price_zones, zones, rate, currency, fetched_at) if _plausible(r)]
    logger.info(f"UpCloud: {len(plans)} plans, {len(price_zones)} priced zones -> {len(records)} records")
    if len(records) < MIN_PLANS:
        raise RuntimeError(f"UpCloud API returned too few plans ({len(records)} < {MIN_PLANS})")
    return records


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="UpCloud pricing fetcher (CloudPriceFinder v3)")
    parser.add_argument("--output", default="data/providers/upcloud.raw.json",
                        help="Output JSON file path (default: data/providers/upcloud.raw.json)")
    args = parser.parse_args(argv)
    try:
        records = fetch_upcloud_data()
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

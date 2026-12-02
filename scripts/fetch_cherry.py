#!/usr/bin/env python3
"""
Cherry Servers Fetcher for CloudPriceFinder v3.

Uses the public Cherry Servers API:
    https://api.cherryservers.com/v1/plans

The API reference documents this operation ("Retrieve plans") as usable
"without Bearer token", so no credentials are needed.

Pricing notes:
    - Prices are EUR excluding VAT ("taxed": false) and converted to USD with
      scripts.utils.currency_converter. The EUR figures are kept in
      ``originalPrice``.
    - Plans publish both an hourly rate and a monthly price; the monthly price is
      often well below hourly * 730 (e.g. B2 VPS), so both are taken as published.
    - Quarterly/semi-annual/annual prepay prices and spot prices are ignored
      (commitments stay empty; spot is out of scope).
    - Prices do not vary by region.

Usage:
    python scripts/fetch_cherry.py [--output PATH]
"""

from __future__ import annotations

import argparse
import json
import logging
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
from scripts.utils.http_client import HOURS_PER_MONTH, get_json, make_session, redact

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fetch_cherry")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROVIDER = "cherry"
CHERRY_PLANS_URL = "https://api.cherryservers.com/v1/plans"
# ~82 plans at the time of writing.
MIN_PLANS = 30

BARE_METAL_TYPES = {"baremetal", "bare-metal", "dedicated"}
FAMILY_MAP: Dict[str, str] = {"baremetal": "bare-metal", "bare-metal": "bare-metal"}

COUNTRY_NAMES: Dict[str, str] = {
    "LT": "Lithuania", "NL": "Netherlands", "US": "United States", "SG": "Singapore",
    "SE": "Sweden", "DE": "Germany", "JP": "Japan", "GB": "United Kingdom", "FR": "France",
}

_ARM_RE = re.compile(r"ampere|arm64|aarch64|graviton|neoverse", re.I)

# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _price(plan: Dict[str, Any], unit: str) -> Optional[float]:
    """Return the EUR price for a billing unit ('Hourly', 'Monthly'), if published."""
    for p in plan.get("pricing") or []:
        if str(p.get("unit", "")).lower() == unit.lower():
            if str(p.get("currency", "EUR")).upper() != "EUR":
                logger.warning(f"Unexpected currency {p.get('currency')} for {plan.get('slug')}")
                return None
            try:
                v = float(p.get("price") or 0)
            except (TypeError, ValueError):
                return None
            return v if v > 0 else None
    return None


def plan_kind(plan: Dict[str, Any]) -> str:
    """'dedicated-server' for bare metal, 'cloud-server' for VPS/VDS."""
    return "dedicated-server" if str(plan.get("type", "")).lower() in BARE_METAL_TYPES else "cloud-server"


def plan_architecture(plan: Dict[str, Any]) -> str:
    cpu_name = str(((plan.get("specs") or {}).get("cpus") or {}).get("name") or "")
    haystack = f"{plan.get('type', '')} {plan.get('slug', '')} {cpu_name}"
    return "arm64" if (str(plan.get("type", "")).lower().startswith("arm") or _ARM_RE.search(haystack)) else "x86_64"


def _disk_gb(specs: Dict[str, Any]) -> float:
    total = 0.0
    for s in specs.get("storage") or []:
        size = float(s.get("size") or 0)
        unit = str(s.get("unit") or "GB").upper()
        if unit == "TB":
            size *= 1000
        total += size * int(s.get("count") or 1)
    return total


def parse_gpu(specs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Best-effort GPU parsing. No GPU plans are listed today; the shape mirrors
    the other spec blocks ({count, name, memory?})."""
    g = specs.get("gpus")
    if not isinstance(g, dict):
        return None
    count = int(g.get("count") or 0)
    name = str(g.get("name") or g.get("model") or "").strip()
    if count <= 0 or not name:
        return None
    # Names like "2x NVIDIA A40" or "NVIDIA A40 48GB"
    name = re.sub(r"^\d+\s*x\s*", "", name, flags=re.I)
    mem = 0.0
    m = re.search(r"(\d+)\s*GB", name, re.I)
    if m:
        mem = float(m.group(1)) * count
        name = name[: m.start()].strip()
    elif isinstance(g.get("memory"), (int, float)):
        mem = float(g["memory"]) * count
    return {"count": count, "type": name, "memoryGiB": mem}


def _location(region: Dict[str, Any]) -> Dict[str, Any]:
    cc = str(region.get("region_iso_2") or "").upper()
    loc = str(region.get("location") or region.get("name") or "")
    city = loc.split(",", 1)[1].strip() if "," in loc else loc
    return {
        "code": region["slug"],
        "city": city or region["slug"],
        "country": COUNTRY_NAMES.get(cc, cc or "Unknown"),
        "countryCode": cc,
        "region": region["slug"],
    }


def build_instance(plan: Dict[str, Any], fetched_at: str) -> Optional[Dict[str, Any]]:
    slug = plan.get("slug") or plan.get("name")
    specs = plan.get("specs") or {}
    cpus = specs.get("cpus") or {}
    vcpu = int(cpus.get("threads") or cpus.get("cores") or 0)
    memory = specs.get("memory") or {}
    memory_gib = float(memory.get("total") or 0)
    hourly_eur = _price(plan, "Hourly")
    monthly_eur = _price(plan, "Monthly")
    regions = [r for r in (plan.get("available_regions") or []) if r.get("slug")]
    if not slug or vcpu <= 0 or memory_gib <= 0 or not regions or not (hourly_eur or monthly_eur):
        return None
    if hourly_eur is None:
        hourly_eur = monthly_eur / HOURS_PER_MONTH  # type: ignore[operator]
    if monthly_eur is None:
        monthly_eur = hourly_eur * HOURS_PER_MONTH

    kind = plan_kind(plan)
    ptype = str(plan.get("type") or "unknown").lower()
    disk = _disk_gb(specs)
    desc = [f"Cherry Servers {plan.get('title') or slug}"]
    desc.append(f"{vcpu} {'threads' if kind == 'dedicated-server' else 'vCPU'}")
    if cpus.get("name") and kind == "dedicated-server":
        desc.append(str(cpus["name"]))
    desc.append(f"{memory_gib:g} GiB RAM")
    if disk:
        desc.append(f"{disk:g} GB disk")

    inst: Dict[str, Any] = {
        "provider": PROVIDER,
        "type": kind,
        "instanceType": slug,
        "family": FAMILY_MAP.get(ptype, ptype),
        "architecture": plan_architecture(plan),
        "vCPU": vcpu,
        "memoryGiB": memory_gib,
        "diskSizeGB": disk,
        "priceUSD_hourly": round(convert_currency(hourly_eur, "EUR"), 6),
        "priceUSD_monthly": round(convert_currency(monthly_eur, "EUR"), 4),
        "originalPrice": {"hourly": hourly_eur, "monthly": monthly_eur, "currency": "EUR"},
        "regions": [r["slug"] for r in regions],
        "locationDetails": [_location(r) for r in regions],
        "commitments": [],
        "source": "cherry_public_api",
        "description": " — ".join(desc),
        "lastUpdated": fetched_at,
        "operatingSystem": "Linux",
        "tenancy": "dedicated" if kind == "dedicated-server" else "shared",
    }
    gpu = parse_gpu(specs)
    if gpu:
        inst["gpu"] = gpu
    return inst


def build_instances(plans: List[Dict[str, Any]], fetched_at: str) -> List[Dict[str, Any]]:
    out = []
    for p in plans:
        inst = build_instance(p, fetched_at)
        if inst and inst["priceUSD_hourly"] > 0:
            out.append(inst)
        else:
            logger.debug(f"Skipping Cherry plan {p.get('slug')}")
    return out


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def fetch_cherry_data() -> List[Dict[str, Any]]:
    """Fetch Cherry Servers plans. Raises RuntimeError on HTTP failure or too few plans."""
    session = make_session()
    try:
        plans = get_json(session, CHERRY_PLANS_URL)
    except requests.RequestException as exc:
        raise RuntimeError(f"Cherry Servers API request failed: {redact(exc)}") from None
    if not isinstance(plans, list):
        raise RuntimeError("Unexpected Cherry Servers /plans response (not a list)")
    fetched_at = datetime.now(timezone.utc).isoformat()
    instances = build_instances(plans, fetched_at)
    logger.info(f"Built {len(instances)} Cherry Servers instances from {len(plans)} plans")
    if len(instances) < MIN_PLANS:
        raise RuntimeError(f"Too few Cherry Servers plans parsed ({len(instances)} < {MIN_PLANS})")
    return instances


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Cherry Servers pricing fetcher (CloudPriceFinder v3)")
    parser.add_argument(
        "--output",
        default=f"data/providers/{PROVIDER}.raw.json",
        help=f"Output JSON file path (default: data/providers/{PROVIDER}.raw.json)",
    )
    args = parser.parse_args(argv)
    try:
        instances = fetch_cherry_data()
    except RuntimeError as exc:
        logger.error(str(exc))
        return 1
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(instances, f, indent=2, ensure_ascii=False)
    logger.info(f"Wrote {len(instances)} instances to {out_path}")
    by_family: Dict[str, int] = {}
    for inst in instances:
        by_family[inst["family"]] = by_family.get(inst["family"], 0) + 1
    for k, v in sorted(by_family.items()):
        logger.info(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

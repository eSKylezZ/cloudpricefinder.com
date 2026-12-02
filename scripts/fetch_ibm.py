#!/usr/bin/env python3
"""
IBM Cloud VPC Fetcher for CloudPriceFinder v3.

Uses the public IBM Global Catalog API (no authentication required):
    GET https://globalcatalog.cloud.ibm.com/api/v1/is.instance/plan?_limit=200&_offset=N
        one catalog "plan" per VSI profile (e.g. bx4-2x8, gx3-16x80x1l4)
    GET https://globalcatalog.cloud.ibm.com/api/v1/{plan-id}/pricing/deployment
        the plan's pricing for every deployment (region), paginated with _offset

Pricing model:
    Each deployment lists many metrics: the base instance-hour charge
    (charge_unit_name INSTANCE_HOURS_MULTI_TENANT, metric_id
    part-is.instance-hours-{profile}) plus OS / software add-ons (RHEL, SUSE,
    Windows, MSSQL, RHEL AI GPU hours) and zero-priced dedicated-host and
    reservation placeholders. Only the base instance-hour metric is used, in
    USD for country "USA". The plan-level /pricing endpoint returns 0 for the
    instance-hour metric; real prices only appear per deployment, and they
    differ by region (e.g. us-south is cheaper than br-sao).

Not covered:
    - The aggregate Gen2 plans (gen2-instance, gen2-amd-instance,
      gen2-zvsi-instance, ...) price bx2/cx2/mx2/gx2/bz2 profiles as per-vCPU
      plus per-GB-hour rates and do not list the profiles themselves, so they
      are skipped (as are research-*, *-dedicated-host and plans with no
      deployments).
      Investigated 2026-12-02 and deliberately left out because the prices
      cannot be verified: gen2-instance carries two conflicting price sets.
      Its 42 'pricing_catalog' deployments (effective 2026-12-01) give one
      vCPU rate and one GB rate per region (e.g. us-south 1.7626/63 vCPU-h,
      2.0054/450 GB-h), while its 876 undated 'global_catalog' deployments
      (effective 2023-12-01, qty 1) are unnamed per-profile totals whose
      implied rates differ by family (us-south GB-h: mx2 0.004456, bx2
      0.005675, cx2 0.008444; mx2 vCPU-h 0.02989 vs 0.02798). For bx2-2x8
      in us-south that is 0.0916 vs 0.1014 USD/h, and no official public
      per-profile price list exists to arbitrate. gen2-amd-instance and
      gen2-zvsi-instance contain only (or mostly) the unnamed per-profile
      totals. The profile list itself is not in the catalog (it is in the
      public ibm-cloud-docs/vpc Markdown sources, vsi-profile-details-*.md).
    - Bare metal (is.bare-metal-server).
    - Commitment pricing: IBM reservations are not priced per profile in the
      catalog (the reservation metric is a 0-priced placeholder).

Usage:
    python scripts/fetch_ibm.py [--output PATH]
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.http_client import HOURS_PER_MONTH, get_json, make_session, redact

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fetch_ibm")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CATALOG_BASE = "https://globalcatalog.cloud.ibm.com/api/v1"
PLANS_URL = f"{CATALOG_BASE}/is.instance/plan"
DEPLOYMENT_PRICING_URL = CATALOG_BASE + "/{plan_id}/pricing/deployment"

PAGE_LIMIT = 200          # catalog page size for the plan listing
PRICING_PAGE_LIMIT = 50   # API default page size for /pricing/deployment
MAX_WORKERS = 4           # concurrent pricing requests
MAX_REQUESTS = 600        # hard cap on total HTTP requests per run
MIN_PROFILES = 100        # fewer than this means something broke upstream

BASE_CHARGE_UNIT = "INSTANCE_HOURS_MULTI_TENANT"
PRICE_COUNTRY = "USA"
PRICE_CURRENCY = "USD"

# Headline price region preference (first one the profile is deployed in).
PRIMARY_PRICE_REGIONS = ["us-south", "us-east"]

# Profile names: {prefix}-{vcpu}x{mem}[x{gpus}{gpu}][-suffix]
_PROFILE_RE = re.compile(
    r"^(?P<prefix>[a-z]+\d*[a-z]*)-(?P<vcpu>\d+)x(?P<mem>\d+)"
    r"(?:x(?P<gpus>\d+)(?P<gpu>[a-z][a-z0-9]*))?(?:-(?P<suffix>[a-z0-9-]+))?$"
)
_ZONE_RE = re.compile(r"-\d+$")
_DISK_RE = re.compile(r"(\d+)\s*GB\s+SSD", re.I)

# Category words in the plan display name, e.g. "Gen4 Balanced bx4-2x8".
_FAMILY_WORDS = [
    ("very high memory", "very-high-memory"),
    ("ultra high memory", "ultra-high-memory"),
    ("high frequency", "high-frequency"),
    ("balanced", "balanced"),
    ("compute", "compute"),
    ("memory", "memory"),
    ("gpu", "gpu"),
    ("nano", "nano"),
    ("storage", "storage"),
]
_PREFIX_FAMILY = {"b": "balanced", "c": "compute", "m": "memory", "v": "very-high-memory",
                  "u": "ultra-high-memory", "g": "gpu", "h": "high-frequency", "n": "nano",
                  "o": "storage"}

# GPU code in profile name -> (label, memory per GPU in GiB)
_GPU_MAP: Dict[str, Tuple[str, float]] = {
    "l4": ("NVIDIA L4", 24),
    "l40s": ("NVIDIA L40S", 48),
    "a100p": ("NVIDIA A100 PCIe", 80),
    "a100": ("NVIDIA A100", 80),
    "h100": ("NVIDIA H100", 80),
    "h200": ("NVIDIA H200", 141),
    "v100": ("NVIDIA V100", 16),
    "mi300x": ("AMD MI300X", 192),
    "gaudi3": ("Intel Gaudi 3", 128),
}

# Best-effort location metadata for IBM Cloud VPC regions.
_REGION_INFO: Dict[str, Tuple[str, str, str]] = {
    "us-south": ("Dallas", "US", "North America"),
    "us-east": ("Washington DC", "US", "North America"),
    "ca-tor": ("Toronto", "CA", "North America"),
    "ca-mon": ("Montreal", "CA", "North America"),
    "br-sao": ("Sao Paulo", "BR", "South America"),
    "eu-gb": ("London", "GB", "Europe"),
    "eu-de": ("Frankfurt", "DE", "Europe"),
    "eu-es": ("Madrid", "ES", "Europe"),
    "eu-fr2": ("Paris", "FR", "Europe"),
    "jp-tok": ("Tokyo", "JP", "Asia"),
    "jp-osa": ("Osaka", "JP", "Asia"),
    "au-syd": ("Sydney", "AU", "Oceania"),
    "in-che": ("Chennai", "IN", "Asia"),
    "in-mum": ("Mumbai", "IN", "Asia"),
}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class _Client:
    """Thread-local sessions plus a shared request budget."""

    def __init__(self, max_requests: int = MAX_REQUESTS) -> None:
        self._local = threading.local()
        self._lock = threading.Lock()
        self.max_requests = max_requests
        self.requests = 0

    def get(self, url: str, params: Optional[Dict[str, Any]] = None) -> Any:
        with self._lock:
            if self.requests >= self.max_requests:
                raise RuntimeError(f"IBM request budget exhausted ({self.max_requests})")
            self.requests += 1
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._local.session = make_session()
        return get_json(session, url, params, backoff=2.0)


def _fetch_plans(client: _Client) -> List[Dict[str, Any]]:
    plans: List[Dict[str, Any]] = []
    offset = 0
    while True:
        data = client.get(PLANS_URL, {"_limit": PAGE_LIMIT, "_offset": offset})
        items = data.get("resources") or []
        plans.extend(items)
        count = int(data.get("count") or 0)
        offset += len(items)
        if not items or offset >= count:
            break
    return plans


def _fetch_deployment_pricing(client: _Client, plan_id: str) -> List[Dict[str, Any]]:
    url = DEPLOYMENT_PRICING_URL.format(plan_id=plan_id)
    out: List[Dict[str, Any]] = []
    offset = 0
    while True:
        params = {"_offset": offset, "_limit": PRICING_PAGE_LIMIT} if offset else None
        data = client.get(url, params)
        items = data.get("resources") or []
        out.extend(items)
        count = int(data.get("count") or 0)
        offset += len(items)
        if not items or offset >= count:
            break
    return out


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _is_profile_plan(plan: Dict[str, Any]) -> bool:
    """True for per-profile plans (bx4-2x8), False for aggregates (gen2-instance)."""
    if plan.get("kind") != "plan" or plan.get("disabled") or plan.get("active") is False:
        return False
    return bool(_PROFILE_RE.match(plan.get("name", "")))


def _parse_profile(name: str) -> Optional[Dict[str, Any]]:
    m = _PROFILE_RE.match(name)
    if not m:
        return None
    return {
        "prefix": m["prefix"],
        "vcpu": int(m["vcpu"]),
        "memory": float(m["mem"]),
        "gpu_count": int(m["gpus"]) if m["gpus"] else 0,
        "gpu_code": m["gpu"],
        "suffix": m["suffix"],
    }


def _display_name(plan: Dict[str, Any]) -> str:
    ui = plan.get("overview_ui") or {}
    en = ui.get("en") or next(iter(ui.values()), {}) or {}
    return str(en.get("display_name") or plan.get("name", ""))


def _family(display_name: str, prefix: str) -> str:
    lower = display_name.lower()
    for word, family in _FAMILY_WORDS:
        if word in lower:
            return family
    return _PREFIX_FAMILY.get(prefix[:1], prefix)


def _usd_price(metric: Dict[str, Any]) -> Optional[float]:
    """USD price per unit for country USA (first tier), normalised by charge_unit_quantity."""
    amounts = metric.get("amounts") or []
    chosen = next((a for a in amounts if a.get("country") == PRICE_COUNTRY
                   and a.get("currency") == PRICE_CURRENCY), None)
    if chosen is None:
        chosen = next((a for a in amounts if a.get("currency") == PRICE_CURRENCY), None)
    if chosen is None or not chosen.get("prices"):
        return None
    price = chosen["prices"][0].get("price")
    if not isinstance(price, (int, float)):
        return None
    qty = metric.get("charge_unit_quantity") or 1
    return float(price) / float(qty)


def _base_metric(metrics: List[Dict[str, Any]], profile: str) -> Optional[Dict[str, Any]]:
    """Pick the shared-tenancy instance-hour metric; ignore OS/software/licence add-ons."""
    exact_id = f"part-is.instance-hours-{profile}"
    for m in metrics:
        if m.get("metric_id") == exact_id:
            return m
    for m in metrics:
        if m.get("charge_unit_name") == BASE_CHARGE_UNIT:
            return m
    return None


def _region_prices(profile: str, deployments: List[Dict[str, Any]]) -> Dict[str, float]:
    """Region code -> hourly USD price, from region-level (not zone-level) deployments."""
    prices: Dict[str, Tuple[str, float]] = {}
    for dep in deployments:
        region = dep.get("deployment_region") or ""
        location = dep.get("deployment_location") or ""
        if not region or region == "DEFAULT" or _ZONE_RE.search(location):
            region = _ZONE_RE.sub("", location)
        if not region:
            continue
        metric = _base_metric(dep.get("metrics") or [], profile)
        if metric is None:
            continue
        price = _usd_price(metric)
        if not price or price <= 0:
            continue
        effective = str(dep.get("effective_from") or metric.get("effective_from") or "")
        # Zone entries duplicate their region; prefer the region-level entry,
        # then the most recently effective one.
        is_region_level = location == region
        key = (("1" if is_region_level else "0") + effective)
        if region not in prices or key > prices[region][0]:
            prices[region] = (key, price)
    return {r: round(p, 6) for r, (_, p) in sorted(prices.items())}


def _location_details(regions: List[str]) -> List[Dict[str, Any]]:
    details = []
    for code in regions:
        city, country, continent = _REGION_INFO.get(code, (code, "Unknown", ""))
        details.append({"code": code, "city": city, "country": country,
                        "continent": continent, "region": code})
    return details


def _build_instance(
    plan: Dict[str, Any],
    region_prices: Dict[str, float],
    fetched_at: str,
) -> Optional[Dict[str, Any]]:
    name = plan["name"]
    spec = _parse_profile(name)
    if spec is None or not region_prices or spec["vcpu"] <= 0 or spec["memory"] <= 0:
        return None

    regions = sorted(region_prices)
    headline_region = next((r for r in PRIMARY_PRICE_REGIONS if r in region_prices), None)
    hourly = region_prices[headline_region] if headline_region else min(region_prices.values())
    display = _display_name(plan)
    family = _family(display, spec["prefix"])

    desc = [f"IBM Cloud VPC {name}", f"{spec['vcpu']} vCPU", f"{spec['memory']:g} GiB RAM"]
    disk_match = _DISK_RE.search(display)
    disk_gb = int(disk_match.group(1)) if disk_match else 0
    if disk_gb:
        desc.append(f"{disk_gb} GB instance storage")

    inst: Dict[str, Any] = {
        "provider": "ibm",
        "type": "cloud-server",
        "instanceType": name,
        "family": family,
        "architecture": "x86_64",
        "vCPU": spec["vcpu"],
        "memoryGiB": spec["memory"],
        "priceUSD_hourly": round(hourly, 6),
        "priceUSD_monthly": round(hourly * HOURS_PER_MONTH, 4),
        "regions": regions,
        "locationDetails": _location_details(regions),
        "commitments": [],
        "operatingSystem": "Linux",
        "tenancy": "shared",
        "source": "ibm_global_catalog",
        "description": "",
        "lastUpdated": fetched_at,
    }
    if disk_gb:
        inst["diskSizeGB"] = disk_gb
    if len(set(region_prices.values())) > 1:
        inst["regionPricing"] = dict(region_prices)

    if spec["gpu_count"] and spec["gpu_code"]:
        label, per_gpu = _GPU_MAP.get(spec["gpu_code"], (spec["gpu_code"].upper(), 0))
        inst["gpu"] = {"count": spec["gpu_count"], "type": label,
                       "memoryGiB": per_gpu * spec["gpu_count"]}
        desc.append(f"{spec['gpu_count']}x {label}")

    inst["description"] = " — ".join(desc)
    return inst


# ---------------------------------------------------------------------------
# Main fetcher
# ---------------------------------------------------------------------------

def fetch_ibm_data(client: Optional[_Client] = None) -> List[Dict[str, Any]]:
    """Fetch IBM Cloud VPC profiles. Raises RuntimeError on failure."""
    client = client or _Client()
    try:
        plans = _fetch_plans(client)
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"IBM plan listing failed: {redact(exc)}") from exc

    profile_plans = [p for p in plans if _is_profile_plan(p)]
    skipped = sorted(p.get("name", "?") for p in plans if not _is_profile_plan(p))
    logger.info(f"IBM catalog: {len(plans)} plans, {len(profile_plans)} per-profile; "
                f"skipping {len(skipped)}: {', '.join(skipped)}")
    if len(profile_plans) < MIN_PROFILES:
        raise RuntimeError(f"IBM catalog returned only {len(profile_plans)} profile plans")

    def work(plan: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, float]]:
        deployments = _fetch_deployment_pricing(client, plan["id"])
        return plan, _region_prices(plan["name"], deployments)

    fetched_at = datetime.now(timezone.utc).isoformat()
    instances: List[Dict[str, Any]] = []
    failures = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(work, p) for p in profile_plans]
        for fut in futures:
            try:
                plan, region_prices = fut.result()
            except (requests.RequestException, ValueError, RuntimeError) as exc:
                failures += 1
                logger.warning(f"IBM pricing fetch failed: {redact(exc)}")
                continue
            inst = _build_instance(plan, region_prices, fetched_at)
            if inst is None:
                logger.info(f"Skipping {plan.get('name')}: no priced deployments")
                continue
            instances.append(inst)

    logger.info(f"IBM: built {len(instances)} instances ({failures} pricing failures, "
                f"{client.requests} requests)")
    if len(instances) < MIN_PROFILES:
        raise RuntimeError(f"IBM produced only {len(instances)} priced profiles "
                           f"({failures} pricing failures)")
    instances.sort(key=lambda i: i["instanceType"])
    return instances


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="IBM Cloud VPC pricing fetcher (CloudPriceFinder v3)")
    parser.add_argument(
        "--output",
        default="data/providers/ibm.raw.json",
        help="Output JSON file path (default: data/providers/ibm.raw.json)",
    )
    args = parser.parse_args(argv)

    try:
        instances = fetch_ibm_data()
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

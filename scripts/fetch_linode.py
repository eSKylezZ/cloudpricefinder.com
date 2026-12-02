#!/usr/bin/env python3
"""
Akamai (Linode) Cloud Fetcher for CloudPriceFinder v3.

Uses the public Linode API v4 (no authentication required; Akamai's
reference marks these operations "internet-facing, no permissions required"):
    https://api.linode.com/v4/linode/types
    https://api.linode.com/v4/regions

Pricing notes:
    - ``price`` is the default USD price; ``region_prices`` lists regions that
      charge differently (e.g. Jakarta, Sao Paulo). Those are emitted as
      ``regionPricing`` (hourly USD for every region of the plan).
    - GPU and some newer plans publish no monthly cap (``monthly: null``);
      monthly is then hourly * HOURS_PER_MONTH.
    - The types endpoint does not say which regions offer which plan; region
      lists are derived from each region's ``capabilities`` (GPU Linodes,
      Premium Plans, NETINT Quadra T1U, Linodes).
    - Linode publishes no commitment pricing, so ``commitments`` is empty.

Usage:
    python scripts/fetch_linode.py [--output PATH]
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

from scripts.utils.http_client import HOURS_PER_MONTH, get_json, make_session, redact

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fetch_linode")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROVIDER = "linode"
LINODE_TYPES_URL = "https://api.linode.com/v4/linode/types"
LINODE_REGIONS_URL = "https://api.linode.com/v4/regions"
PAGE_SIZE = 500
# ~75 plans at the time of writing; far fewer means the API response changed.
MIN_PLANS = 30

# Region capability that gates each plan class.
CLASS_CAPABILITY: Dict[str, str] = {
    "gpu": "GPU Linodes",
    "premium": "Premium Plans",
    "accelerated": "NETINT Quadra T1U",
}
DEFAULT_CAPABILITY = "Linodes"

# GPU model by label token -> (display name, VRAM GiB per card).
_GPU_MODELS = [
    (re.compile(r"rtx\s*4000\s*ada|rtx4000a", re.I), "NVIDIA RTX 4000 Ada", 20),
    (re.compile(r"rtx\s*6000\s*ada|rtx6000a", re.I), "NVIDIA RTX 6000 Ada", 48),
    (re.compile(r"rtx\s*6000", re.I), "NVIDIA Quadro RTX 6000", 24),
    (re.compile(r"\bl40s\b", re.I), "NVIDIA L40S", 48),
    (re.compile(r"\bh100\b", re.I), "NVIDIA H100", 80),
    (re.compile(r"\ba100\b", re.I), "NVIDIA A100", 80),
]

COUNTRY_NAMES: Dict[str, str] = {
    "us": "United States", "ca": "Canada", "br": "Brazil", "gb": "United Kingdom",
    "de": "Germany", "fr": "France", "nl": "Netherlands", "se": "Sweden", "es": "Spain",
    "it": "Italy", "in": "India", "jp": "Japan", "sg": "Singapore", "id": "Indonesia",
    "au": "Australia",
}

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _fetch_all_pages(session: requests.Session, url: str) -> List[Dict[str, Any]]:
    """Fetch every page of a page/pages-paginated Linode collection."""
    results: List[Dict[str, Any]] = []
    page = 1
    while True:
        data = get_json(session, url, {"page": page, "page_size": PAGE_SIZE})
        items = data.get("data") or []
        results.extend(items)
        pages = int(data.get("pages") or 1)
        logger.info(f"  {url} page {page}/{pages}: {len(items)} items")
        if page >= pages or not items:
            break
        page += 1
    return results


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_gpu(linode_type: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return {count, type, memoryGiB} for GPU plans, else None."""
    count = int(linode_type.get("gpus") or 0)
    if count <= 0:
        return None
    label = f"{linode_type.get('label', '')} {linode_type.get('id', '')}"
    for pattern, name, vram in _GPU_MODELS:
        if pattern.search(label):
            return {"count": count, "type": name, "memoryGiB": vram * count}
    return {"count": count, "type": "NVIDIA GPU", "memoryGiB": 0}


def _location_details(region: Dict[str, Any]) -> Dict[str, Any]:
    cc = str(region.get("country") or "").lower()
    label = str(region.get("label") or region.get("id") or "")
    city = label.split(",")[0].strip() or region.get("id", "")
    return {
        "code": region["id"],
        "city": city,
        "country": COUNTRY_NAMES.get(cc, cc.upper() or "Unknown"),
        "countryCode": cc.upper(),
        "region": region["id"],
    }


def regions_for_class(plan_class: str, regions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    cap = CLASS_CAPABILITY.get(plan_class, DEFAULT_CAPABILITY)
    return [r for r in regions if cap in (r.get("capabilities") or [])]


def build_instance(
    linode_type: Dict[str, Any],
    regions: List[Dict[str, Any]],
    fetched_at: str,
) -> Optional[Dict[str, Any]]:
    price = linode_type.get("price") or {}
    hourly = float(price.get("hourly") or 0)
    vcpu = int(linode_type.get("vcpus") or 0)
    memory_gib = float(linode_type.get("memory") or 0) / 1024
    if hourly <= 0 or vcpu <= 0 or memory_gib <= 0:
        return None
    monthly = price.get("monthly")
    monthly = float(monthly) if monthly else round(hourly * HOURS_PER_MONTH, 4)

    plan_class = str(linode_type.get("class") or "standard")
    plan_regions = regions_for_class(plan_class, regions)
    region_codes = [r["id"] for r in plan_regions]

    overrides = {
        rp["id"]: float(rp["hourly"])
        for rp in (linode_type.get("region_prices") or [])
        if rp.get("id") and rp.get("hourly")
    }
    region_pricing: Dict[str, float] = {}
    if any(v != hourly for v in overrides.values()):
        region_pricing = {code: overrides.get(code, hourly) for code in region_codes}

    disk_gb = round(float(linode_type.get("disk") or 0) / 1024, 2)
    label = linode_type.get("label") or linode_type["id"]
    desc = [f"Linode {label}", f"{vcpu} vCPU", f"{memory_gib:g} GiB RAM", f"{disk_gb:g} GB disk"]

    inst: Dict[str, Any] = {
        "provider": PROVIDER,
        "type": "cloud-server",
        "instanceType": linode_type["id"],
        "family": plan_class,
        "architecture": "x86_64",
        "vCPU": vcpu,
        "memoryGiB": memory_gib,
        "diskSizeGB": disk_gb,
        "priceUSD_hourly": round(hourly, 6),
        "priceUSD_monthly": round(monthly, 4),
        "regions": region_codes,
        "locationDetails": [_location_details(r) for r in plan_regions],
        "commitments": [],
        "source": "linode_public_api",
        "description": " — ".join(desc),
        "lastUpdated": fetched_at,
        "operatingSystem": "Linux",
        "tenancy": "shared",
    }
    if region_pricing:
        inst["regionPricing"] = region_pricing
    gpu = parse_gpu(linode_type)
    if gpu:
        inst["gpu"] = gpu
    return inst


def _is_valid(inst: Dict[str, Any]) -> bool:
    return (
        bool(inst.get("instanceType"))
        and inst.get("vCPU", 0) > 0
        and inst.get("memoryGiB", 0) > 0
        and inst.get("priceUSD_hourly", 0) > 0
        and bool(inst.get("regions"))
    )


def build_instances(
    types: List[Dict[str, Any]],
    regions: List[Dict[str, Any]],
    fetched_at: str,
) -> List[Dict[str, Any]]:
    # Distributed/edge sites only offer a restricted plan set; keep core sites.
    core = [r for r in regions if r.get("site_type", "core") == "core" and r.get("id")]
    out = []
    for t in types:
        inst = build_instance(t, core, fetched_at)
        if inst and _is_valid(inst):
            out.append(inst)
        else:
            logger.debug(f"Skipping Linode type {t.get('id')}")
    return out


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def fetch_linode_data() -> List[Dict[str, Any]]:
    """Fetch Linode plans. Raises RuntimeError on HTTP failure or too few plans."""
    session = make_session()
    try:
        regions = _fetch_all_pages(session, LINODE_REGIONS_URL)
        types = _fetch_all_pages(session, LINODE_TYPES_URL)
    except requests.RequestException as exc:
        raise RuntimeError(f"Linode API request failed: {redact(exc)}") from None
    fetched_at = datetime.now(timezone.utc).isoformat()
    instances = build_instances(types, regions, fetched_at)
    logger.info(f"Built {len(instances)} Linode instances from {len(types)} types, {len(regions)} regions")
    if len(instances) < MIN_PLANS:
        raise RuntimeError(f"Too few Linode plans parsed ({len(instances)} < {MIN_PLANS})")
    return instances


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Akamai/Linode pricing fetcher (CloudPriceFinder v3)")
    parser.add_argument(
        "--output",
        default=f"data/providers/{PROVIDER}.raw.json",
        help=f"Output JSON file path (default: data/providers/{PROVIDER}.raw.json)",
    )
    args = parser.parse_args(argv)
    try:
        instances = fetch_linode_data()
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

#!/usr/bin/env python3
"""
DigitalOcean Droplet fetcher for CloudPriceFinder v3.

Official API only (DIGITALOCEAN_TOKEN, Bearer auth; a read-only personal
access token is enough):
    GET https://api.digitalocean.com/v2/sizes?per_page=200&page=N
    Docs: https://docs.digitalocean.com/reference/api/digitalocean/#tag/Sizes
    (OpenAPI: https://api-engineering.nyc3.cdn.digitaloceanspaces.com/spec-ci/DigitalOcean-public.v2.yaml)

Each size has ``price_hourly`` / ``price_monthly`` in USD (same in every
region), ``memory`` in MB, ``disk`` in GB, ``regions`` (slugs) and, for GPU
Droplets, ``gpu_info`` {count, model, vram{amount, unit}}.

No pricing-page fallback: DigitalOcean's Acceptable Use Policy
(https://www.digitalocean.com/legal/acceptable-use-policy), which its Terms of
Service (s.5.1) apply to the Websites as well as the Services, prohibits
"Monitoring or crawling of a System that impairs or disrupts the System being
monitored or crawled, or other harvesting or scraping of any content of the
Services." Without a token the fetcher raises and the pipeline keeps the last
published data.

Usage:
    python scripts/fetch_digitalocean.py [--output PATH]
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

from scripts.utils.http_client import HOURS_PER_MONTH, get_json, make_session, redact

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("fetch_digitalocean")

PROVIDER = "digitalocean"
TOKEN_ENV = "DIGITALOCEAN_TOKEN"
SIZES_URL = "https://api.digitalocean.com/v2/sizes"
PER_PAGE = 200  # documented maximum
MAX_PAGES = 50
MIN_PLANS = 40

# Region slug prefix -> location (DigitalOcean's datacenter list).
REGION_META: Dict[str, Dict[str, str]] = {
    "nyc": {"city": "New York", "country": "United States", "countryCode": "US", "region": "us-east"},
    "atl": {"city": "Atlanta", "country": "United States", "countryCode": "US", "region": "us-east"},
    "ric": {"city": "Richmond", "country": "United States", "countryCode": "US", "region": "us-east"},
    "sfo": {"city": "San Francisco", "country": "United States", "countryCode": "US", "region": "us-west"},
    "tor": {"city": "Toronto", "country": "Canada", "countryCode": "CA", "region": "ca-central"},
    "ams": {"city": "Amsterdam", "country": "Netherlands", "countryCode": "NL", "region": "eu-west"},
    "lon": {"city": "London", "country": "United Kingdom", "countryCode": "GB", "region": "eu-west"},
    "fra": {"city": "Frankfurt", "country": "Germany", "countryCode": "DE", "region": "eu-central"},
    "sgp": {"city": "Singapore", "country": "Singapore", "countryCode": "SG", "region": "ap-southeast"},
    "blr": {"city": "Bangalore", "country": "India", "countryCode": "IN", "region": "ap-south"},
    "syd": {"city": "Sydney", "country": "Australia", "countryCode": "AU", "region": "ap-southeast"},
}

# Documented GPU model ids look like "nvidia_h100"; map to display names.
_GPU_NAMES = {
    "nvidia_h100": "NVIDIA H100", "nvidia_h200": "NVIDIA H200", "nvidia_l40s": "NVIDIA L40S",
    "nvidia_rtx_4000_ada": "NVIDIA RTX 4000 Ada", "nvidia_rtx_6000_ada": "NVIDIA RTX 6000 Ada",
    "nvidia_b300": "NVIDIA B300", "amd_mi300x": "AMD MI300X", "amd_mi325x": "AMD MI325X",
}

# description -> (family, tenancy). Basic Droplets share CPUs; the rest are dedicated.
_DESCRIPTION_FAMILY = {
    "basic": ("basic", "shared"),
    "general purpose": ("general-purpose", "dedicated"),
    "cpu-optimized": ("cpu-optimized", "dedicated"),
    "memory-optimized": ("memory-optimized", "dedicated"),
    "storage-optimized": ("storage-optimized", "dedicated"),
}


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "other"


def _gpu_name(model: str) -> str:
    key = (model or "").lower()
    if key in _GPU_NAMES:
        return _GPU_NAMES[key]
    vendor, _, rest = key.partition("_")
    return f"{vendor.upper()} {rest.replace('_', ' ').upper()}".strip() if rest else model


def _parse_gpu(size: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    info = size.get("gpu_info")
    if not info:
        return None
    count = int(info.get("count") or 0) or 1
    vram = info.get("vram") or {}
    amount = float(vram.get("amount") or 0)
    if str(vram.get("unit", "gib")).lower() in ("mib", "mb"):
        amount /= 1024
    # The spec calls vram "the amount of VRAM allocated to the GPU". Slugs like
    # "gpu-h100x8-640gb" encode the total; if amount x count equals that total,
    # amount is per GPU, otherwise treat it as the Droplet total.
    total = amount
    m = re.search(r"x(\d+)-(\d+)gb", size.get("slug", ""))
    if m and amount and int(m.group(1)) == count and abs(amount * count - int(m.group(2))) < 1 and count > 1:
        total = amount * count
    return {"count": count, "type": _gpu_name(info.get("model", "")), "memoryGiB": total}


def _location_details(regions: List[str]) -> List[Dict[str, Any]]:
    out = []
    for slug in regions:
        meta = REGION_META.get(re.sub(r"\d+$", "", slug), {})
        out.append({"code": slug, "city": meta.get("city", slug), "country": meta.get("country", "Unknown"),
                    "countryCode": meta.get("countryCode", ""), "region": meta.get("region", slug)})
    return out


def build_record(size: Dict[str, Any], fetched_at: str) -> Optional[Dict[str, Any]]:
    """Convert one documented ``size`` object into a CloudInstance record (None = skip)."""
    hourly = float(size.get("price_hourly") or 0)
    monthly = float(size.get("price_monthly") or 0)
    vcpu = int(size.get("vcpus") or 0)
    memory_mb = float(size.get("memory") or 0)
    regions = sorted(size.get("regions") or [])
    if size.get("available") is False or not regions or vcpu <= 0 or memory_mb <= 0 or (hourly <= 0 and monthly <= 0):
        return None
    if hourly <= 0:
        hourly = monthly / HOURS_PER_MONTH
    if monthly <= 0:
        monthly = hourly * HOURS_PER_MONTH

    slug = size["slug"]
    description = size.get("description") or ""
    gpu = _parse_gpu(size)
    if gpu:
        family, tenancy = "gpu", "dedicated"
    else:
        family, tenancy = _DESCRIPTION_FAMILY.get(description.lower(), (_slugify(description), "shared"))
        if family == "basic" and re.search(r"-(amd|intel)$", slug):
            family = f"basic-premium-{slug.rsplit('-', 1)[1]}"
    memory_gib = memory_mb / 1024

    parts = [f"DigitalOcean {slug}", f"{vcpu} vCPU", f"{memory_gib:g} GiB RAM"]
    if size.get("disk"):
        parts.append(f"{size['disk']} GB disk")
    if gpu:
        parts.append(f"{gpu['count']}x {gpu['type']}")

    rec: Dict[str, Any] = {
        "provider": PROVIDER,
        "type": "cloud-server",
        "instanceType": slug,
        "family": family,
        "architecture": "x86_64",
        "vCPU": vcpu,
        "memoryGiB": memory_gib,
        "diskSizeGB": size.get("disk") or 0,
        "priceUSD_hourly": round(hourly, 6),
        "priceUSD_monthly": round(monthly, 2),
        "regions": regions,  # one price for every region -> no regionPricing
        "locationDetails": _location_details(regions),
        "commitments": [],
        "source": "digitalocean_api",
        "dataSource": "api",
        "description": " — ".join(parts),
        "lastUpdated": fetched_at,
        "operatingSystem": "Linux",
        "tenancy": tenancy,
    }
    if gpu:
        rec["gpu"] = gpu
    return rec


def _plausible(rec: Dict[str, Any]) -> bool:
    return (0 < rec["vCPU"] <= 512 and 0 < rec["memoryGiB"] <= 8192
            and 0.001 <= rec["priceUSD_hourly"] <= 200
            and 400 <= rec["priceUSD_monthly"] / rec["priceUSD_hourly"] <= HOURS_PER_MONTH + 10)


def _fetch_sizes(session: requests.Session) -> List[Dict[str, Any]]:
    sizes: List[Dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        data = get_json(session, SIZES_URL, {"per_page": PER_PAGE, "page": page})
        if not isinstance(data, dict) or "sizes" not in data:
            raise RuntimeError("DigitalOcean /v2/sizes: unexpected response (no 'sizes')")
        sizes.extend(data["sizes"])
        if not ((data.get("links") or {}).get("pages") or {}).get("next") or not data["sizes"]:
            break
    else:
        raise RuntimeError(f"DigitalOcean /v2/sizes: more than {MAX_PAGES} pages")
    return sizes


def fetch_digitalocean_data() -> List[Dict[str, Any]]:
    """Orchestrator entry point. Raises RuntimeError when the token is missing or data looks wrong."""
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        raise RuntimeError(f"DigitalOcean token not set ({TOKEN_ENV})")
    session = make_session()
    session.headers["Authorization"] = f"Bearer {token}"
    try:
        sizes = _fetch_sizes(session)
    except requests.RequestException as exc:
        raise RuntimeError(f"DigitalOcean API request failed: {redact(exc)}") from None

    fetched_at = datetime.now(timezone.utc).isoformat()
    records = []
    for size in sizes:
        rec = build_record(size, fetched_at)
        if rec is None:
            continue
        if not _plausible(rec):
            logger.warning(f"Dropping implausible size {rec['instanceType']}")
            continue
        records.append(rec)
    logger.info(f"DigitalOcean: {len(sizes)} sizes -> {len(records)} records "
                f"({sum(1 for r in records if r.get('gpu'))} GPU)")
    if len(records) < MIN_PLANS:
        raise RuntimeError(f"DigitalOcean API returned too few plans ({len(records)} < {MIN_PLANS})")
    return records


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="DigitalOcean pricing fetcher (CloudPriceFinder v3)")
    parser.add_argument("--output", default="data/providers/digitalocean.raw.json",
                        help="Output JSON file path (default: data/providers/digitalocean.raw.json)")
    args = parser.parse_args(argv)
    try:
        records = fetch_digitalocean_data()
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

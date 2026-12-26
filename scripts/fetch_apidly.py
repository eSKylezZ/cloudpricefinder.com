#!/usr/bin/env python3
"""
Apidly Cloud GPU fetcher for CloudPriceFinder v3.

Uses the public price feed, which needs no credentials:
    https://apidly.com/pricing.json

Pricing notes:
    - Every plan is a managed GPU server billed per second from prepaid credit;
      ``price_per_hour_usd`` is the hourly on-demand rate and already includes
      the listed vCPUs and RAM. Disk is billed separately, so it is not part of
      the headline price.
    - ``interruptible_price_per_hour_usd`` (when present and lower) is kept as
      ``spotPriceUSD_hourly``.
    - The feed has no regions, so every plan uses the single sentinel region
      "global" (the same approach as fetch_vast.py).
    - Plans marked sold out are still listed; their ``raw.available`` is False.

Usage:
    python scripts/fetch_apidly.py [--output PATH]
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
logger = logging.getLogger("fetch_apidly")

PROVIDER = "apidly"
APIDLY_FEED_URL = "https://apidly.com/pricing.json"
REGION = "global"
# The feed lists a few hundred plans; a much smaller result means a broken feed.
MIN_PLANS = 50


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def build_instance(plan: Dict[str, Any], fetched_at: str) -> Optional[Dict[str, Any]]:
    plan_id = plan.get("id")
    gpu_count = int(_num(plan.get("gpu_count")))
    vram_per_gpu = _num(plan.get("vram_gb_per_gpu")) or (
        _num(plan.get("vram_gb")) / gpu_count if gpu_count else 0.0
    )
    vcpu = int(_num(plan.get("vcpus")))
    memory_gib = _num(plan.get("ram_gb"))
    hourly = _num(plan.get("price_per_hour_usd"))
    model = str(plan.get("gpu_model") or "").strip()
    if not plan_id or not model or gpu_count <= 0 or vcpu <= 0 or memory_gib <= 0 or hourly <= 0:
        return None

    disk = _num(plan.get("disk_gb"))
    inst: Dict[str, Any] = {
        "provider": PROVIDER,
        "type": "cloud-server",
        "instanceType": str(plan_id),
        "family": _slug(model),
        "architecture": "x86_64",
        "vCPU": vcpu,
        "memoryGiB": memory_gib,
        "diskSizeGB": disk,
        "priceUSD_hourly": round(hourly, 6),
        "priceUSD_monthly": round(hourly * HOURS_PER_MONTH, 4),
        "gpu": {"count": gpu_count, "type": f"NVIDIA {model}", "memoryGiB": vram_per_gpu},
        "regions": [REGION],
        "locationDetails": [
            {"code": REGION, "city": REGION, "country": REGION, "region": REGION}
        ],
        "commitments": [],
        "source": "apidly_public_feed",
        "description": f"Apidly Cloud - {gpu_count}x {model}, {vcpu} vCPU, {memory_gib:g} GiB RAM",
        "lastUpdated": fetched_at,
        "operatingSystem": "Linux",
        "tenancy": "shared",
        "raw": {"available": bool(plan.get("available")), "url": plan.get("url")},
    }
    spot = _num(plan.get("interruptible_price_per_hour_usd"))
    if 0 < spot < hourly:
        inst["spotPriceUSD_hourly"] = round(spot, 6)
    return inst


def build_instances(plans: List[Dict[str, Any]], fetched_at: str) -> List[Dict[str, Any]]:
    out = []
    for plan in plans:
        inst = build_instance(plan, fetched_at)
        if inst:
            out.append(inst)
        else:
            logger.debug(f"Skipping Apidly plan {plan.get('id')}")
    return out


def fetch_apidly_data() -> List[Dict[str, Any]]:
    """Fetch the Apidly price feed. Raises RuntimeError on HTTP failure or too few plans."""
    session = make_session()
    try:
        feed = get_json(session, APIDLY_FEED_URL)
    except requests.RequestException as exc:
        raise RuntimeError(f"Apidly feed request failed: {redact(exc)}") from None
    if not isinstance(feed, dict) or not isinstance(feed.get("plans"), list):
        raise RuntimeError("Unexpected Apidly feed (no plans list)")
    if str(feed.get("currency") or "USD").upper() != "USD":
        raise RuntimeError(f"Unexpected Apidly feed currency: {feed.get('currency')}")
    fetched_at = datetime.now(timezone.utc).isoformat()
    instances = build_instances(feed["plans"], fetched_at)
    logger.info(f"Built {len(instances)} Apidly instances from {len(feed['plans'])} plans")
    if len(instances) < MIN_PLANS:
        raise RuntimeError(f"Too few Apidly plans parsed ({len(instances)} < {MIN_PLANS})")
    return instances


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Apidly Cloud GPU pricing fetcher (CloudPriceFinder v3)")
    parser.add_argument(
        "--output",
        default=f"data/providers/{PROVIDER}.raw.json",
        help=f"Output JSON file path (default: data/providers/{PROVIDER}.raw.json)",
    )
    args = parser.parse_args(argv)
    try:
        instances = fetch_apidly_data()
    except RuntimeError as exc:
        logger.error(str(exc))
        return 1
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(instances, f, indent=2, ensure_ascii=False)
    logger.info(f"Wrote {len(instances)} instances to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

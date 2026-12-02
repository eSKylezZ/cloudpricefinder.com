#!/usr/bin/env python3
"""
Verda (formerly DataCrunch) GPU Cloud Fetcher for CloudPriceFinder v3.

Uses the public Verda API:
    https://api.verda.com/v1/instance-types   (same data at api.datacrunch.io)

Verda's OpenAPI spec (https://api.verda.com/v1/openapi.json) marks
GET /v1/instance-types with an empty security requirement, i.e. it is one of
the "few open endpoints"; no credentials are needed. (/v1/locations and
/v1/instance-availability DO require OAuth, so they are not used — location
names come from a small built-in table.)

Pricing notes:
    - USD on-demand per location from ``location_prices``; the headline price
      is the cheapest location, and ``regionPricing`` is emitted only when
      locations differ. Spot, dynamic and serverless prices are ignored.
    - Verda bills hourly with no monthly cap: monthly = hourly * HOURS_PER_MONTH.
    - Long-term (commitment) discounts are not per instance in this response,
      so ``commitments`` is empty.

Usage:
    python scripts/fetch_verda.py [--output PATH]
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
logger = logging.getLogger("fetch_verda")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROVIDER = "verda"
VERDA_INSTANCE_TYPES_URL = "https://api.verda.com/v1/instance-types"
# ~85 instance types at the time of writing.
MIN_PLANS = 30

# Location code prefix -> (country, ISO code). City is not published publicly.
_LOCATION_COUNTRIES = [
    (re.compile(r"^FIN-", re.I), "Finland", "FI"),
    (re.compile(r"^ICE-", re.I), "Iceland", "IS"),
    (re.compile(r"^us-", re.I), "United States", "US"),
    (re.compile(r"^eu-", re.I), "Europe", ""),
]

# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def location_prices(it: Dict[str, Any]) -> Dict[str, float]:
    """{location_code: on-demand hourly USD}, falling back to price_per_hour."""
    out: Dict[str, float] = {}
    for lp in it.get("location_prices") or []:
        code = lp.get("location_code")
        price = _num(lp.get("price_per_hour"))
        if code and price > 0:
            out[code] = price
    return out


def gpu_model_name(it: Dict[str, Any]) -> str:
    """'H100 SXM5 80GB' -> 'NVIDIA H100'; 'Tesla V100 16GB' -> 'NVIDIA V100'."""
    name = str(it.get("name") or it.get("model") or "")
    name = re.sub(r"\s*\d+\s*GB\b", "", name, flags=re.I)
    name = re.sub(r"\b(SXM\d*|PCIe|NVL)\b", "", name, flags=re.I)
    name = re.sub(r"^Tesla\s+", "", name.strip(), flags=re.I)
    name = re.sub(r"\s+", " ", name).strip()
    maker = str(it.get("manufacturer") or "").strip()
    if maker and not name.lower().startswith(maker.lower()):
        name = f"{maker} {name}"
    return name


def parse_gpu(it: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    count = int((it.get("gpu") or {}).get("number_of_gpus") or 0)
    if count <= 0:
        return None
    mem = _num((it.get("gpu_memory") or {}).get("size_in_gigabytes"))
    return {"count": count, "type": gpu_model_name(it), "memoryGiB": mem}


def architecture(it: Dict[str, Any]) -> str:
    """Grace-based superchips (GH200, GB200, GB300) pair the GPU with an Arm CPU."""
    model = str(it.get("model") or it.get("name") or "")
    cpu_desc = str((it.get("cpu") or {}).get("description") or "")
    if re.match(r"^G[HB]\d{3}\b", model, re.I) or re.search(r"grace|arm|ampere", cpu_desc, re.I):
        return "arm64"
    return "x86_64"


def _location(code: str) -> Dict[str, Any]:
    for pattern, country, cc in _LOCATION_COUNTRIES:
        if pattern.search(code):
            return {"code": code, "city": f"{country} ({code})", "country": country,
                    "countryCode": cc, "region": code}
    return {"code": code, "city": code, "country": "Unknown", "region": code}


def build_instance(it: Dict[str, Any], fetched_at: str) -> Optional[Dict[str, Any]]:
    itype = it.get("instance_type")
    vcpu = int((it.get("cpu") or {}).get("number_of_cores") or 0)
    memory_gib = _num((it.get("memory") or {}).get("size_in_gigabytes"))
    if str(it.get("currency") or "usd").lower() != "usd":
        logger.warning(f"Skipping {itype}: unexpected currency {it.get('currency')}")
        return None
    prices = location_prices(it)
    if not prices:
        base = _num(it.get("price_per_hour"))
        if base <= 0:
            return None
    if not itype or vcpu <= 0 or memory_gib <= 0:
        return None

    regions = sorted(prices)
    hourly = min(prices.values()) if prices else _num(it.get("price_per_hour"))
    gpu = parse_gpu(it)
    model = str(it.get("model") or it.get("name") or itype)
    family = _slug(model)
    disk = _num((it.get("storage") or {}).get("size_in_gigabytes"))

    desc = [f"Verda {itype}"]
    if gpu:
        desc.append(f"{gpu['count']}× {gpu['type']}")
    else:
        desc.append(str(it.get("name") or model))
    desc += [f"{vcpu} vCPU", f"{memory_gib:g} GiB RAM"]
    if disk:
        desc.append(f"{disk:g} GB NVMe")

    inst: Dict[str, Any] = {
        "provider": PROVIDER,
        "type": "cloud-server",
        "instanceType": itype,
        "family": family,
        "architecture": architecture(it),
        "vCPU": vcpu,
        "memoryGiB": memory_gib,
        "diskSizeGB": disk,
        "priceUSD_hourly": round(hourly, 6),
        "priceUSD_monthly": round(hourly * HOURS_PER_MONTH, 4),
        "regions": regions,
        "locationDetails": [_location(c) for c in regions],
        "commitments": [],
        "source": "verda_public_api",
        "description": " — ".join(desc),
        "lastUpdated": fetched_at,
        "operatingSystem": "Linux",
        "tenancy": "shared",
    }
    if len(set(prices.values())) > 1:
        inst["regionPricing"] = {c: prices[c] for c in regions}
    if gpu:
        inst["gpu"] = gpu
    return inst


def build_instances(items: List[Dict[str, Any]], fetched_at: str) -> List[Dict[str, Any]]:
    out = []
    for it in items:
        inst = build_instance(it, fetched_at)
        if inst and inst["regions"]:
            out.append(inst)
        else:
            logger.debug(f"Skipping Verda type {it.get('instance_type')}")
    return out


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def fetch_verda_data() -> List[Dict[str, Any]]:
    """Fetch Verda instance types. Raises RuntimeError on HTTP failure or too few plans."""
    session = make_session()
    try:
        items = get_json(session, VERDA_INSTANCE_TYPES_URL)
    except requests.RequestException as exc:
        raise RuntimeError(f"Verda API request failed: {redact(exc)}") from None
    if not isinstance(items, list):
        raise RuntimeError("Unexpected Verda /instance-types response (not a list)")
    fetched_at = datetime.now(timezone.utc).isoformat()
    instances = build_instances(items, fetched_at)
    logger.info(f"Built {len(instances)} Verda instances from {len(items)} instance types")
    if len(instances) < MIN_PLANS:
        raise RuntimeError(f"Too few Verda instance types parsed ({len(instances)} < {MIN_PLANS})")
    return instances


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Verda GPU cloud pricing fetcher (CloudPriceFinder v3)")
    parser.add_argument(
        "--output",
        default=f"data/providers/{PROVIDER}.raw.json",
        help=f"Output JSON file path (default: data/providers/{PROVIDER}.raw.json)",
    )
    args = parser.parse_args(argv)
    try:
        instances = fetch_verda_data()
    except RuntimeError as exc:
        logger.error(str(exc))
        return 1
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(instances, f, indent=2, ensure_ascii=False)
    logger.info(f"Wrote {len(instances)} instances to {out_path}")
    gpus = sum(1 for i in instances if i.get("gpu"))
    logger.info(f"GPU instances: {gpus}/{len(instances)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

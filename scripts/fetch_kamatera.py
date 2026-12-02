#!/usr/bin/env python3
"""
Kamatera Cloud Server Fetcher for CloudPriceFinder v3.

Kamatera has no public price API; prices are published only on its pricing
page (https://www.kamatera.com/pricing/). Its server configurator is driven
by a JSON object embedded in that page's server-rendered HTML:

    <script> var KAMATERA_DATA = {"cpuOptions": [...], "ramMB": {...},
                                  "diskGB": [...], "dataCenters": [...]}; </script>

Each option carries its monthly USD price; the calculator's monthly total is
the plain sum of the selected options (CPU + RAM for that CPU type + disk).
Kamatera servers are fully configurable, so this fetcher builds a standard
grid from that price list: every published CPU option (type A/B/T/D x core
count) at 1, 2, 4 and 8 GiB RAM per vCPU (where that RAM size is offered for
the CPU type) with the 20 GB base SSD.

One GET per run. robots.txt allows /pricing/ (only /wp-admin/ is disallowed)
and the Terms of Service contain no clause against automated access.

Usage:
    python scripts/fetch_kamatera.py [--output PATH]
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.http_client import HOURS_PER_MONTH, USER_AGENT, make_session, redact

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fetch_kamatera")

PRICING_URL = "https://www.kamatera.com/pricing/"
REQUEST_TIMEOUT = 60
MAX_RETRIES = 3
RETRY_BACKOFF = 5

# Kamatera CPU types (the letter suffix of a cpuOptions value, e.g. "4B").
CPU_TYPES: Dict[str, Dict[str, str]] = {
    "A": {"family": "availability", "label": "Type A - Availability"},
    "B": {"family": "general-purpose", "label": "Type B - General Purpose"},
    "T": {"family": "burstable", "label": "Type T - Burstable"},
    "D": {"family": "dedicated", "label": "Type D - Dedicated"},
}
RAM_GIB_PER_VCPU = (1, 2, 4, 8)
BASE_DISK_GB = 20

# Sanity bounds. The current page yields ~170 configurations.
MIN_RECORDS = 80
MAX_MONTHLY_USD = 20000.0


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _get_html(session: requests.Session, url: str) -> str:
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = session.get(url, timeout=REQUEST_TIMEOUT, headers={"Accept": "text/html"})
            r.raise_for_status()
            if "charset" not in r.headers.get("Content-Type", "").lower():
                r.encoding = "utf-8"  # requests would otherwise assume ISO-8859-1 for text/html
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
# Parsing
# ---------------------------------------------------------------------------

def extract_kamatera_data(html: str) -> Dict[str, Any]:
    """Return the KAMATERA_DATA object embedded in the pricing page."""
    m = re.search(r"\bvar\s+KAMATERA_DATA\s*=\s*", html)
    if not m:
        raise RuntimeError("Kamatera pricing page structure changed: KAMATERA_DATA not found")
    try:
        data, _ = json.JSONDecoder().raw_decode(html, m.end())
    except ValueError as exc:
        raise RuntimeError(f"Kamatera pricing page structure changed: KAMATERA_DATA is not JSON ({exc})")
    if not isinstance(data, dict):
        raise RuntimeError("Kamatera pricing page structure changed: KAMATERA_DATA is not an object")
    for key in ("cpuOptions", "ramMB", "diskGB"):
        if not data.get(key):
            raise RuntimeError(f"Kamatera pricing page structure changed: KAMATERA_DATA.{key} missing")
    return data


def _num(value: Any, what: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        raise RuntimeError(f"Kamatera pricing data: non-numeric {what}: {value!r}")


def parse_kamatera(html: str, fetched_at: str) -> List[Dict[str, Any]]:
    """Build cloud-server records from the pricing page HTML. Raises RuntimeError on bad input."""
    data = extract_kamatera_data(html)

    disk_price = None
    for d in data["diskGB"]:
        if str(d.get("value")) == str(BASE_DISK_GB):
            disk_price = _num(d.get("price"), "disk price")
    if disk_price is None:
        raise RuntimeError(f"Kamatera pricing data: no {BASE_DISK_GB} GB disk option")

    regions = [dc["code"] for dc in data.get("dataCenters") or [] if dc.get("code")]

    instances: List[Dict[str, Any]] = []
    for cpu in data["cpuOptions"]:
        m = re.fullmatch(r"(\d+)([A-Z])", str(cpu.get("value", "")))
        if not m:
            raise RuntimeError(f"Kamatera pricing data: unexpected CPU option {cpu.get('value')!r}")
        cores, cpu_type = int(m.group(1)), m.group(2)
        type_info = CPU_TYPES.get(cpu_type, {"family": f"type-{cpu_type.lower()}", "label": f"Type {cpu_type}"})
        cpu_price = _num(cpu.get("price"), "CPU price")

        ram_prices = {int(r["value"]): _num(r.get("price"), "RAM price")
                      for r in (data["ramMB"].get(cpu_type) or [])}
        if not ram_prices:
            raise RuntimeError(f"Kamatera pricing data: no RAM options for CPU type {cpu_type}")

        for ratio in RAM_GIB_PER_VCPU:
            ram_mb = cores * ratio * 1024
            if ram_mb not in ram_prices:
                continue
            monthly = round(cpu_price + ram_prices[ram_mb] + disk_price, 2)
            ram_gib = ram_mb / 1024
            instances.append({
                "provider": "kamatera",
                "type": "cloud-server",
                "instanceType": f"{cpu_type}{cores}-{ram_gib:g}GB",
                "family": type_info["family"],
                "architecture": "x86_64",
                "vCPU": cores,
                "memoryGiB": ram_gib,
                "diskSizeGB": BASE_DISK_GB,
                # Kamatera publishes monthly prices; its own calculator derives
                # the hourly rate by dividing by hours per month, as we do here.
                "priceUSD_hourly": round(monthly / HOURS_PER_MONTH, 6),
                "priceUSD_monthly": monthly,
                "regions": regions,
                "commitments": [],
                "source": PRICING_URL,
                "description": (f"Kamatera {type_info['label']} — {cores} vCPU, {ram_gib:g} GiB RAM, "
                                f"{BASE_DISK_GB} GB NVMe SSD (configurable; price from the pricing-page calculator)"),
                "lastUpdated": fetched_at,
                "operatingSystem": "Linux",
                "tenancy": "shared",
                "raw": {"cpuOption": cpu.get("value"), "ramMB": ram_mb, "diskGB": BASE_DISK_GB,
                        "cpuPrice": cpu_price, "ramPrice": ram_prices[ram_mb], "diskPrice": disk_price},
            })

    _validate(instances)
    return instances


def _validate(instances: List[Dict[str, Any]]) -> None:
    if len(instances) < MIN_RECORDS:
        raise RuntimeError(f"Kamatera: parsed only {len(instances)} configurations (floor {MIN_RECORDS})")
    seen = set()
    for inst in instances:
        name = inst["instanceType"]
        if name in seen:
            raise RuntimeError(f"Kamatera: duplicate configuration {name}")
        seen.add(name)
        if not (0 < inst["priceUSD_monthly"] < MAX_MONTHLY_USD):
            raise RuntimeError(f"Kamatera: implausible price for {name}: {inst['priceUSD_monthly']}")
        if inst["vCPU"] <= 0 or inst["memoryGiB"] <= 0:
            raise RuntimeError(f"Kamatera: implausible specs for {name}")


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def fetch_kamatera_data() -> List[Dict[str, Any]]:
    """Entry point for the orchestrator. Raises on any fetch/parse failure."""
    session = make_session(USER_AGENT)
    html = _get_html(session, PRICING_URL)
    fetched_at = datetime.now(timezone.utc).isoformat()
    instances = parse_kamatera(html, fetched_at)
    logger.info(f"Built {len(instances)} Kamatera configurations")
    return instances


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Kamatera pricing-page fetcher (CloudPriceFinder v3)")
    parser.add_argument("--output", default="data/providers/kamatera.raw.json",
                        help="Output JSON file path (default: data/providers/kamatera.raw.json)")
    args = parser.parse_args(argv)

    try:
        instances = fetch_kamatera_data()
    except Exception as exc:
        logger.error(f"Kamatera fetch failed: {redact(exc)}")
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

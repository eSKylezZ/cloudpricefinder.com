#!/usr/bin/env python3
"""
Civo compute fetcher for CloudPriceFinder v3.

Prices are NOT in the Civo API. ``GET https://api.civo.com/v2/sizes``
(https://www.civo.com/api/sizes) returns only name / nice_name / cpu_cores /
ram_mb / disk_gb / description / selectable, and the charges endpoint
(https://www.civo.com/api/charges) "doesn't track how much to charge for any
particular product" — it reports hours only. So prices always come from the
public pricing page:

    https://www.civo.com/pricing   (one GET; server-rendered <table class="pricing-table">)

Parsed tables: the four "... compute instance pricing" tables and the
"NVIDIA ... GPU pricing" tables (on-demand column). Kubernetes node, database,
storage and load-balancer tables are ignored. Prices are USD; the page gives
both hourly and monthly. robots.txt does not disallow /pricing; the Terms of
Website Use (https://www.civo.com/legal/terms-of-website-use) and AUP contain
no clause against automated access (see the report for the content-licence
clause in s.8).

Optional enrichment when CIVO_TOKEN is set (``Authorization: bearer <token>``):
    GET https://api.civo.com/v2/sizes    -> ``sizeSlug`` (e.g. g3.xsmall) matched on cpu/ram/disk
    GET https://api.civo.com/v2/regions  -> ``regions`` / ``locationDetails``
Without a token the page states no regions, so ``regions`` is left empty
rather than invented. The page shows a single global price (no regionPricing).

Usage:
    python scripts/fetch_civo.py [--output PATH]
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

from scripts.utils.http_client import HOURS_PER_MONTH, USER_AGENT, get_json, make_session, redact

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("fetch_civo")

PROVIDER = "civo"
TOKEN_ENV = "CIVO_TOKEN"
PRICING_URL = "https://www.civo.com/pricing"
API_BASE = "https://api.civo.com/v2"
MIN_PLANS = 25

# Compute table caption -> family
_COMPUTE_CAPTIONS = {
    "civo compute instance pricing": "standard",
    "civo cpu optimized compute instance pricing": "cpu-optimized",
    "civo performance compute instance pricing": "performance",
    "civo ram optimized compute instance pricing": "ram-optimized",
}
# Per-GPU memory for GPU rows whose label omits it (e.g. "8 x NVIDIA B300").
_GPU_MEMORY_GIB = {"NVIDIA B300": 288, "NVIDIA B200": 180, "NVIDIA H100": 80, "NVIDIA H200": 141}
_COUNTRY_CODE_FIX = {"UK": "GB"}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _num(text: str, what: str) -> float:
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)", text or "")
    if not m:
        raise RuntimeError(f"Civo page: no number for {what} in {text!r}")
    return float(m.group(1).replace(",", ""))


def _gb(text: str) -> float:
    value = _num(text, "size")
    return value * 1024 if re.search(r"\bTB\b|\dTB", text, re.I) else value


def _price(td, option: str) -> Optional[float]:
    el = td.select_one(f'.price-value[data-option="{option}"]') if td is not None else None
    if el is None:
        raise RuntimeError("Civo page: price cell without .price-value — layout changed?")
    text = el.get_text(" ", strip=True)
    if "N/A" in text:
        return None
    m = re.search(r"\$\s*([\d,]+(?:\.\d+)?)", text)
    if not m:
        raise RuntimeError(f"Civo page: cannot parse price {text!r}")
    return float(m.group(1).replace(",", ""))


def _cells(tr) -> Dict[str, Any]:
    return {(td.get("data-title") or "").strip().lower(): td for td in tr.find_all("td")}


def _text(td) -> str:
    return " ".join(td.get_text(" ", strip=True).split()) if td is not None else ""


def parse_pricing_page(html: str) -> List[Dict[str, Any]]:
    """Return raw rows from the compute and GPU tables. Raises if the layout changed."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    rows: List[Dict[str, Any]] = []
    compute_tables = gpu_tables = 0
    for table in soup.select("table.pricing-table"):
        cap_el = table.find("caption")
        caption = " ".join(cap_el.get_text(" ", strip=True).split()) if cap_el else ""
        key = caption.lower()
        if key in _COMPUTE_CAPTIONS:
            compute_tables += 1
            family = _COMPUTE_CAPTIONS[key]
            for tr in table.select("tbody tr"):
                c = _cells(tr)
                if not {"size", "ram", "cpu", "storage", "price"} <= set(c):
                    raise RuntimeError(f"Civo page: unexpected columns in '{caption}' — layout changed?")
                size = _text(c["size"])
                rows.append({
                    "instanceType": f"{family}-{_slug(size)}", "family": family, "size": size,
                    "vcpu": int(_num(_text(c["cpu"]), "cpu")), "memory_gb": _gb(_text(c["ram"])),
                    "disk_gb": _gb(_text(c["storage"])),
                    "hourly": _price(c["price"], "hourly"), "monthly": _price(c["price"], "monthly"),
                    "gpu": None, "caption": caption,
                })
        elif key.endswith("gpu pricing") and key.startswith("nvidia"):
            gpu_tables += 1
            model = _slug(re.sub(r"(?i)^nvidia\s+|\s+gpu pricing$", "", caption))
            for tr in table.select("tbody tr"):
                c = _cells(tr)
                od = c.get("on-demand price")
                if od is None or not {"size", "ram", "vcpu", "storage"} <= set(c):
                    raise RuntimeError(f"Civo page: unexpected columns in '{caption}' — layout changed?")
                label = _text(c["size"])
                m = re.match(r"^(.*?)\s+(\d+)\s*x\s*(NVIDIA\s+[A-Z0-9]+)(?:\s*-\s*(\d+)\s*GB)?", label, re.I)
                if not m:
                    raise RuntimeError(f"Civo page: cannot parse GPU size {label!r}")
                size, count, gpu_type, per_gpu = m.group(1), int(m.group(2)), m.group(3), m.group(4)
                per_gpu_gib = float(per_gpu) if per_gpu else float(_GPU_MEMORY_GIB.get(gpu_type, 0))
                rows.append({
                    "instanceType": f"gpu-{model}-{_slug(size)}", "family": f"gpu-{model}", "size": size,
                    "vcpu": int(_num(_text(c["vcpu"]), "vcpu")), "memory_gb": _gb(_text(c["ram"])),
                    "disk_gb": _gb(_text(c["storage"])),
                    "hourly": _price(od, "hourly"), "monthly": _price(od, "monthly"),
                    "gpu": {"count": count, "type": gpu_type, "memoryGiB": per_gpu_gib * count},
                    "caption": caption,
                })
    if compute_tables == 0 or gpu_tables == 0:
        raise RuntimeError(f"Civo page: expected compute and GPU pricing tables, found "
                           f"{compute_tables} compute / {gpu_tables} GPU — layout changed?")
    return rows


def build_records(rows: List[Dict[str, Any]], fetched_at: str,
                  regions: Optional[List[Dict[str, Any]]] = None,
                  api_sizes: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    region_codes = sorted(r["code"] for r in regions or [])
    location_details = [{
        "code": r["code"],
        "city": re.sub(r"\s*\d+$", "", r.get("name") or r["code"]),
        "country": r.get("country_name") or "Unknown",
        "countryCode": _COUNTRY_CODE_FIX.get((r.get("country") or "").upper(), (r.get("country") or "").upper()),
        "region": r["code"],
    } for r in sorted(regions or [], key=lambda r: r["code"])]

    records: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if row["hourly"] is None:
            logger.info(f"Civo: skipping {row['instanceType']} (no on-demand price on the page)")
            continue
        hourly = row["hourly"]
        # Page publishes monthly too; fall back to hourly x HOURS_PER_MONTH only if it is missing.
        monthly = row["monthly"] if row["monthly"] else hourly * HOURS_PER_MONTH
        gpu = row["gpu"]
        desc = [f"Civo {row['caption'].replace(' pricing', '')} {row['size']}", f"{row['vcpu']} vCPU",
                f"{row['memory_gb']:g} GB RAM", f"{row['disk_gb']:g} GB NVMe"]
        if gpu:
            desc.append(f"{gpu['count']}x {gpu['type']}")
        rec: Dict[str, Any] = {
            "provider": PROVIDER,
            "type": "cloud-server",
            "instanceType": row["instanceType"],
            "family": row["family"],
            "architecture": "x86_64",
            "vCPU": row["vcpu"],
            "memoryGiB": float(row["memory_gb"]),
            "diskSizeGB": row["disk_gb"],
            "priceUSD_hourly": round(hourly, 6),
            "priceUSD_monthly": round(monthly, 2),
            "regions": region_codes,
            "locationDetails": location_details,
            "commitments": [],
            "source": PRICING_URL,
            "dataSource": "pricing-page",
            "description": " — ".join(desc),
            "lastUpdated": fetched_at,
            "operatingSystem": "Linux",
            "tenancy": "dedicated" if gpu else "shared",
        }
        if gpu:
            rec["gpu"] = gpu
        slug = _match_size(row, api_sizes) if api_sizes else None
        if slug:
            rec["sizeSlug"] = slug
        reason = _implausible(rec)
        if reason:
            raise RuntimeError(f"Civo page: implausible values for {rec['instanceType']}: {reason}")
        records[rec["instanceType"]] = rec
    out = list(records.values())
    if len(out) < MIN_PLANS:
        raise RuntimeError(f"Civo pricing page: too few plans ({len(out)} < {MIN_PLANS})")
    return out


def _match_size(row: Dict[str, Any], sizes: List[Dict[str, Any]]) -> Optional[str]:
    """Find the API size slug with identical cpu/ram/disk (instance sizes only); None if not unique."""
    hits = [
        s.get("name") for s in sizes
        if s.get("type", "instance") == "instance"
        and int(s.get("cpu_cores") or 0) == row["vcpu"]
        and abs(float(s.get("ram_mb") or 0) - row["memory_gb"] * 1024) < 1
        and int(s.get("disk_gb") or 0) == int(row["disk_gb"])
        and int(s.get("gpu_count") or 0) == (row["gpu"]["count"] if row["gpu"] else 0)
    ]
    return hits[0] if len(hits) == 1 else None


def _implausible(rec: Dict[str, Any]) -> Optional[str]:
    if not 0 < rec["vCPU"] <= 512:
        return f"vCPU {rec['vCPU']}"
    if not 0 < rec["memoryGiB"] <= 8192:
        return f"memoryGiB {rec['memoryGiB']}"
    if not 0.001 <= rec["priceUSD_hourly"] <= 200:
        return f"hourly {rec['priceUSD_hourly']}"
    ratio = rec["priceUSD_monthly"] / rec["priceUSD_hourly"]
    if not 400 <= ratio <= HOURS_PER_MONTH + 10:
        return f"monthly/hourly ratio {ratio:.0f}"
    return None


def _fetch_api(token: str):
    session = make_session()
    session.headers["Authorization"] = f"bearer {token}"
    try:
        sizes = get_json(session, f"{API_BASE}/sizes")
        regions = get_json(session, f"{API_BASE}/regions")
    except requests.RequestException as exc:
        raise RuntimeError(f"Civo API request failed: {redact(exc)}") from None
    if not isinstance(sizes, list) or not isinstance(regions, list):
        raise RuntimeError("Civo API: unexpected response structure")
    regions = [r for r in regions if (r.get("features") or {}).get("iaas", True)]
    return sizes, regions


def fetch_civo_data() -> List[Dict[str, Any]]:
    """Orchestrator entry point: prices from the pricing page; CIVO_TOKEN adds slugs and regions."""
    session = make_session(USER_AGENT)
    session.headers["Accept"] = "text/html"
    try:
        r = session.get(PRICING_URL, timeout=60)
        r.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f"Civo pricing page failed: {redact(exc)}") from None
    rows = parse_pricing_page(r.text)

    sizes = regions = None
    token = os.environ.get(TOKEN_ENV, "").strip()
    if token:
        sizes, regions = _fetch_api(token)
    else:
        logger.info("Civo: CIVO_TOKEN not set — regions and size slugs omitted")
    records = build_records(rows, datetime.now(timezone.utc).isoformat(), regions, sizes)
    logger.info(f"Civo: {len(records)} plans from the pricing page "
                f"({sum(1 for x in records if x.get('gpu'))} GPU)")
    return records


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Civo pricing fetcher (CloudPriceFinder v3)")
    parser.add_argument("--output", default="data/providers/civo.raw.json",
                        help="Output JSON file path (default: data/providers/civo.raw.json)")
    args = parser.parse_args(argv)
    try:
        records = fetch_civo_data()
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

#!/usr/bin/env python3
"""
Akamai (Linode) non-compute product pricing for CloudPriceFinder extras.

Public Linode API v4 endpoints (no authentication):
    https://api.linode.com/v4/volumes/types          Block Storage
    https://api.linode.com/v4/object-storage/types   Object Storage
    https://api.linode.com/v4/databases/types        Managed Databases
    https://api.linode.com/v4/regions                region capabilities

Each type carries a default ``price`` and ``region_prices`` overrides for the
regions that charge differently (currently Jakarta id-cgk and Sao Paulo br-gru).
Region lists come from each region's ``capabilities``.

Records follow the shapes the other providers' extras fetchers emit:

  fetch_storage()         type "cloud-volume" (scripts/extras/fetch_storage.py):
                          one record; priceUSD_monthly is $/GB-month and
                          regionPricing maps every Block Storage region to its
                          $/GB-month when any region differs (as fetch_linode
                          does for compute).
  fetch_object_storage()  type "object-storage" (fetch_object_storage.py): one
                          record per region with ``regions: [region]`` and that
                          region's pricePerGiBMonth; scripts/aggregate.py merges
                          them into one record with min/max $/GiB-month.
                          pricePerGiBMonth is the per-GB rate beyond the
                          included allowance; the flat monthly subscription and
                          included transfer are carried as
                          ``minimumMonthlyUSD`` / ``includedTransferGB``.
  fetch_databases()       type "rds-instance" (fetch_databases.py): one record
                          per node type x engine x cluster size (1 or 3 nodes).
                          Prices are for the whole cluster. The databases
                          endpoint publishes no region_prices, so there is no
                          regionPricing.

Not emitted: Valkey databases (key-value, outside the mysql/postgres engine set
the database category covers), 2-node database clusters, LKE control planes and
NodeBalancers (no product category or site table exists for them).

Usage:
    python scripts/extras/linode_products.py [--output-dir DIR]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.fetch_linode import LINODE_REGIONS_URL, _fetch_all_pages  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH, make_session, redact  # noqa: E402

logger = logging.getLogger("linode_products")

PROVIDER = "linode"
SOURCE = "linode_public_api"
API_BASE = "https://api.linode.com/v4"
VOLUME_TYPES_URL = f"{API_BASE}/volumes/types"
OBJECT_STORAGE_TYPES_URL = f"{API_BASE}/object-storage/types"
DATABASE_TYPES_URL = f"{API_BASE}/databases/types"

# fetch_storage.py converts $/GiB-month to hourly with a flat 730 h month.
_STORAGE_MONTH_HOURS = 730.0

CAP_BLOCK_STORAGE = "Block Storage"
CAP_OBJECT_STORAGE = "Object Storage"
CAP_DATABASES = "Managed Databases"

# Linode engine name -> normalized engine used by fetch_databases.py.
_ENGINE_MAP = {"mysql": "mysql", "postgresql": "postgres"}
# Cluster size -> deploymentOption.
_DEPLOYMENT = {1: "single-node", 3: "ha-3-node"}

OBJECT_STORAGE_BASE_ID = "objectstorage"
OBJECT_STORAGE_OVERAGE_ID = "objectstorage-overage"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _regions_with(regions: List[Dict[str, Any]], capability: str) -> List[str]:
    return [
        r["id"] for r in regions
        if r.get("id")
        and r.get("site_type", "core") == "core"
        and capability in (r.get("capabilities") or [])
    ]


def _price(p: Optional[Dict[str, Any]], key: str) -> Optional[float]:
    if not p:
        return None
    v = p.get(key)
    return float(v) if v is not None else None


def _region_overrides(linode_type: Dict[str, Any], key: str) -> Dict[str, float]:
    """{region: price[key]} from a type's region_prices (entries lacking it skipped)."""
    out: Dict[str, float] = {}
    for rp in linode_type.get("region_prices") or []:
        if rp.get("id") and rp.get(key) is not None:
            out[rp["id"]] = float(rp[key])
    return out


def _fetch(session: requests.Session, url: str, what: str) -> List[Dict[str, Any]]:
    try:
        return _fetch_all_pages(session, url)
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"Linode {what} request failed: {redact(exc)}") from None


def _fetch_with_regions(url: str, what: str, session: Optional[requests.Session]):
    session = session or make_session()
    regions = _fetch(session, LINODE_REGIONS_URL, "regions")
    if not regions:
        raise RuntimeError("Linode regions endpoint returned no regions")
    types = _fetch(session, url, what)
    return types, regions


# ---------------------------------------------------------------------------
# Block Storage
# ---------------------------------------------------------------------------


def build_storage(
    volume_types: List[Dict[str, Any]],
    regions: List[Dict[str, Any]],
    fetched_at: str,
) -> List[Dict[str, Any]]:
    region_codes = _regions_with(regions, CAP_BLOCK_STORAGE)
    out: List[Dict[str, Any]] = []
    for vt in volume_types:
        monthly = _price(vt.get("price"), "monthly")
        if not monthly or monthly <= 0 or not region_codes:
            logger.warning(f"Skipping Linode volume type {vt.get('id')}: no price or regions")
            continue
        overrides = _region_overrides(vt, "monthly")
        rec: Dict[str, Any] = {
            "provider": PROVIDER,
            "type": "cloud-volume",
            "instanceType": "block-storage" if vt.get("id") == "volume" else str(vt["id"]),
            "family": "block-storage",
            "priceUSD_monthly": round(monthly, 6),
            "priceUSD_hourly": round(monthly / _STORAGE_MONTH_HOURS, 8),
            "storageGiB": None,
            "maxIops": None,
            "maxThroughputMBps": None,
            "regions": region_codes,
            "source": SOURCE,
            "lastUpdated": fetched_at,
            "pricingModel": "on-demand",
        }
        if any(v != monthly for v in overrides.values()):
            rec["regionPricing"] = {c: overrides.get(c, monthly) for c in region_codes}
        out.append(rec)
    return out


def fetch_storage(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """Linode Block Storage ($/GB-month). Raises RuntimeError on failure."""
    types, regions = _fetch_with_regions(VOLUME_TYPES_URL, "volume types", session)
    if not types:
        return []
    recs = build_storage(types, regions, _now())
    if not recs:
        raise RuntimeError(f"No Linode Block Storage records parsed from {len(types)} volume types")
    return recs


# ---------------------------------------------------------------------------
# Object Storage
# ---------------------------------------------------------------------------


def build_object_storage(
    os_types: List[Dict[str, Any]],
    regions: List[Dict[str, Any]],
    fetched_at: str,
) -> List[Dict[str, Any]]:
    by_id = {t.get("id"): t for t in os_types}
    base = by_id.get(OBJECT_STORAGE_BASE_ID)
    overage = by_id.get(OBJECT_STORAGE_OVERAGE_ID)
    if not overage:
        logger.warning("Linode object storage types lack the per-GB overage type")
        return []

    # The overage type quotes its $/GB-month rate in the "hourly" field
    # ("monthly" is null); fall back to "monthly" should that ever be filled.
    def per_gb(p: Optional[Dict[str, Any]]) -> Optional[float]:
        return _price(p, "monthly") or _price(p, "hourly")

    default_gb = per_gb(overage.get("price"))
    if not default_gb or default_gb <= 0:
        return []
    gb_overrides = {
        rp["id"]: per_gb(rp) for rp in overage.get("region_prices") or [] if rp.get("id")
    }
    base_monthly = _price(base.get("price"), "monthly") if base else None
    base_overrides = _region_overrides(base, "monthly") if base else {}
    transfer = base.get("transfer") if base else None

    out: List[Dict[str, Any]] = []
    for code in _regions_with(regions, CAP_OBJECT_STORAGE):
        pgm = gb_overrides.get(code) or default_gb
        rec: Dict[str, Any] = {
            "provider": PROVIDER,
            "type": "object-storage",
            "instanceType": "linode-object-storage",
            "family": "object-storage",
            "storageClass": "Standard",
            "pricePerGiBMonth": round(pgm, 6),
            "pricePerGiBHour": pgm / HOURS_PER_MONTH,
            "pricePerGetRequest": None,
            "pricePerPutRequest": None,
            "regions": [code],
            "redundancy": None,
            "source": SOURCE,
            "lastUpdated": fetched_at,
            "pricingModel": "on-demand",
        }
        if base_monthly is not None:
            rec["minimumMonthlyUSD"] = base_overrides.get(code, base_monthly)
        if transfer is not None:
            rec["includedTransferGB"] = int(transfer)
        out.append(rec)
    return out


def fetch_object_storage(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """Linode Object Storage, one record per region. Raises RuntimeError on failure."""
    types, regions = _fetch_with_regions(OBJECT_STORAGE_TYPES_URL, "object storage types", session)
    if not types:
        return []
    recs = build_object_storage(types, regions, _now())
    if not recs:
        raise RuntimeError(f"No Linode Object Storage records parsed from {len(types)} types")
    return recs


# ---------------------------------------------------------------------------
# Managed Databases
# ---------------------------------------------------------------------------


def build_databases(
    db_types: List[Dict[str, Any]],
    regions: List[Dict[str, Any]],
    fetched_at: str,
) -> List[Dict[str, Any]]:
    region_codes = _regions_with(regions, CAP_DATABASES)
    out: List[Dict[str, Any]] = []
    for t in db_types:
        vcpu = int(t.get("vcpus") or 0)
        memory_gib = float(t.get("memory") or 0) / 1024
        disk_gb = round(float(t.get("disk") or 0) / 1024, 2)
        if vcpu <= 0 or memory_gib <= 0:
            continue
        for linode_engine, entries in (t.get("engines") or {}).items():
            engine = _ENGINE_MAP.get(linode_engine)
            if not engine:
                continue
            for entry in entries or []:
                deployment = _DEPLOYMENT.get(int(entry.get("quantity") or 0))
                hourly = _price(entry.get("price"), "hourly")
                if not deployment or not hourly or hourly <= 0:
                    continue
                monthly = _price(entry.get("price"), "monthly") or hourly * HOURS_PER_MONTH
                rec: Dict[str, Any] = {
                    "provider": PROVIDER,
                    "type": "rds-instance",
                    "instanceType": t["id"],
                    "family": str(t.get("class") or "standard"),
                    "vCPU": vcpu,
                    "memoryGiB": memory_gib,
                    "diskSizeGB": disk_gb,
                    "priceUSD_hourly": round(hourly, 6),
                    "priceUSD_monthly": round(monthly, 4),
                    "engine": engine,
                    "engineVersion": None,
                    "deploymentOption": deployment,
                    "licenseModel": "included",
                    "commitments": [],
                    "regions": region_codes,
                    "source": SOURCE,
                    "lastUpdated": fetched_at,
                    "pricingModel": "on-demand",
                }
                out.append(rec)
    return out


def fetch_databases(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """Linode Managed Databases (MySQL/PostgreSQL, 1- and 3-node). Raises RuntimeError on failure."""
    types, regions = _fetch_with_regions(DATABASE_TYPES_URL, "database types", session)
    if not types:
        return []
    recs = build_databases(types, regions, _now())
    if not recs:
        raise RuntimeError(f"No Linode database records parsed from {len(types)} database types")
    return recs


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

_OUTPUTS = {
    "storage": (fetch_storage, "linode.storage.raw.json"),
    "object_storage": (fetch_object_storage, "linode.object-storage.raw.json"),
    "databases": (fetch_databases, "linode.databases.raw.json"),
}


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Linode product pricing (storage, object storage, databases)")
    parser.add_argument("--output-dir", default="data/providers")
    parser.add_argument("--category", choices=sorted(_OUTPUTS), action="append")
    args = parser.parse_args(argv)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    status = 0
    session = make_session()
    for cat in args.category or list(_OUTPUTS):
        fn, filename = _OUTPUTS[cat]
        try:
            recs = fn(session)
        except RuntimeError as exc:
            logger.error(f"{cat}: {exc}")
            status = 1
            continue
        path = out_dir / filename
        path.write_text(json.dumps(recs, indent=2, ensure_ascii=False), encoding="utf-8")
        logger.info(f"{cat}: wrote {len(recs)} records to {path}")
    return status


if __name__ == "__main__":
    sys.exit(main())

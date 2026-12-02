#!/usr/bin/env python3
"""
Scaleway non-compute products from the public product catalog (no API key).

Source:
    GET https://api.scaleway.com/product-catalog/v2alpha1/public-catalog/products
        ?product_types=<type>&page_size=500&page=N

Each SKU carries price.retail_price {units, nanos} in EUR per
unit_of_measure {unit, size}. Prices are converted to USD with
scripts/utils/currency_converter.py.

Functions (each returns records in the same shape as the other providers'
records for that category; see scripts/extras/fetch_storage.py,
fetch_object_storage.py, fetch_databases.py and fetch_ai.py):

    fetch_storage()         -> type "cloud-volume" (+ "cloud-snapshot")
    fetch_object_storage()  -> type "object-storage" (one record per class x region,
                               merged per class by aggregate.merge_object_storage_records)
    fetch_databases()       -> type "rds-instance"
    fetch_ai()              -> type "ai-model"

Each function raises when the catalog cannot be fetched or parsed (so the
orchestrator keeps the published data) and returns [] only when the
category has no sellable SKU.

Unit notes (checked against scaleway.com pricing pages, Dec 2026):
    - Block storage and Object Storage Standard / One Zone per-GB prices are
      per GB per HOUR  (Block 5K: EUR 0.00013/GB/h, Multi-AZ EUR 0.000022/GB/h).
    - Object Storage Glacier is listed as EUR 0.000082 "per GB"; the pricing
      page gives ~EUR 0.0025/GB/month, i.e. the catalog figure is per GB per
      DAY. It is converted with x (365.25 / 12) days.
    - Database node/management SKUs are per hour; Redis "node" SKUs are per
      node-hour.
    - Generative APIs token SKUs are per 1,000 tokens.

CLI (writes JSON files, for manual checks):
    python scripts/extras/scaleway_products.py --out-dir <dir>
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.currency_converter import convert_currency  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH, get_json, make_session  # noqa: E402

logger = logging.getLogger("scaleway_products")

CATALOG_URL = "https://api.scaleway.com/product-catalog/v2alpha1/public-catalog/products"
PAGE_SIZE = 500
SOURCE = "scaleway_public_catalog_api"

# Storage convention in scripts/extras/fetch_storage.py: exactly 730 h/month.
_STORAGE_MONTH_HOURS = 730.0
_DAYS_PER_MONTH = 365.25 / 12

_SELLABLE_STATUSES = frozenset({"general_availability", "preview", "public_beta"})
# Legacy b_ssd block volumes are "end_of_growth" (still billed and usable).
_STORAGE_STATUSES = _SELLABLE_STATUSES | {"end_of_growth"}


# ---------------------------------------------------------------------------
# Catalog access
# ---------------------------------------------------------------------------

_cache: Dict[str, List[Dict[str, Any]]] = {}
_cache_lock = threading.Lock()


def _fetch_catalog(product_type: str) -> List[Dict[str, Any]]:
    """All catalog SKUs of one product_type (paginated). Raises on failure/empty."""
    with _cache_lock:
        if product_type in _cache:
            return _cache[product_type]
    session = make_session()
    products: List[Dict[str, Any]] = []
    page = 1
    while True:
        data = get_json(session, CATALOG_URL, {
            "product_types": product_type,
            "page_size": str(PAGE_SIZE),
            "page": str(page),
        })
        batch = data.get("products") or []
        products.extend(batch)
        total = data.get("total_count")
        if not batch or len(batch) < PAGE_SIZE or (total is not None and len(products) >= int(total)):
            break
        page += 1
        if page > 50:
            raise RuntimeError(f"Scaleway catalog pagination did not end for {product_type!r}")
    if not products:
        raise RuntimeError(f"Scaleway catalog returned no products for {product_type!r}")
    logger.info("Scaleway catalog %s: %d SKUs", product_type, len(products))
    with _cache_lock:
        _cache[product_type] = products
    return products


def _price_eur(p: Dict[str, Any]) -> float:
    """EUR price per ONE unit (retail price / unit_of_measure.size)."""
    rp = (p.get("price") or {}).get("retail_price") or {}
    price = float(rp.get("units") or 0) + float(rp.get("nanos") or 0) / 1e9
    size = (p.get("unit_of_measure") or {}).get("size") or 1
    return price / float(size)


def _unit(p: Dict[str, Any]) -> str:
    return str((p.get("unit_of_measure") or {}).get("unit") or "")


def _loc(p: Dict[str, Any]) -> str:
    loc = p.get("locality") or {}
    return str(loc.get("zone") or loc.get("region") or "")


def _region_of(zone_or_region: str) -> str:
    """'fr-par-1' -> 'fr-par'; 'fr-par' -> 'fr-par'."""
    parts = zone_or_region.rsplit("-", 1)
    return parts[0] if len(parts) == 2 and parts[1].isdigit() else zone_or_region


def _usd(eur: float) -> float:
    return convert_currency(eur, "EUR", "USD")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_built(category: str, records: List[Dict[str, Any]], candidates: int) -> List[Dict[str, Any]]:
    """Raise when sellable SKUs existed but nothing could be parsed from them."""
    if not records and candidates:
        raise RuntimeError(
            f"Scaleway {category}: {candidates} sellable SKUs but no records parsed "
            f"(catalog format change?)"
        )
    logger.info("Scaleway %s: %d records", category, len(records))
    return records


# ---------------------------------------------------------------------------
# Block storage  (type "cloud-volume" / "cloud-snapshot")
# ---------------------------------------------------------------------------

# SKU path segment -> (instanceType, family, storageMedia, maxIops, record type)
_BLOCK_TYPES: Dict[str, Tuple[str, str, str, Optional[int], str]] = {
    "volume-low-latency-5k":  ("sbs-5k",         "block-storage", "NVMe SSD", 5000,  "cloud-volume"),
    "volume-low-latency-15k": ("sbs-15k",        "block-storage", "NVMe SSD", 15000, "cloud-volume"),
    "volume-bssd":            ("b_ssd",          "block-ssd",     "SSD",      None,  "cloud-volume"),
    "snapshot":               ("block-snapshot", "block-storage", None,       None,  "cloud-snapshot"),
}


def fetch_storage() -> List[Dict[str, Any]]:
    """Block Storage volumes (Low Latency 5K/15K, legacy b_ssd) and snapshots, per GB-month."""
    products = _fetch_catalog("block_storage")
    now = _now()
    # instanceType -> {"meta": ..., "prices": {zone: eur_per_gb_hour}}
    grouped: Dict[str, Dict[str, Any]] = {}
    candidates = 0
    for p in products:
        if p.get("status") not in _STORAGE_STATUSES or _unit(p) != "gigabyte":
            continue
        sku_parts = str(p.get("sku") or "").strip("/").split("/")
        # /storage/block/<kind>/<zone>
        if len(sku_parts) < 4 or sku_parts[1] != "block":
            continue
        meta = _BLOCK_TYPES.get(sku_parts[2])
        zone = _loc(p)
        price = _price_eur(p)
        if meta is None or not zone or price <= 0:
            continue
        candidates += 1
        g = grouped.setdefault(meta[0], {"meta": meta, "prices": {}})
        g["prices"].setdefault(zone, price)

    records: List[Dict[str, Any]] = []
    for instance_type, g in sorted(grouped.items()):
        _, family, media, max_iops, rec_type = g["meta"]
        region_monthly = {
            z: round(_usd(eur_h * _STORAGE_MONTH_HOURS), 8) for z, eur_h in sorted(g["prices"].items())
        }
        monthly = min(region_monthly.values())
        rec: Dict[str, Any] = {
            "provider": "scaleway",
            "type": rec_type,
            "instanceType": instance_type,
            "family": family,
            "priceUSD_monthly": round(monthly, 8),
            "priceUSD_hourly": round(monthly / _STORAGE_MONTH_HOURS, 8),
            "storageGiB": None,
            "maxIops": max_iops,
            "maxThroughputMBps": None,
            "regions": sorted(region_monthly),
            "regionPricing": region_monthly,
            "source": SOURCE,
            "lastUpdated": now,
            "pricingModel": "on-demand",
        }
        if media:
            rec["storageMedia"] = media
        records.append(rec)
    return _check_built("block storage", records, candidates)


# ---------------------------------------------------------------------------
# Object storage  (type "object-storage")
# ---------------------------------------------------------------------------

# SKU usage segment -> (instanceType, storageClass, redundancy, price period)
_OBJECT_CLASSES: Dict[str, Tuple[str, str, Optional[str], str]] = {
    "usage-new-gen-bucket-standard": ("scaleway-standard-multi-az", "Standard Multi-AZ", "Multi-AZ", "hour"),
    "usage-onezone_ia":              ("scaleway-standard-one-zone", "Standard One Zone", "Single-AZ", "hour"),
    "usage-glacier":                 ("scaleway-glacier",           "Glacier",           None,        "day"),
}


def fetch_object_storage() -> List[Dict[str, Any]]:
    """Object Storage classes, one record per (class, region).

    Request operations are free at Scaleway and the catalog has no request
    SKUs, so pricePerGetRequest / pricePerPutRequest are None (unknown) like
    other providers without a request price. Egress and Glacier restore have no
    field in the object-storage shape and are not emitted.
    """
    products = _fetch_catalog("object_storage")
    now = _now()
    records: List[Dict[str, Any]] = []
    candidates = 0
    seen: set[Tuple[str, str]] = set()
    for p in products:
        if p.get("status") not in _SELLABLE_STATUSES or _unit(p) != "gigabyte":
            continue
        sku_parts = str(p.get("sku") or "").strip("/").split("/")
        # /storage/obj/<usage-class>/<region>
        if len(sku_parts) < 4 or sku_parts[1] != "obj":
            continue
        meta = _OBJECT_CLASSES.get(sku_parts[2])
        region = _loc(p)
        price = _price_eur(p)
        if meta is None or not region or price <= 0:
            continue
        candidates += 1
        instance_type, label, redundancy, period = meta
        if (instance_type, region) in seen:
            continue
        seen.add((instance_type, region))
        per_month_eur = price * (_DAYS_PER_MONTH if period == "day" else _STORAGE_MONTH_HOURS)
        pgm = round(_usd(per_month_eur), 8)
        records.append({
            "provider": "scaleway",
            "type": "object-storage",
            "instanceType": instance_type,
            "family": "scaleway-object-storage",
            "storageClass": label,
            "pricePerGiBMonth": pgm,
            "pricePerGiBHour": pgm / HOURS_PER_MONTH,
            "pricePerGetRequest": None,
            "pricePerPutRequest": None,
            "regions": [region],
            "redundancy": redundancy,
            "source": SOURCE,
            "lastUpdated": now,
            "pricingModel": "on-demand",
        })
    records.sort(key=lambda r: (r["instanceType"], r["regions"][0]))
    return _check_built("object storage", records, candidates)


# ---------------------------------------------------------------------------
# Managed databases  (type "rds-instance")
# ---------------------------------------------------------------------------

# Redis node types are not described in the catalog; they map onto the
# DEV1 / GP1 instance sizes (scaleway.com managed-databases pricing page).
_REDIS_SPECS: Dict[str, Tuple[int, float]] = {
    "RED1-MICRO": (2, 2.0),
    "RED1-2XS":   (3, 4.0),
    "RED1-XS":    (4, 8.0),
    "RED1-S":     (4, 12.0),
    "RED1-M":     (4, 16.0),
    "RED1-L":     (8, 32.0),
    "RED1-XL":    (16, 64.0),
}

# Database node size -> Instance offer_id whose catalog hardware gives vCPU/RAM.
_DB_INSTANCE_ALIASES = (("DEV-", "DEV1-"), ("GP-", "GP1-"))

# Fallback when the instance catalog cannot be read (vCPU, GiB).
_DB_SPEC_FALLBACK: Dict[str, Tuple[int, float]] = {
    "PLAY2-PICO": (1, 2.0), "PLAY2-NANO": (2, 4.0),
    "PRO2-XXS": (2, 8.0), "PRO2-XS": (4, 16.0), "PRO2-S": (8, 32.0),
    "PRO2-M": (16, 64.0), "PRO2-L": (32, 128.0),
    "DEV1-S": (2, 2.0), "DEV1-M": (3, 4.0), "DEV1-L": (4, 8.0), "DEV1-XL": (4, 12.0),
    "GP1-XS": (4, 16.0), "GP1-S": (8, 32.0), "GP1-M": (16, 64.0),
    "GP1-L": (32, 128.0), "GP1-XL": (48, 256.0),
}

_SIZE_RE = re.compile(r"(\d+)C-(\d+)G$")


def _instance_specs() -> Dict[str, Tuple[int, float]]:
    """offer_id -> (vCPU, GiB) from the Instance catalog (best effort)."""
    try:
        products = _fetch_catalog("instance")
    except Exception as exc:  # specs only; fall back to the static table
        logger.warning("Scaleway instance catalog unavailable for DB specs: %s", exc)
        return {}
    specs: Dict[str, Tuple[int, float]] = {}
    for p in products:
        props = p.get("properties") or {}
        offer = (props.get("instance") or {}).get("offer_id")
        hw = props.get("hardware") or {}
        vcpu = ((hw.get("cpu") or {}).get("virtual") or {}).get("count")
        ram = (hw.get("ram") or {}).get("size")
        if offer and vcpu and ram and offer not in specs:
            specs[str(offer).upper()] = (int(vcpu), round(float(ram) / 1024 ** 3, 3))
    return specs


def _db_specs(node: str, inst_specs: Dict[str, Tuple[int, float]]) -> Tuple[Optional[int], Optional[float]]:
    """vCPU/RAM for a DB node name like DB-POP2-16C-64G, DB-PRO2-XXS, DB-GP-XS."""
    name = node.upper()
    m = _SIZE_RE.search(name)
    if m:
        return int(m.group(1)), float(m.group(2))
    base = re.sub(r"^(DB-|RDB-|MGDB-)", "", name)
    for old, new in _DB_INSTANCE_ALIASES:
        if base.startswith(old):
            base = new + base[len(old):]
    spec = inst_specs.get(base) or _DB_SPEC_FALLBACK.get(base)
    return (spec[0], spec[1]) if spec else (None, None)


def _db_family(node: str) -> str:
    """DB-POP2-16C-64G -> db-pop2; DB-PRO2-XXS -> db-pro2; RDB-DEDICATED3-2C-8G -> rdb-dedicated3."""
    parts = node.lower().split("-")
    return "-".join(parts[:2]) if len(parts) > 2 else node.lower()


def _db_record(
    instance_type: str, engine: str, deployment: str, vcpu: Optional[int],
    mem: Optional[float], region_hourly_eur: Dict[str, float], now: str,
) -> Dict[str, Any]:
    region_pricing = {r: round(_usd(h), 6) for r, h in sorted(region_hourly_eur.items())}
    hourly = min(region_pricing.values())
    return {
        "provider": "scaleway",
        "type": "rds-instance",
        "instanceType": instance_type,
        "family": _db_family(instance_type),
        "vCPU": vcpu,
        "memoryGiB": mem,
        "priceUSD_hourly": round(hourly, 6),
        "priceUSD_monthly": round(hourly * HOURS_PER_MONTH, 4),
        "engine": engine,
        "engineVersion": None,
        "deploymentOption": deployment,
        "licenseModel": "included",
        "commitments": [],
        "regions": sorted(region_pricing),
        "regionPricing": region_pricing,
        "source": SOURCE,
        "lastUpdated": now,
        "pricingModel": "on-demand",
    }


def _node_and_management(
    products: List[Dict[str, Any]], prop_key: str, name_re: re.Pattern[str],
) -> Tuple[Dict[str, Dict[str, float]], Dict[str, Dict[str, float]], int]:
    """Collect {node: {region: eur/h}} for node SKUs (min over zones) and management SKUs."""
    nodes: Dict[str, Dict[str, float]] = {}
    mgmt: Dict[str, Dict[str, float]] = {}
    candidates = 0
    for p in products:
        if p.get("status") not in _SELLABLE_STATUSES or _unit(p) != "hour":
            continue
        props = (p.get("properties") or {}).get(prop_key) or {}
        m = name_re.search(str(p.get("product") or ""))
        price = _price_eur(p)
        loc = _loc(p)
        if not m or price <= 0 or not loc:
            continue
        node = m.group(1).upper()
        region = _region_of(loc)
        if "node" in props:
            target = nodes
        elif "management" in props:
            target = mgmt
        else:
            continue  # multi_az read-replica option, storage, ...
        candidates += 1
        cur = target.setdefault(node, {})
        cur[region] = min(price, cur.get(region, price))
    return nodes, mgmt, candidates


def fetch_databases() -> List[Dict[str, Any]]:
    """Managed PostgreSQL/MySQL, MongoDB and Redis node types.

    PostgreSQL/MySQL: one SKU set serves both engines, so one record per
    engine. Hourly price = node + management fee (the "main node" price on
    scaleway.com). deploymentOption "high-availability" = main node + one
    standby node of the same type (Scaleway HA). Storage is billed separately
    and is not included (same as other providers' instance records).
    MongoDB: node + management, single node only.
    Redis: "main-node" SKU, single node only.
    """
    now = _now()
    inst_specs = _instance_specs()
    records: List[Dict[str, Any]] = []
    candidates = 0

    # --- PostgreSQL / MySQL -------------------------------------------------
    rdb = _fetch_catalog("managed_relational_database")
    nodes, mgmt, n = _node_and_management(
        rdb, "managed_relational_database",
        re.compile(r"(?:Database (?:Node|management|Management)) ((?:R?DB)-[\w-]+)$", re.I),
    )
    candidates += n
    for node in sorted(set(nodes) & set(mgmt)):
        regions = set(nodes[node]) & set(mgmt[node])
        if not regions:
            continue
        single = {r: nodes[node][r] + mgmt[node][r] for r in regions}
        ha = {r: 2 * nodes[node][r] + mgmt[node][r] for r in regions}
        vcpu, mem = _db_specs(node, inst_specs)
        for engine in ("postgres", "mysql"):
            records.append(_db_record(node.lower(), engine, "single-az", vcpu, mem, single, now))
            records.append(_db_record(node.lower(), engine, "high-availability", vcpu, mem, ha, now))

    # --- MongoDB ------------------------------------------------------------
    mongo = _fetch_catalog("managed_mongodb")
    nodes, mgmt, n = _node_and_management(
        mongo, "managed_mongodb", re.compile(r"MongoDB\S* - ([\w-]+)$", re.I),
    )
    candidates += n
    for node in sorted(set(nodes) & set(mgmt)):
        regions = set(nodes[node]) & set(mgmt[node])
        if not regions:
            continue
        vcpu, mem = _db_specs(node, inst_specs)
        price = {r: nodes[node][r] + mgmt[node][r] for r in regions}
        records.append(_db_record(f"mgdb-{node.lower()}", "mongodb", "single-az", vcpu, mem, price, now))

    # --- Redis --------------------------------------------------------------
    redis = _fetch_catalog("managed_redis_database")
    main: Dict[str, Dict[str, float]] = {}
    for p in redis:
        sku_parts = str(p.get("sku") or "").strip("/").split("/")
        if p.get("status") not in _SELLABLE_STATUSES or len(sku_parts) < 4 or sku_parts[2] != "main-node":
            continue
        price = _price_eur(p)
        loc = _loc(p)
        name = str(p.get("product") or sku_parts[3]).upper()
        if price <= 0 or not loc:
            continue
        candidates += 1
        cur = main.setdefault(name, {})
        region = _region_of(loc)
        cur[region] = min(price, cur.get(region, price))
    for name, prices in sorted(main.items()):
        vcpu, mem = _REDIS_SPECS.get(name, (None, None))
        records.append(_db_record(name.lower(), "redis", "single-az", vcpu, mem, prices, now))

    return _check_built("databases", records, candidates)


# ---------------------------------------------------------------------------
# Generative APIs  (type "ai-model")
# ---------------------------------------------------------------------------

def _slug(name: str) -> str:
    s = name.lower()
    s = re.sub(r"(\d)\.(\d)", r"\1-\2", s)
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_]+", "-", s)
    return re.sub(r"-+", "-", s).strip("-")


_TOKEN_FIELDS = {
    ("realtime", "input_token"):        "pricePerMInputTokens",
    ("realtime", "output_token"):       "pricePerMOutputTokens",
    ("realtime", "input_cached_token"): "pricePerMCachedInputTokens",
    ("batch", "input_token"):           "pricePerMBatchInputTokens",
    ("batch", "output_token"):          "pricePerMBatchOutputTokens",
}


def fetch_ai() -> List[Dict[str, Any]]:
    """Generative APIs models (GA and preview), USD per 1M tokens.

    Realtime input/output -> pricePerMInputTokens / pricePerMOutputTokens;
    realtime cached input -> pricePerMCachedInputTokens; batch input/output ->
    pricePerMBatchInputTokens / pricePerMBatchOutputTokens (fields the
    ComparisonTable reads). Audio models priced per minute (whisper) have no
    field in the ai-model shape and are skipped, as are end_of_life/retired SKUs.
    """
    products = _fetch_catalog("generative_apis")
    now = _now()
    models: Dict[str, Dict[str, Any]] = {}
    candidates = 0
    for p in products:
        if p.get("status") not in _SELLABLE_STATUSES or _unit(p) != "token":
            continue
        g = (p.get("properties") or {}).get("generative_apis") or {}
        field = _TOKEN_FIELDS.get((str(g.get("consumption_mode")), str(g.get("token_type"))))
        model = str(p.get("product") or "").strip()
        price = _price_eur(p)  # EUR per token
        if not field or not model or price <= 0:
            continue
        candidates += 1
        m = models.setdefault(model, {"prices": {}, "regions": set(), "props": g})
        per_m_usd = round(_usd(price * 1_000_000), 6)
        cur = m["prices"].get(field)
        m["prices"][field] = per_m_usd if cur is None else min(cur, per_m_usd)
        if _loc(p):
            m["regions"].add(_loc(p))

    records: List[Dict[str, Any]] = []
    for model, m in sorted(models.items()):
        prices = m["prices"]
        if "pricePerMInputTokens" not in prices:
            continue
        g = m["props"]
        tasks = g.get("tasks") or []
        rec: Dict[str, Any] = {
            "provider": "scaleway",
            "type": "ai-model",
            "instanceType": _slug(model),
            "family": _slug(str(g.get("provider_name") or model.split("-")[0])),
            "modelName": model,
            "priceUSD_hourly": None,
            "pricePerMInputTokens": prices["pricePerMInputTokens"],
            "pricePerMOutputTokens": prices.get("pricePerMOutputTokens"),
            "contextWindowK": None,
            "modality": "multimodal" if "vision" in tasks else "text",
            "regions": sorted(m["regions"]),
            "source": SOURCE,
            "lastUpdated": now,
            "pricingModel": "on-demand",
        }
        for key in ("pricePerMCachedInputTokens", "pricePerMBatchInputTokens", "pricePerMBatchOutputTokens"):
            if key in prices:
                rec[key] = prices[key]
        records.append(rec)
    return _check_built("generative APIs", records, candidates)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

FETCHERS: Dict[str, Callable[[], List[Dict[str, Any]]]] = {
    "storage": fetch_storage,
    "object-storage": fetch_object_storage,
    "databases": fetch_databases,
    "ai": fetch_ai,
}


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description="Scaleway non-compute product pricing")
    ap.add_argument("--out-dir", required=True, help="Directory for scaleway.<category>.raw.json files")
    ap.add_argument("--category", choices=sorted(FETCHERS), nargs="*")
    args = ap.parse_args(argv)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for cat in args.category or sorted(FETCHERS):
        recs = FETCHERS[cat]()
        path = out / f"scaleway.{cat}.raw.json"
        path.write_text(json.dumps(recs, indent=2, ensure_ascii=False), encoding="utf-8")
        logger.info("Wrote %d %s records to %s", len(recs), cat, path)
    return 0


if __name__ == "__main__":
    sys.exit(main())

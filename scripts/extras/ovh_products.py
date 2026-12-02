#!/usr/bin/env python3
"""
OVHcloud non-compute products for CloudPriceFinder extras.

Builds AI Endpoints, Block Storage, Object Storage and Managed Databases
records from the public OVHcloud order catalog (no authentication):

    EU (required):    https://eu.api.ovh.com/v1/order/catalog/public/cloud?ovhSubsidiary=IE    (EUR)
    US (best-effort): https://api.us.ovhcloud.com/v1/order/catalog/public/cloud?ovhSubsidiary=US (USD)

Conventions shared with scripts/fetch_ovh.py:
  - prices are integers in 1/100,000,000 of locale.currencyCode (PRICE_FACTOR)
  - the currency is read from the catalog and converted to USD when needed
  - US catalog prices only cover the OVHcloud US regions (US-EAST-VA, US-WEST-OR)

Monthly figures use OVHcloud's own 730 h/month (ovhcloud.com lists e.g.
High Speed volumes at EUR 0.000119/GB/h = ~EUR 0.08687/GB/month).

Region codes match the ones fetch_ovh.py uses for compute (GRA, SBG, BHS, DE1,
UK1, WAW, SGP, SYD, EU-WEST-PAR, US-EAST-VA, ...). The catalog lists regions
only on some volume addons; everything else is sold in the subsidiary's
standard 1-AZ regions (taken from those volume addons), the 3-AZ region(s), or
the US regions — see _one_az_regions() and the *_REGIONS constants.

Public functions (each returns records in the existing category shape, raises
on total failure, and returns [] only if the catalog legitimately has none):

    fetch_ai()              -> type "ai-model"        (category "ai")
    fetch_storage()         -> type "cloud-volume"    (category "storage")
    fetch_object_storage()  -> type "object-storage"  (category "object-storage")
    fetch_databases()       -> type "rds-instance"    (category "database")

The parse_* functions are the pure, unit-tested part (catalog dict in, records out).

CLI (writes to --out-dir, never to data/ unless pointed there):
    python scripts/extras/ovh_products.py --out-dir /tmp/ovh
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
from typing import Any, Dict, Iterable, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.fetch_ovh import EU_SOURCE, PRICE_FACTOR, US_SOURCE, CatalogSource, _catalog_currency
from scripts.utils.currency_converter import convert_currency
from scripts.utils.http_client import get_json, make_session

logger = logging.getLogger("ovh_products")

_RUN_TIMESTAMP = datetime.now(timezone.utc).isoformat()

SOURCE = "ovh_cloud_catalog_api"
CATALOG = "cloud"

# OVHcloud bills hourly and quotes monthly prices as 730 hours.
OVH_HOURS_PER_MONTH = 730

# Region codes (same spelling as fetch_ovh.py / scripts/data/region_locations.json)
DEFAULT_ONE_AZ_REGIONS: Tuple[str, ...] = ("BHS", "DE1", "GRA", "SBG", "SGP", "SYD", "UK1", "WAW")
APAC_REGIONS: frozenset = frozenset({"SGP", "SYD", "MUM"})     # databases ".apac" prices
THREE_AZ_REGIONS: Tuple[str, ...] = ("EU-WEST-PAR",)            # ".3AZ" / ".3az" prices
US_REGIONS: Tuple[str, ...] = ("US-EAST-VA", "US-WEST-OR")      # US catalog prices
AI_ENDPOINTS_REGIONS: Tuple[str, ...] = ("GRA",)                # AI Endpoints run in Gravelines

_KNOWN_REGIONS = frozenset(
    {"GRA", "SBG", "RBX", "UK1", "DE1", "WAW", "BHS", "YYZ", "SGP", "SYD", "MUM",
     "AP-SOUTHEAST-SIN", "CA-EAST-BHS", "EU-WEST-PAR"} | set(US_REGIONS)
)
_REGION_ALIASES = {"US-EAST-VA-1": "US-EAST-VA", "US-WEST-OR-1": "US-WEST-OR"}


# ---------------------------------------------------------------------------
# Catalog helpers
# ---------------------------------------------------------------------------

def _addons(data: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """planCode -> addon."""
    return {a.get("planCode"): a for a in data.get("addons") or [] if a.get("planCode")}


def _tech(addon: Dict[str, Any]) -> Dict[str, Any]:
    return (addon.get("blobs") or {}).get("technical") or {}


def _unit_price(addon: Optional[Dict[str, Any]]) -> Optional[float]:
    """
    Consumption price of an addon in catalog currency (None if absent).

    Tiered addons (e.g. storage-standard-3AZ) list one pricing per quantity
    band; the first band (lowest quantity.min) is the list price.
    """
    if not addon:
        return None
    best: Optional[Tuple[int, int]] = None
    for p in addon.get("pricings") or []:
        if "consumption" not in (p.get("capacities") or []):
            continue
        price = p.get("price")
        if not isinstance(price, (int, float)) or price < 0:
            continue
        qmin = ((p.get("quantity") or {}).get("min")) or 0
        if best is None or qmin < best[0]:
            best = (qmin, price)
    return None if best is None else best[1] / PRICE_FACTOR


def _to_usd(amount: float, currency: str) -> float:
    if currency == "USD":
        return amount
    return convert_currency(amount, currency, "USD")


def _norm_region(value: str) -> Optional[str]:
    """Catalog region value (e.g. GRA11, BHS5, UK1, US-EAST-VA-1) -> region code."""
    v = (value or "").strip().upper()
    if v in _REGION_ALIASES:
        return _REGION_ALIASES[v]
    if v in _KNOWN_REGIONS:
        return v
    stripped = re.sub(r"\d+$", "", v)
    if stripped in _KNOWN_REGIONS:
        return stripped
    return None


def _region_values(addon: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for cfg in addon.get("configurations") or []:
        if cfg.get("name") == "region":
            for v in cfg.get("values") or []:
                code = _norm_region(v)
                if code and code not in out:
                    out.append(code)
    return sorted(out)


def _one_az_regions(data: Dict[str, Any]) -> List[str]:
    """
    The subsidiary's standard (1-AZ) Public Cloud regions: the union of the
    region configurations on volume.* addons, the only products the catalog
    lists regions for. US and 3-AZ codes are excluded (priced separately).
    """
    seen: set = set()
    for code, addon in _addons(data).items():
        if code.startswith("volume."):
            seen.update(_region_values(addon))
    seen -= set(US_REGIONS) | set(THREE_AZ_REGIONS)
    return sorted(seen) if seen else list(DEFAULT_ONE_AZ_REGIONS)


def _require_addons(data: Dict[str, Any], label: str) -> None:
    if not isinstance(data, dict) or not data.get("addons"):
        raise RuntimeError(f"OVH {label}: catalog has no addons (unexpected response)")


# ---------------------------------------------------------------------------
# AI Endpoints
# ---------------------------------------------------------------------------

_AI_TOKEN_RE = re.compile(r"^ai-endpoints\.(?P<slug>.+)-(?P<kind>input|output)_tokens\.unit\.consumption$")
_AI_MULTIMODAL_RE = re.compile(r"(^|-)(vl|omni)(-|$)")


def parse_ai(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One ai-model record per AI Endpoints model with both input and output token prices."""
    _require_addons(data, "AI Endpoints")
    currency = _catalog_currency(data, EU_SOURCE.default_currency)
    models: Dict[str, Dict[str, Any]] = {}
    other_units: List[str] = []
    for code, addon in _addons(data).items():
        if not code.startswith("ai-endpoints."):
            continue
        m = _AI_TOKEN_RE.match(code)
        if not m:
            other_units.append(code)
            continue
        price = _unit_price(addon)
        if price is None:
            continue
        entry = models.setdefault(m["slug"], {"name": None})
        entry[m["kind"]] = price
        entry["name"] = entry["name"] or (_tech(addon).get("name") or "").strip() or None
    if other_units:
        logger.info("AI Endpoints: skipped %d non-token units (audio seconds / requests): %s",
                    len(other_units), ", ".join(sorted(other_units)))

    records: List[Dict[str, Any]] = []
    for slug, e in sorted(models.items()):
        inp, out = e.get("input"), e.get("output")
        if inp is None or out is None:
            logger.info("AI Endpoints: skipped %s (no %s token price — embedding/classifier model)",
                        slug, "output" if out is None else "input")
            continue
        if inp == 0 and out == 0:
            logger.info("AI Endpoints: skipped %s (free model)", slug)
            continue
        # price is per token; x 1e6 -> per million tokens
        records.append({
            "provider": "ovh",
            "type": "ai-model",
            "instanceType": slug,
            "family": re.sub(r"-?\d.*$", "", slug) or slug,
            "modelName": e["name"] or slug,
            "priceUSD_hourly": None,
            "pricePerMInputTokens": round(_to_usd(inp * 1_000_000, currency), 6),
            "pricePerMOutputTokens": round(_to_usd(out * 1_000_000, currency), 6),
            "contextWindowK": None,
            "modality": "multimodal" if _AI_MULTIMODAL_RE.search(slug) else "text",
            "regions": list(AI_ENDPOINTS_REGIONS),
            "source": SOURCE,
            "lastUpdated": _RUN_TIMESTAMP,
            "pricingModel": "on-demand",
            "raw": {
                "currency": currency,
                "inputPerM": round(inp * 1_000_000, 6),
                "outputPerM": round(out * 1_000_000, 6),
            },
        })
    if models and not records:
        logger.warning("AI Endpoints: %d models found but none priced per input+output token", len(models))
    return records


# ---------------------------------------------------------------------------
# Block storage (volumes)
# ---------------------------------------------------------------------------

_VOLUME_RE = re.compile(r"^volume\.(?P<name>[a-z0-9-]+)\.consumption(?P<suffix>\.3AZ)?$")
# Volume snapshots are not volumes; volume-backup is a separate addon family.
_VOLUME_SKIP = {"snapshot"}


def _volume_specs(tech: Dict[str, Any]) -> Tuple[Optional[int], Optional[float]]:
    vol = tech.get("volume") or {}
    iops = vol.get("iops") or {}
    max_iops = iops.get("max")
    if max_iops is None and not iops.get("unit"):          # flat level, e.g. classic 500 / high-speed 3000
        max_iops = iops.get("level")
    bw = tech.get("bandwidth") or {}
    max_bw = bw.get("max") if (bw.get("maxUnit") or "MB/s") == "MB/s" else None
    return (int(max_iops) if max_iops else None), (float(max_bw) if max_bw else None)


def parse_storage(eu: Dict[str, Any], us: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """One cloud-volume record per volume type, priced per GiB-month, with regionPricing."""
    _require_addons(eu, "Block Storage")
    one_az = _one_az_regions(eu)
    found: Dict[str, Dict[str, Any]] = {}

    def collect(data: Dict[str, Any], src: str) -> None:
        currency = _catalog_currency(data, EU_SOURCE.default_currency if src == "eu" else US_SOURCE.default_currency)
        for code, addon in _addons(data).items():
            m = _VOLUME_RE.match(code)
            if not m or m["name"] in _VOLUME_SKIP:
                continue
            price = _unit_price(addon)
            if not price:
                continue
            monthly = round(_to_usd(price, currency) * OVH_HOURS_PER_MONTH, 8)
            entry = found.setdefault(m["name"], {"tech": _tech(addon), "prices": {}, "raw": {}})
            if src == "us":
                regions = list(US_REGIONS)
            elif m["suffix"]:
                regions = list(THREE_AZ_REGIONS)
            else:
                regions = [r for r in (_region_values(addon) or one_az) if r not in US_REGIONS]
                entry["tech"] = _tech(addon) or entry["tech"]
                entry["raw"].update({"planCode": code, "currency": currency, "pricePerGiBHour": price})
            for r in regions:
                entry["prices"].setdefault(r, monthly)

    collect(eu, "eu")
    if us:
        collect(us, "us")

    records: List[Dict[str, Any]] = []
    for name, e in sorted(found.items()):
        if not e["raw"]:
            continue  # no EU 1-AZ price: nothing to headline
        eu_hourly = e["raw"]["pricePerGiBHour"]
        monthly = round(_to_usd(eu_hourly, e["raw"]["currency"]) * OVH_HOURS_PER_MONTH, 8)
        max_iops, max_bw = _volume_specs(e["tech"])
        rp = dict(sorted(e["prices"].items()))
        records.append({
            "provider": "ovh",
            "type": "cloud-volume",
            "instanceType": name,
            "family": re.sub(r"-(luks|multiattach)$", "", name),
            "priceUSD_monthly": monthly,
            "priceUSD_hourly": round(monthly / OVH_HOURS_PER_MONTH, 10),
            "storageGiB": None,
            "maxIops": max_iops,
            "maxThroughputMBps": max_bw,
            "regions": sorted(rp),
            "regionPricing": rp,
            "source": SOURCE,
            "lastUpdated": _RUN_TIMESTAMP,
            "pricingModel": "on-demand",
            "raw": e["raw"],
        })
    if not records and any(_VOLUME_RE.match(c or "") for c in _addons(eu)):
        raise RuntimeError("OVH Block Storage: volume addons present but none could be priced")
    return records


# ---------------------------------------------------------------------------
# Object storage
# ---------------------------------------------------------------------------

# (planCode prefix, storageClass label, redundancy). The 1-AZ glacier-ir /
# deep-archive addons exist in the catalog but ovhcloud.com sells Active and
# Cold Archive only as 3-AZ classes, so only the 3AZ addons are used.
OBJECT_CLASSES: Tuple[Tuple[str, str, str], ...] = (
    ("storage-high-perf",        "High Performance",  "1-AZ"),
    ("storage-standard",         "Standard",          "1-AZ"),
    ("storage-standard-ia",      "Infrequent Access", "1-AZ"),
    ("storage-standard-3AZ",     "Standard",          "3-AZ"),
    ("storage-standard-ia-3AZ",  "Infrequent Access", "3-AZ"),
    ("storage-glacier-ir-3AZ",   "Active Archive",    "3-AZ"),
    ("storage-deep-archive-3AZ", "Cold Archive",      "3-AZ"),
)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _object_records(data: Dict[str, Any], src: str, one_az: List[str]) -> List[Dict[str, Any]]:
    currency = _catalog_currency(data, EU_SOURCE.default_currency if src == "eu" else US_SOURCE.default_currency)
    addons = _addons(data)
    api_call = addons.get("storage-api-call.consumption")
    request_price = _unit_price(api_call)
    request_usd = None if request_price is None else _to_usd(request_price, currency)
    records: List[Dict[str, Any]] = []
    for prefix, label, redundancy in OBJECT_CLASSES:
        code = f"{prefix}.consumption"
        price = _unit_price(addons.get(code))
        if not price:
            continue
        if src == "us":
            regions = list(US_REGIONS)
        elif redundancy == "3-AZ":
            regions = list(THREE_AZ_REGIONS)
        else:
            regions = list(one_az)
        pgm = _to_usd(price, currency) * OVH_HOURS_PER_MONTH
        records.append({
            "provider": "ovh",
            "type": "object-storage",
            "instanceType": f"ovh-s3-{_slug(label)}-{redundancy.lower()}",
            "family": "ovh-s3",
            "storageClass": label,
            "pricePerGiBMonth": round(pgm, 8),
            "pricePerGiBHour": pgm / OVH_HOURS_PER_MONTH,
            "pricePerGetRequest": request_usd,
            "pricePerPutRequest": request_usd,
            "regions": regions,
            "redundancy": redundancy,
            "source": SOURCE,
            "lastUpdated": _RUN_TIMESTAMP,
            "pricingModel": "on-demand",
            "raw": {"planCode": code, "currency": currency, "pricePerGiBHour": price,
                    "ovhSubsidiary": EU_SOURCE.subsidiary if src == "eu" else US_SOURCE.subsidiary},
        })
    return records


def parse_object_storage(eu: Dict[str, Any], us: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """
    Raw object-storage records, one per (storage class, catalog) like the AWS /
    Azure fetchers emit one per region: aggregate.merge_object_storage_records
    folds the EU and US records of a class into one with min/max prices.
    """
    _require_addons(eu, "Object Storage")
    one_az = _one_az_regions(eu)
    records = _object_records(eu, "eu", one_az)
    if us:
        records += _object_records(us, "us", one_az)
    return records


# ---------------------------------------------------------------------------
# Managed databases
# ---------------------------------------------------------------------------

# Engines shown in the database tab (ovhcloud.com "Databases": PostgreSQL,
# MySQL, MongoDB, Valkey). Values follow the existing engine spelling.
DB_ENGINES: Dict[str, str] = {
    "postgresql": "postgres",
    "mysql": "mysql",
    "mongodb": "mongodb",
    "valkey": "valkey",
}
_DB_RE = re.compile(
    r"^databases\.(?P<engine>[a-z0-9]+)-(?P<tier>[a-z]+)-(?P<flavor>[a-z0-9-]+?)"
    r"\.hour\.consumption(?:\.(?P<suffix>apac|3az))?$"
)
_DB_COMPONENT_RE = re.compile(r"(^|-)(compute|storage-gb|backup-gb)$")


def _db_entries(data: Dict[str, Any], src: str) -> Iterable[Tuple[Tuple[str, str, str, str], str, Dict[str, Any], float, str]]:
    """Yield (engine, tier, flavor, zone), region-group, addon, per-node hourly price, currency."""
    currency = _catalog_currency(data, EU_SOURCE.default_currency if src == "eu" else US_SOURCE.default_currency)
    for code, addon in _addons(data).items():
        m = _DB_RE.match(code)
        if not m or m["engine"] not in DB_ENGINES or _DB_COMPONENT_RE.search(m["flavor"]):
            continue
        price = _unit_price(addon)
        if not price:
            continue  # free tier (e.g. mongodb discovery db2-free) or unpriced
        suffix = m["suffix"]
        zone = "3az" if suffix == "3az" else "std"
        group = "us" if src == "us" else ("3az" if zone == "3az" else (suffix or "base"))
        yield (m["engine"], m["tier"], m["flavor"], zone), group, addon, price, currency


def parse_databases(eu: Dict[str, Any], us: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """
    One rds-instance record per (engine, plan tier, flavor, zone type); plans
    in 3-AZ regions get a "-3az" instanceType suffix.

    Catalog prices are per node per hour ("h/node"); the record price is the
    whole cluster (price x nodes.number), as on ovhcloud.com's "Total price".
    """
    _require_addons(eu, "Databases")
    one_az = _one_az_regions(eu)
    groups: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    sources = [(eu, "eu")] + ([(us, "us")] if us else [])
    for data, src in sources:
        for key, group, addon, price, currency in _db_entries(data, src):
            tech = _tech(addon)
            nodes = int(((tech.get("nodes") or {}).get("number")) or 1)
            g = groups.setdefault(key, {"prices": {}, "tech": None, "plan": None})
            g["prices"][group] = (price, currency, nodes, addon.get("planCode"))
            if src == "eu" and (g["tech"] is None or group in ("base", "3az")):
                g["tech"], g["plan"] = tech, addon.get("planCode")

    region_groups = {
        "base": [r for r in one_az if r not in APAC_REGIONS],
        "apac": [r for r in one_az if r in APAC_REGIONS],
        "3az": list(THREE_AZ_REGIONS),
        "us": list(US_REGIONS),
    }

    records: List[Dict[str, Any]] = []
    skipped = 0
    for (engine, tier, flavor, zone), g in sorted(groups.items()):
        tech = g["tech"] or {}
        cores = (tech.get("cpu") or {}).get("cores")
        mem = (tech.get("memory") or {}).get("size")
        headline_group = next((k for k in ("3az", "base", "apac") if k in g["prices"]), None)
        if not cores or not mem or headline_group is None:
            skipped += 1
            continue
        region_pricing: Dict[str, float] = {}
        for grp, (price, currency, nodes, _plan) in g["prices"].items():
            hourly = round(_to_usd(price, currency) * nodes, 6)
            for r in region_groups[grp]:
                region_pricing.setdefault(r, hourly)
        if not region_pricing:
            skipped += 1
            continue
        h_price, h_currency, h_nodes, _ = g["prices"][headline_group]
        hourly = round(_to_usd(h_price, h_currency) * h_nodes, 6)
        disks = (tech.get("storage") or {}).get("disks") or [{}]
        records.append({
            "provider": "ovh",
            "type": "rds-instance",
            "instanceType": f"{engine}-{tier}-{flavor}" + ("-3az" if zone == "3az" else ""),
            "family": tier,
            "vCPU": int(cores),
            "memoryGiB": float(mem),
            "priceUSD_hourly": hourly,
            "priceUSD_monthly": round(hourly * OVH_HOURS_PER_MONTH, 4),
            "engine": DB_ENGINES[engine],
            "engineVersion": None,
            # 3-AZ regions spread a multi-node cluster across zones; a
            # single-node plan there is still one zone.
            "deploymentOption": "multi-az" if zone == "3az" and h_nodes > 1 else "single-az",
            "licenseModel": "included",
            "commitments": [],
            "regions": sorted(region_pricing),
            "regionPricing": dict(sorted(region_pricing.items())),
            "source": SOURCE,
            "lastUpdated": _RUN_TIMESTAMP,
            "pricingModel": "on-demand",
            "raw": {
                "planCode": g["plan"],
                "tier": tier,
                "nodes": h_nodes,
                "pricePerNodeHourly": round(h_price, 8),
                "currency": h_currency,
                "storageGiB": disks[0].get("capacity"),
                "maxStorageGiB": disks[0].get("maximumCapacity"),
            },
        })
    if skipped:
        logger.info("Databases: skipped %d plan groups without specs or a non-US price", skipped)
    if groups and not records:
        raise RuntimeError("OVH Databases: database plans present but none could be parsed")
    return records


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

_cache: Dict[str, Optional[Dict[str, Any]]] = {}
_cache_lock = threading.Lock()


def _get_catalog(source: CatalogSource) -> Optional[Dict[str, Any]]:
    """
    Fetch (once per process) a cloud catalog. The EU catalog is required and
    raises on failure; the US catalog is best-effort and returns None.
    """
    with _cache_lock:
        if source.key in _cache:
            return _cache[source.key]
        url = source.url(CATALOG)
        try:
            logger.info("Fetching OVH [%s] cloud catalog from %s", source.key, url)
            data = get_json(make_session(), url)
            if not isinstance(data, dict) or not data.get("addons"):
                raise ValueError("catalog has no addons")
        except Exception as exc:
            if source.required:
                raise RuntimeError(f"OVH [{source.key}] cloud catalog failed: {exc}") from exc
            logger.warning("Skipping OVH [%s] cloud catalog (best-effort): %s", source.key, exc)
            data = None
        _cache[source.key] = data
        return data


def _eu() -> Dict[str, Any]:
    data = _get_catalog(EU_SOURCE)
    assert data is not None  # required source raises instead
    return data


def _us() -> Optional[Dict[str, Any]]:
    return _get_catalog(US_SOURCE)


def fetch_ai() -> List[Dict[str, Any]]:
    return parse_ai(_eu())


def fetch_storage() -> List[Dict[str, Any]]:
    return parse_storage(_eu(), _us())


def fetch_object_storage() -> List[Dict[str, Any]]:
    return parse_object_storage(_eu(), _us())


def fetch_databases() -> List[Dict[str, Any]]:
    return parse_databases(_eu(), _us())


FETCHERS = {
    "ai": fetch_ai,
    "storage": fetch_storage,
    "object-storage": fetch_object_storage,
    "databases": fetch_databases,
}


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Fetch OVHcloud AI / storage / object storage / database pricing")
    parser.add_argument("--out-dir", required=True, type=Path, help="directory for ovh.<category>.raw.json files")
    parser.add_argument("--category", choices=sorted(FETCHERS), action="append",
                        help="category to fetch (repeatable; default: all)")
    args = parser.parse_args(argv)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    ok = True
    for cat in args.category or sorted(FETCHERS):
        try:
            recs = FETCHERS[cat]()
        except Exception as exc:
            logger.error("%s: %s", cat, exc)
            ok = False
            continue
        path = args.out_dir / f"ovh.{cat}.raw.json"
        path.write_text(json.dumps(recs, indent=2, ensure_ascii=False), encoding="utf-8")
        logger.info("%s: %d records -> %s", cat, len(recs), path)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

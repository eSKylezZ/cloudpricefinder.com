#!/usr/bin/env python3
"""
OVHcloud Fetcher for CloudPriceFinder v3.

Uses the public OVH catalog API (no authentication required), once per
catalog source (host + subsidiary):
    EU (required):    https://eu.api.ovh.com/v1/order/catalog/public/<catalog>?ovhSubsidiary=IE
    US (best-effort): https://api.us.ovhcloud.com/v1/order/catalog/public/<catalog>?ovhSubsidiary=US
where <catalog> is cloud, baremetalServers, eco or vps.

The price currency is read from each catalog's locale.currencyCode (EUR for
IE, USD for US) and converted to USD only when needed. OVHcloud US is a
separate legal entity: from the US catalogs only offers located in US
datacenters (Vint Hill VA, Hillsboro OR) are kept — the US catalogs also
resell EU/CA/APAC datacenters, which the EU catalogs already cover.

Every record carries regionPricing {region: hourly_usd} for the regions it
covers, so when aggregate.merge_instances folds an EU and a US record of the
same instance type together, each region keeps its own price. EU records are
emitted first, so the headline price stays the EU one.

API structure note:
    Despite the task description referencing a "plans[]" array with per-plan pricings
    using ISO 8601 duration strings, the actual OVH catalog API stores compute instances
    in the "addons[]" array. Each addon has:
      - planCode: e.g. "b3-8.consumption" or "b3-8.consumption.3AZ"
      - blobs.technical.name: canonical instance name, e.g. "b3-8"
      - blobs.technical.cpu.cores: vCPU count
      - blobs.technical.memory.size: RAM in GiB
      - pricings[].intervalUnit: "hour" (on-demand) or "month" (monthly); the US
        catalog uses "none" with description "hourly prices" / "monthly prices"
      - pricings[].price: in 1/100,000,000 units of locale.currencyCode
      - configurations[name=region].values: Public Cloud regions (US catalog;
        absent on some addons, which are then sold in every catalog region)

    OVH does not publish per-instance commitment/reserved pricing via this API.
    On-demand (hourly/monthly) pricing only.

Usage:
    python scripts/fetch_ovh.py [--output PATH]
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

import requests

# ---------------------------------------------------------------------------
# Repo root import setup
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.currency_converter import convert_currency
from scripts.utils.data_validator import validate_instance_data
from scripts.utils.http_client import HOURS_PER_MONTH, get_json, make_session

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fetch_ovh")

# One timestamp per run, so records only change when prices do.
_RUN_TIMESTAMP = datetime.now(timezone.utc).isoformat()

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CatalogSource:
    """One OVH catalog API host + subsidiary."""
    key: str                 # "eu" / "us" — used in logs and raw.catalogSource
    host: str                # API base, without trailing slash
    subsidiary: str          # ovhSubsidiary query parameter
    default_currency: str    # used only if the catalog omits locale.currencyCode
    required: bool           # failure aborts the run (EU) or is logged and skipped (US)
    # Keep only offers located in these region codes (None = keep everything).
    region_filter: Optional[FrozenSet[str]] = None

    def url(self, catalog: str) -> str:
        return f"{self.host}/v1/order/catalog/public/{catalog}?ovhSubsidiary={self.subsidiary}"


US_REGION_CODES: FrozenSet[str] = frozenset({"US-EAST-VA", "US-WEST-OR"})

EU_SOURCE = CatalogSource(
    key="eu", host="https://eu.api.ovh.com", subsidiary="IE",
    default_currency="EUR", required=True,
)
US_SOURCE = CatalogSource(
    key="us", host="https://api.us.ovhcloud.com", subsidiary="US",
    default_currency="USD", required=False, region_filter=US_REGION_CODES,
)
CATALOG_SOURCES: Tuple[CatalogSource, ...] = (EU_SOURCE, US_SOURCE)

# Back-compat aliases (EU catalog URLs)
OVH_CLOUD_URL = EU_SOURCE.url("cloud")
OVH_BM_URL = EU_SOURCE.url("baremetalServers")
OVH_ECO_URL = EU_SOURCE.url("eco")
OVH_VPS_URL = EU_SOURCE.url("vps")

# OVH API: prices are in 1/100,000,000 units of the catalog currency
PRICE_FACTOR = 100_000_000

# Plan code prefixes to skip entirely (not compute instances)
_SKIP_PREFIXES = (
    "vps-ssd-",      # VPS product line
    "databases.",    # Managed databases
    "ai-",           # AI platform services
    "data-processing",
    "certification.",
    "quota-",
    "bandwidth_",
    "publicip.",
    "volume.",
    "cloud.credit",
    "snapshot.",
)

# Family mapping: checked in insertion order; first prefix match wins
_FAMILY_PREFIXES: List[Tuple[str, str]] = [
    # GPU families
    ("a10-",     "gpu"),
    ("a100-",    "gpu"),
    ("g1-",      "gpu"),
    ("g2-",      "gpu"),
    ("g3-",      "gpu"),
    ("h100-",    "gpu"),
    ("h200-",    "gpu"),
    ("l4-",      "gpu"),
    ("l40s-",    "gpu"),
    ("rtx5000-", "gpu"),
    ("t1-",      "gpu"),   # Tesla V100
    ("t2-",      "gpu"),   # Tesla V100S
    # Compute families (matching the spec + discovered types)
    ("b2-",      "balanced"),
    ("b3-",      "balanced"),
    ("c2-",      "compute-optimized"),
    ("c3-",      "compute-optimized"),
    ("r2-",      "memory-optimized"),
    ("r3-",      "memory-optimized"),
    ("eg-",      "memory-optimized"),   # Extra-generous RAM
    ("i1-",      "storage-optimized"),
    ("sp-",      "storage-optimized"),  # Storage-performance
    ("hg-",      "high-performance"),
    ("d2-",      "sandbox"),
    ("s1-",      "sandbox"),
    ("bm-",      "bare-metal"),
]

# VPS datacenter code → location detail
_VPS_DC_LOCATIONS: Dict[str, Dict[str, str]] = {
    "GRA": {"code": "GRA", "name": "Gravelines (GRA)",  "country": "France",         "countryCode": "FR"},
    "SBG": {"code": "SBG", "name": "Strasbourg (SBG)",  "country": "France",         "countryCode": "FR"},
    "RBX": {"code": "RBX", "name": "Roubaix (RBX)",     "country": "France",         "countryCode": "FR"},
    "UK":  {"code": "UK1", "name": "London (UK1)",       "country": "United Kingdom", "countryCode": "GB"},
    "DE":  {"code": "DE1", "name": "Frankfurt (DE1)",    "country": "Germany",        "countryCode": "DE"},
    "WAW": {"code": "WAW", "name": "Warsaw (WAW)",       "country": "Poland",         "countryCode": "PL"},
    "BHS": {"code": "BHS", "name": "Beauharnois (BHS)", "country": "Canada",         "countryCode": "CA"},
    "SGP": {"code": "SGP", "name": "Singapore (SGP)",   "country": "Singapore",      "countryCode": "SG"},
    "SYD": {"code": "SYD", "name": "Sydney (SYD)",      "country": "Australia",      "countryCode": "AU"},
    # OVHcloud US VPS datacenters
    "US-EAST-VA": {"code": "US-EAST-VA", "name": "Vint Hill (US-EAST-VA)", "country": "United States", "countryCode": "US"},
    "US-WEST-OR": {"code": "US-WEST-OR", "name": "Hillsboro (US-WEST-OR)", "country": "United States", "countryCode": "US"},
}

# US region metadata (OVHcloud US). Public Cloud names them US-EAST-VA-1 /
# US-WEST-OR-1; dedicated servers use the datacenter codes vin / hil.
_US_REGIONS: Dict[str, Dict[str, str]] = {
    "US-EAST-VA": _VPS_DC_LOCATIONS["US-EAST-VA"],
    "US-WEST-OR": _VPS_DC_LOCATIONS["US-WEST-OR"],
}
_US_REGION_ALIASES: Dict[str, str] = {
    "US-EAST-VA-1": "US-EAST-VA",
    "US-WEST-OR-1": "US-WEST-OR",
    "vin": "US-EAST-VA",
    "hil": "US-WEST-OR",
    "US-EAST-VA": "US-EAST-VA",
    "US-WEST-OR": "US-WEST-OR",
}

# VPS product name prefix → family (first match wins)
_VPS_FAMILY_MAP: List[Tuple[str, str]] = [
    ("vps-starter-",   "sandbox"),
    ("vps-le-",        "entry-level"),
    ("vps-value-",     "entry-level"),
    ("vps-essential-", "general-purpose"),
    ("vps-comfort-",   "general-purpose"),
    ("vps-elite-",     "compute-optimized"),
    ("vps-2025-",      "general-purpose"),
]

# Eco server location suffix → datacenter metadata
_ECO_SUFFIX_LOCATIONS: List[Tuple[str, Dict[str, str]]] = [
    ("-sgp", {"code": "SGP", "name": "Singapore (SGP)", "country": "Singapore",  "countryCode": "SG"}),
    ("-mum", {"code": "MUM", "name": "Mumbai (MUM)",    "country": "India",       "countryCode": "IN"}),
    ("-syd", {"code": "SYD", "name": "Sydney (SYD)",    "country": "Australia",   "countryCode": "AU"}),
    ("-can", {"code": "BHS", "name": "Beauharnois (BHS)","country": "Canada",     "countryCode": "CA"}),
    ("-us",  {"code": "US-EAST-VA", "name": "Vint Hill (US-EAST-VA)", "country": "United States", "countryCode": "US"}),
]
_ECO_DEFAULT_LOCATION: Dict[str, str] = {
    "code": "RBX", "name": "Roubaix (RBX)", "country": "France", "countryCode": "FR"
}

# Eco commercial-name prefix → family (first match wins)
_ECO_FAMILY_MAP: List[Tuple[str, str]] = [
    ("KS-GAME",     "high-performance"),
    ("KS-STOR",     "storage-optimized"),
    ("KS-",         "entry-level"),
    ("RISE-GAME",   "high-performance"),
    ("RISE-STOR",   "storage-optimized"),
    ("RISE-",       "general-purpose"),
    ("ADVANCE-STOR","storage-optimized"),
    ("ADVANCE-",    "compute-optimized"),
    ("SYS-GAME",    "high-performance"),
    ("SYS-STOR",    "storage-optimized"),
    ("SYS-",        "high-performance"),
]

# OVH Public Cloud regions sold by the EU (IE) subsidiary — pricing is uniform
# across them. US regions are sold only by OVHcloud US (separate catalog, USD
# prices), so they are not listed here: otherwise the EU price would claim
# US-EAST-VA in regionPricing and shadow the real US price on merge.
OVH_REGIONS: List[Dict[str, str]] = [
    {"code": "GRA", "name": "Gravelines (GRA)",    "country": "France",         "countryCode": "FR"},
    {"code": "SBG", "name": "Strasbourg (SBG)",     "country": "France",         "countryCode": "FR"},
    {"code": "RBX", "name": "Roubaix (RBX)",        "country": "France",         "countryCode": "FR"},
    {"code": "UK1", "name": "London (UK1)",          "country": "United Kingdom", "countryCode": "GB"},
    {"code": "DE1", "name": "Frankfurt (DE1)",       "country": "Germany",        "countryCode": "DE"},
    {"code": "WAW", "name": "Warsaw (WAW)",          "country": "Poland",         "countryCode": "PL"},
    {"code": "BHS", "name": "Beauharnois (BHS)",     "country": "Canada",         "countryCode": "CA"},
    {"code": "YYZ", "name": "Toronto (YYZ)",         "country": "Canada",         "countryCode": "CA"},
    {"code": "SGP", "name": "Singapore (SGP)",       "country": "Singapore",      "countryCode": "SG"},
    {"code": "SYD", "name": "Sydney (SYD)",          "country": "Australia",      "countryCode": "AU"},
    {"code": "AP-SOUTHEAST-SIN", "name": "Singapore (AP-SOUTHEAST-SIN)",   "country": "Singapore",     "countryCode": "SG"},
    {"code": "CA-EAST-BHS",      "name": "Beauharnois (CA-EAST-BHS)",      "country": "Canada",        "countryCode": "CA"},
    {"code": "EU-WEST-PAR",      "name": "Paris (EU-WEST-PAR)",            "country": "France",        "countryCode": "FR"},
]

_REGION_CODES = [r["code"] for r in OVH_REGIONS]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _map_family(instance_name: str) -> str:
    """Map an instance name to a family string via prefix matching."""
    name_lower = instance_name.lower()
    for prefix, family in _FAMILY_PREFIXES:
        if name_lower.startswith(prefix):
            return family
    return "general-purpose"


def _extract_generation(instance_name: str) -> str:
    """Extract generation digit from instance name (e.g. 'b3-8' -> '3')."""
    m = re.match(r'^[a-z]+(\d+)-', instance_name.lower())
    return m.group(1) if m else "unknown"


def _should_skip(plan_code: str) -> bool:
    """Return True if this plan code should be excluded."""
    code_lower = plan_code.lower()
    return any(code_lower.startswith(p) for p in _SKIP_PREFIXES)


def _detect_os(plan_code: str, tech: Dict[str, Any]) -> str:
    """Return 'Windows' or 'Linux' based on plan code and technical metadata."""
    if plan_code.lower().startswith("win-") or "windows" in (tech.get("name") or "").lower():
        return "Windows"
    return "Linux"


def _catalog_currency(data: Dict[str, Any], default: str) -> str:
    """Currency of a catalog's prices, from locale.currencyCode (e.g. EUR, USD)."""
    code = ((data.get("locale") or {}).get("currencyCode") or "").strip().upper()
    return code or default


def _to_usd(amount: float, currency: str) -> float:
    """Convert a catalog amount to USD; a no-op for USD catalogs."""
    if currency == "USD":
        return amount
    return convert_currency(amount, currency, "USD")


def _is_hourly_pricing(p: Dict[str, Any]) -> bool:
    """
    True for an hourly consumption price.

    EU catalogs mark them intervalUnit="hour"; the US catalog uses
    intervalUnit="none" with description "hourly prices" (its monthly
    consumption prices are also "none", so the description decides).
    """
    if p.get("price", 0) <= 0:
        return False
    unit = p.get("intervalUnit")
    if unit == "hour":
        return True
    return (
        unit == "none"
        and "consumption" in (p.get("capacities") or [])
        and "hour" in (p.get("description") or "").lower()
    )


def _is_monthly_pricing(p: Dict[str, Any]) -> bool:
    if p.get("price", 0) <= 0:
        return False
    unit = p.get("intervalUnit")
    if unit == "month":
        return True
    return (
        unit == "none"
        and "consumption" in (p.get("capacities") or [])
        and "month" in (p.get("description") or "").lower()
    )


def _get_hourly_price(pricings: List[Dict[str, Any]]) -> Optional[float]:
    """Extract the hourly on-demand price (catalog currency) from pricings."""
    for p in pricings:
        if _is_hourly_pricing(p):
            return p["price"] / PRICE_FACTOR
    return None


def _get_monthly_price(pricings: List[Dict[str, Any]]) -> Optional[float]:
    """Extract the monthly price (catalog currency) from pricings."""
    for p in pricings:
        if _is_monthly_pricing(p):
            return p["price"] / PRICE_FACTOR
    return None


# Back-compat names
_get_hourly_price_eur = _get_hourly_price
_get_monthly_price_eur = _get_monthly_price


def _location_detail(info: Dict[str, str]) -> Dict[str, Any]:
    return {
        "code": info["code"],
        "city": info["name"],
        "country": info["country"],
        "countryCode": info["countryCode"],
        "region": info["code"],
    }


def _build_location_details(regions: Optional[Iterable[Dict[str, str]]] = None) -> List[Dict[str, Any]]:
    return [_location_detail(r) for r in (OVH_REGIONS if regions is None else regions)]


def _us_region_codes(values: Iterable[str]) -> List[str]:
    """Map catalog region/datacenter values to US region codes (others dropped)."""
    out: List[str] = []
    for v in values:
        code = _US_REGION_ALIASES.get(v)
        if code and code not in out:
            out.append(code)
    return sorted(out)


def _config_values(item: Dict[str, Any], *names: str) -> List[str]:
    """Values of the configuration on a plan/addon, trying `names` in order."""
    cfgs = {c.get("name"): c for c in item.get("configurations") or []}
    for name in names:
        if name in cfgs:
            return list(cfgs[name].get("values") or [])
    return []


# Location configurations, most specific first. On dedicated servers and VPS
# "region" is a macro area (e.g. "united_states"); on Public Cloud addons it
# lists the actual regions (e.g. "US-EAST-VA-1").
_LOCATION_CONFIGS = ("dedicated_datacenter", "vps_datacenter", "region")


def _set_regions(record: Dict[str, Any], codes: List[str]) -> None:
    """Replace a record's regions/locationDetails with the given US codes."""
    record["regions"] = list(codes)
    record["locationDetails"] = [_location_detail(_US_REGIONS[c]) for c in codes]


def _restrict_regions(record: Dict[str, Any], allowed: FrozenSet[str]) -> Optional[Dict[str, Any]]:
    """Keep only allowed regions; None when nothing is left."""
    regions = [r for r in record.get("regions") or [] if r in allowed]
    if not regions:
        return None
    record["regions"] = regions
    record["locationDetails"] = [
        d for d in record.get("locationDetails") or [] if d.get("region") in allowed
    ]
    return record


def _add_region_pricing(record: Dict[str, Any]) -> Dict[str, Any]:
    """regionPricing = this record's hourly USD price in every region it covers."""
    record["regionPricing"] = {r: record["priceUSD_hourly"] for r in record.get("regions") or []}
    return record


def _eco_family(commercial_name: str) -> str:
    for prefix, family in _ECO_FAMILY_MAP:
        if commercial_name.startswith(prefix):
            return family
    return "general-purpose"


def _eco_location(plan_code: str) -> Dict[str, str]:
    for suffix, loc in _ECO_SUFFIX_LOCATIONS:
        if plan_code.endswith(suffix):
            return loc
    return _ECO_DEFAULT_LOCATION


def _parse_ram_from_addon(addon_name: str) -> Optional[float]:
    """Parse GiB from addon name like 'ram-128g-ecc-2933-24rise07'."""
    m = re.match(r"^ram-(\d+)g-", addon_name)
    return float(m.group(1)) if m else None


def _get_eco_monthly_price(pricings: List[Dict[str, Any]]) -> Optional[float]:
    for p in pricings:
        if (
            p.get("mode") == "default"
            and p.get("intervalUnit") == "month"
            and "renew" in (p.get("capacities") or [])
            and p.get("price", 0) > 0
        ):
            return p["price"] / PRICE_FACTOR
    return None


def _get_eco_commitments(
    pricings: List[Dict[str, Any]], od_hourly_usd: float, currency: str = "EUR"
) -> List[Dict[str, Any]]:
    result = []
    for p in pricings:
        mode = p.get("mode", "")
        if mode not in ("upfront12", "upfront24"):
            continue
        if "renew" not in (p.get("capacities") or []):
            continue
        total = p.get("price", 0) / PRICE_FACTOR
        interval = p.get("interval", 0)
        if total <= 0 or interval <= 0:
            continue
        effective_hourly_usd = round(
            _to_usd(total / interval / HOURS_PER_MONTH, currency), 6
        )
        savings = round((1 - effective_hourly_usd / od_hourly_usd) * 100, 1) if od_hourly_usd > 0 else 0
        result.append({
            "term": "1yr" if mode == "upfront12" else "2yr",
            "payment": "all-upfront",
            "product": "reserved",
            "priceUSD_hourly": effective_hourly_usd,
            "effectiveHourlyUSD": effective_hourly_usd,
            "savingsVsOnDemandPct": savings,
        })
    return result


def _parse_eco_plan(
    plan: Dict[str, Any],
    products_map: Dict[str, Dict[str, Any]],
    currency: str = "EUR",
) -> Optional[Dict[str, Any]]:
    plan_code = (plan.get("planCode") or "").strip()
    if not plan_code:
        return None

    prod = products_map.get(plan.get("product") or "") or {}
    server = ((prod.get("blobs") or {}).get("technical") or {}).get("server") or {}

    cpu = server.get("cpu") or {}
    cores = cpu.get("cores")
    sockets = cpu.get("number", 1)
    if not cores:
        return None
    vcpu = int(cores) * int(sockets)

    # RAM from default memory addon name
    mem_fam = next((f for f in (plan.get("addonFamilies") or []) if f.get("name") == "memory"), None)
    memory_gib: Optional[float] = None
    if mem_fam and mem_fam.get("default"):
        memory_gib = _parse_ram_from_addon(mem_fam["default"])
    if memory_gib is None:
        return None

    monthly_orig = _get_eco_monthly_price(plan.get("pricings") or [])
    if monthly_orig is None or monthly_orig <= 0:
        return None

    monthly_usd = round(_to_usd(monthly_orig, currency), 4)
    hourly_orig = monthly_orig / HOURS_PER_MONTH
    hourly_usd = round(_to_usd(hourly_orig, currency), 6)

    commercial = ((plan.get("blobs") or {}).get("commercial") or {})
    commercial_name = (commercial.get("name") or "").strip()
    cpu_model = cpu.get("model") or ""
    invoice_name = (plan.get("invoiceName") or "").strip()
    range_name = (server.get("range") or "").lower()
    loc = _eco_location(plan_code)

    return {
        "provider": "ovh",
        "type": "dedicated-server",
        "instanceType": plan_code,
        "vCPU": vcpu,
        "memoryGiB": memory_gib,
        "architecture": "x86_64",
        "family": _eco_family(commercial_name) if commercial_name else "general-purpose",
        "generation": "unknown",
        "priceUSD_hourly": hourly_usd,
        "priceUSD_monthly": monthly_usd,
        "originalPrice": {
            "hourly": round(hourly_orig, 8),
            "monthly": round(monthly_orig, 6),
            "currency": currency,
        },
        "regions": [loc["code"]],
        "locationDetails": [{
            "code": loc["code"],
            "city": loc["name"],
            "country": loc["country"],
            "countryCode": loc["countryCode"],
            "region": loc["code"],
        }],
        "commitments": _get_eco_commitments(plan.get("pricings") or [], hourly_usd, currency),
        "source": "ovh_eco_catalog_api",
        "description": invoice_name or f"OVHcloud {commercial_name or plan_code} ({cpu_model})",
        "lastUpdated": _RUN_TIMESTAMP,
        "raw": {
            "planCode": plan_code,
            "invoiceName": invoice_name,
            "cpuModel": cpu_model,
            "commercialName": commercial_name,
            "range": range_name,
        },
    }


def _vps_family(product_name: str) -> str:
    for prefix, family in _VPS_FAMILY_MAP:
        if product_name.startswith(prefix):
            return family
    return "general-purpose"


def _parse_vps_plan(
    plan: Dict[str, Any],
    products_map: Dict[str, Dict[str, Any]],
    currency: str = "EUR",
) -> Optional[Dict[str, Any]]:
    """
    Parse a single VPS plan into a CloudInstance record.

    Specs live in the linked product blob. Multiple plans may share a product
    (promotional/discount variants); callers should pre-select one canonical
    plan per product before calling this function.
    """
    plan_code = (plan.get("planCode") or "").strip()
    if not plan_code:
        return None

    prod = products_map.get(plan.get("product") or "") or {}
    tech = (prod.get("blobs") or {}).get("technical") or {}

    vcpu = (tech.get("cpu") or {}).get("cores")
    if not vcpu:
        return None
    vcpu = int(vcpu)

    memory_gib = (tech.get("memory") or {}).get("size")
    if not memory_gib:
        return None
    memory_gib = float(memory_gib)

    disks = (tech.get("storage") or {}).get("disks") or []
    disk_size_gb = float(disks[0]["capacity"]) if disks else None
    disk_tech = (disks[0].get("technology") or "").lower() if disks else None

    monthly_orig = _get_eco_monthly_price(plan.get("pricings") or [])
    if monthly_orig is None or monthly_orig <= 0:
        return None

    monthly_usd = round(_to_usd(monthly_orig, currency), 4)
    hourly_orig = monthly_orig / HOURS_PER_MONTH
    hourly_usd = round(_to_usd(hourly_orig, currency), 6)

    # Regions from vps_datacenter configuration
    dc_cfg = next(
        (c for c in (plan.get("configurations") or []) if c.get("name") == "vps_datacenter"),
        None,
    )
    dc_codes: List[str] = (dc_cfg.get("values") or []) if dc_cfg else []
    region_codes: List[str] = []
    location_details: List[Dict[str, Any]] = []
    for code in dc_codes:
        loc = _VPS_DC_LOCATIONS.get(code)
        if loc:
            region_codes.append(loc["code"])
            location_details.append({
                "code": loc["code"],
                "city": loc["name"],
                "country": loc["country"],
                "countryCode": loc["countryCode"],
                "region": loc["code"],
            })
    if not region_codes:
        region_codes = ["GRA"]
        location_details = [{
            "code": "GRA", "city": "Gravelines (GRA)",
            "country": "France", "countryCode": "FR", "region": "GRA",
        }]

    prod_name = plan.get("product") or plan_code
    invoice_name = (plan.get("invoiceName") or "").strip()

    record: Dict[str, Any] = {
        "provider": "ovh",
        "type": "cloud-server",
        "instanceType": plan_code,
        "vCPU": vcpu,
        "memoryGiB": memory_gib,
        "architecture": "x86_64",
        "family": _vps_family(prod_name),
        "generation": "unknown",
        "priceUSD_hourly": hourly_usd,
        "priceUSD_monthly": monthly_usd,
        "originalPrice": {
            "hourly": round(hourly_orig, 8),
            "monthly": round(monthly_orig, 6),
            "currency": currency,
        },
        "regions": region_codes,
        "locationDetails": location_details,
        "commitments": _get_eco_commitments(plan.get("pricings") or [], hourly_usd, currency),
        "source": "ovh_vps_catalog_api",
        "description": invoice_name or f"OVHcloud VPS {plan_code}",
        "lastUpdated": _RUN_TIMESTAMP,
        "raw": {
            "planCode": plan_code,
            "invoiceName": invoice_name,
            "product": prod_name,
        },
    }
    if disk_size_gb is not None:
        record["diskSizeGB"] = disk_size_gb
    if disk_tech:
        record["diskType"] = disk_tech
    return record


def _parse_cloud_addon(
    addon: Dict[str, Any],
    monthly_addon: Optional[Dict[str, Any]],
    currency: str = "EUR",
) -> Optional[Dict[str, Any]]:
    """
    Parse a single OVH cloud addon into a v3 CloudInstance record.
    Returns None if required fields are missing or price is invalid.
    """
    plan_code = (addon.get("planCode") or "").strip()
    if not plan_code or _should_skip(plan_code):
        return None

    blobs = addon.get("blobs") or {}
    tech = blobs.get("technical") or {}
    if not tech:
        return None

    # Canonical instance name (e.g. "b3-8", "a100-180")
    instance_name = (tech.get("name") or "").strip()
    if not instance_name:
        # Fall back: strip suffix from planCode
        instance_name = plan_code.split(".")[0]

    cpu = tech.get("cpu") or {}
    vcpu = cpu.get("cores")
    if not vcpu:
        return None
    vcpu = int(vcpu)

    memory = tech.get("memory") or {}
    memory_gib = memory.get("size")
    if not memory_gib:
        return None
    memory_gib = float(memory_gib)

    # Storage (optional)
    disk_type: Optional[str] = None
    disk_size_gb: Optional[float] = None
    storage = tech.get("storage") or {}
    disks = storage.get("disks") or []
    if disks:
        d0 = disks[0]
        raw_tech = (d0.get("technology") or "").strip().lower()
        if raw_tech:
            disk_type = raw_tech
        cap = d0.get("capacity")
        if cap is not None:
            disk_size_gb = float(cap)

    # GPU (optional)
    gpu_info: Optional[Dict[str, Any]] = None
    gpu_raw = tech.get("gpu") or {}
    if gpu_raw:
        gpu_count = gpu_raw.get("number")
        gpu_model = gpu_raw.get("model") or ""
        gpu_mem_gib = (gpu_raw.get("memory") or {}).get("size")
        if gpu_count and gpu_model:
            entry: Dict[str, Any] = {"count": int(gpu_count), "type": str(gpu_model)}
            if gpu_mem_gib is not None:
                entry["memoryGiB"] = int(gpu_mem_gib)
            gpu_info = entry

    # Pricing
    od_orig = _get_hourly_price(addon.get("pricings") or [])
    if od_orig is None or od_orig <= 0:
        return None

    od_usd = round(_to_usd(od_orig, currency), 6)

    # Monthly price: from dedicated monthly addon if available, else derive
    monthly_orig: Optional[float] = None
    if monthly_addon:
        monthly_orig = _get_monthly_price(monthly_addon.get("pricings") or [])
    if monthly_orig is None:
        monthly_orig = od_orig * HOURS_PER_MONTH
    monthly_usd = round(_to_usd(monthly_orig, currency), 4)

    os_type = _detect_os(plan_code, tech)
    family = _map_family(instance_name)
    generation = _extract_generation(instance_name)
    invoice_name = (addon.get("invoiceName") or "").strip()

    record: Dict[str, Any] = {
        "provider": "ovh",
        "type": "cloud-server",
        "instanceType": instance_name,
        "operatingSystem": os_type,
        "vCPU": vcpu,
        "memoryGiB": memory_gib,
        "architecture": "x86_64",
        "family": family,
        "generation": generation,
        "priceUSD_hourly": od_usd,
        "priceUSD_monthly": monthly_usd,
        "originalPrice": {
            "hourly": round(od_orig, 8),
            "monthly": round(monthly_orig, 6),
            "currency": currency,
        },
        "regions": list(_REGION_CODES),
        "locationDetails": _build_location_details(),
        "commitments": [],
        "source": "ovh_cloud_catalog_api",
        "description": invoice_name or f"OVHcloud {instance_name}",
        "lastUpdated": _RUN_TIMESTAMP,
        "raw": {
            "planCode": plan_code,
            "invoiceName": invoice_name,
        },
    }

    if disk_type:
        record["diskType"] = disk_type
    if disk_size_gb is not None:
        record["diskSizeGB"] = disk_size_gb
    if gpu_info:
        record["gpu"] = gpu_info

    return record


def _parse_bm_plan(
    plan: Dict[str, Any],
    products_map: Dict[str, Dict[str, Any]],
    currency: str = "EUR",
) -> Optional[Dict[str, Any]]:
    """
    Parse a bare-metal server plan. Returns None if required specs are missing.

    OVH migrated bare-metal server specs: CPU is still in the linked product,
    but RAM is now a configurable addon — parsed from the default memory addon name.
    """
    plan_code = (plan.get("planCode") or "").strip()
    if not plan_code:
        return None

    prod = products_map.get(plan.get("product") or "") or {}
    server = ((prod.get("blobs") or {}).get("technical") or {}).get("server") or {}

    cpu = server.get("cpu") or {}
    cores_per_socket = cpu.get("cores")
    num_sockets = cpu.get("number", 1)
    if not cores_per_socket:
        return None
    vcpu = int(cores_per_socket) * int(num_sockets)

    # RAM from default memory addon name (API no longer embeds memory in product)
    mem_fam = next((f for f in (plan.get("addonFamilies") or []) if f.get("name") == "memory"), None)
    memory_gib: Optional[float] = None
    if mem_fam and mem_fam.get("default"):
        memory_gib = _parse_ram_from_addon(mem_fam["default"])
    if memory_gib is None:
        return None

    monthly_orig = _get_eco_monthly_price(plan.get("pricings") or [])
    if monthly_orig is None or monthly_orig <= 0:
        return None

    monthly_usd = round(_to_usd(monthly_orig, currency), 4)
    hourly_orig = monthly_orig / HOURS_PER_MONTH
    hourly_usd = round(_to_usd(hourly_orig, currency), 6)

    family = _map_family(plan_code)
    generation = _extract_generation(plan_code)
    cpu_model = cpu.get("model") or ""
    invoice_name = (plan.get("invoiceName") or "").strip()

    return {
        "provider": "ovh",
        "type": "dedicated-server",
        "instanceType": plan_code,
        "vCPU": vcpu,
        "memoryGiB": memory_gib,
        "architecture": "x86_64",
        "family": family,
        "generation": generation,
        "priceUSD_hourly": hourly_usd,
        "priceUSD_monthly": monthly_usd,
        "originalPrice": {
            "hourly": round(hourly_orig, 8),
            "monthly": round(monthly_orig, 6),
            "currency": currency,
        },
        "regions": list(_REGION_CODES),
        "locationDetails": _build_location_details(),
        "commitments": _get_eco_commitments(plan.get("pricings") or [], hourly_usd, currency),
        "source": "ovh_baremetal_catalog_api",
        "description": invoice_name or f"OVHcloud {plan_code} ({cpu_model})",
        "lastUpdated": _RUN_TIMESTAMP,
        "raw": {
            "planCode": plan_code,
            "invoiceName": invoice_name,
            "cpuModel": cpu_model,
            "numSockets": int(num_sockets),
        },
    }


# ---------------------------------------------------------------------------
# Main fetcher class
# ---------------------------------------------------------------------------

def _catalog_region_codes(items: Iterable[Dict[str, Any]], source: CatalogSource) -> List[str]:
    """Every allowed region a catalog's items list — the subsidiary's region list."""
    if source.region_filter is None:
        return []
    seen: List[str] = []
    for item in items:
        for code in _us_region_codes(_config_values(item, *_LOCATION_CONFIGS)):
            if code not in seen:
                seen.append(code)
    return sorted(c for c in seen if c in source.region_filter)


def _finalize(
    record: Optional[Dict[str, Any]],
    item: Dict[str, Any],
    source: CatalogSource,
    default_regions: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Apply a source's region rules and add regionPricing.

    EU records keep the regions their parser assigned. For a region-filtered
    source (US) the regions come from the item's own region/datacenter
    configuration (or the catalog-wide list when the item has none), limited
    to the filter; items located elsewhere are dropped.
    """
    if record is None:
        return None
    if source.region_filter is not None:
        values = _config_values(item, *_LOCATION_CONFIGS)
        codes = [c for c in _us_region_codes(values) if c in source.region_filter]
        if not codes and not values and default_regions:
            codes = list(default_regions)
        if not codes:
            return None
        _set_regions(record, codes)
        record.setdefault("raw", {})["ovhSubsidiary"] = source.subsidiary
    return _add_region_pricing(record)


def _products_map(data: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {p.get("name"): p for p in data.get("products") or []}


def parse_cloud_catalog(data: Dict[str, Any], source: CatalogSource = EU_SOURCE) -> List[Dict[str, Any]]:
    """
    Build instance records from a Public Cloud catalog.

    Instances live in addons[], not plans[]. We deduplicate by tech.name,
    preferring the canonical '{name}.consumption' planCode for each type.
    """
    currency = _catalog_currency(data, source.default_currency)
    addons = data.get("addons") or []
    logger.info(f"  [{source.key}] Cloud catalog: {len(addons)} total addons ({currency})")

    # Build lookup: (instance_name, os) -> {planCode -> addon}
    # Only include addons with tech.cpu + tech.memory + hourly pricing.
    # Windows variants share hardware with Linux; they are keyed separately.
    by_name: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = {}
    monthly_by_name: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for addon in addons:
        plan_code = (addon.get("planCode") or "").strip()
        if not plan_code or _should_skip(plan_code):
            continue

        blobs = addon.get("blobs") or {}
        tech = blobs.get("technical") or {}
        if not tech.get("cpu") or not tech.get("memory"):
            continue

        instance_name = (tech.get("name") or "").strip()
        if not instance_name:
            continue
        if _should_skip(instance_name):
            continue

        os_type = _detect_os(plan_code, tech)
        key: Tuple[str, str] = (instance_name, os_type)
        pricings = addon.get("pricings") or []

        # Collect hourly-priced addons
        if any(_is_hourly_pricing(p) for p in pricings):
            by_name.setdefault(key, {})[plan_code] = addon

        # Collect monthly-priced addons (for better monthly price accuracy)
        if any(_is_monthly_pricing(p) for p in pricings):
            # Prefer the .monthly.postpaid canonical form
            existing = monthly_by_name.get(key)
            if existing is None or ".monthly.postpaid" in plan_code:
                monthly_by_name[key] = addon

    logger.info(f"  [{source.key}] Cloud catalog: {len(by_name)} unique instance types found")

    default_regions = _catalog_region_codes(addons, source)
    if source.region_filter is not None:
        logger.info(f"  [{source.key}] Cloud catalog regions: {default_regions}")

    # For each unique (instance_name, os), pick the most canonical hourly addon.
    # Priority: exact '{name}.consumption' > any '.consumption' > shortest planCode
    instances: List[Dict[str, Any]] = []
    skipped = 0
    for (instance_name, os_type), code_map in by_name.items():
        canonical = f"{instance_name}.consumption"
        if canonical in code_map:
            chosen_addon = code_map[canonical]
        else:
            # Pick the shortest planCode that contains '.consumption'
            consumption_codes = [c for c in code_map if ".consumption" in c]
            if consumption_codes:
                chosen_code = min(consumption_codes, key=len)
            else:
                chosen_code = min(code_map, key=len)
            chosen_addon = code_map[chosen_code]

        monthly_addon = monthly_by_name.get((instance_name, os_type))
        record = _finalize(
            _parse_cloud_addon(chosen_addon, monthly_addon, currency),
            chosen_addon, source, default_regions,
        )
        if record is None:
            skipped += 1
        else:
            instances.append(record)

    logger.info(f"  [{source.key}] Cloud catalog: built {len(instances)} instances, skipped {skipped} (unparseable or outside region filter)")
    return instances


def _parse_plan_catalog(
    data: Dict[str, Any],
    source: CatalogSource,
    label: str,
    parser: Any,
    plans: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    currency = _catalog_currency(data, source.default_currency)
    all_plans = data.get("plans") or []
    products_map = _products_map(data)
    logger.info(
        f"  [{source.key}] {label} catalog: {len(all_plans)} plans, "
        f"{len(products_map)} products ({currency})"
    )
    instances: List[Dict[str, Any]] = []
    skipped = 0
    for plan in all_plans if plans is None else plans:
        record = _finalize(parser(plan, products_map, currency), plan, source)
        if record is None:
            skipped += 1
        else:
            instances.append(record)
    logger.info(f"  [{source.key}] {label} catalog: built {len(instances)} instances, skipped {skipped} (unparseable or outside region filter)")
    return instances


def parse_bm_catalog(data: Dict[str, Any], source: CatalogSource = EU_SOURCE) -> List[Dict[str, Any]]:
    """
    Bare-metal dedicated server plans. Specs are in products[] linked via
    plan.product; plans missing memory data are skipped.
    """
    return _parse_plan_catalog(data, source, "Bare-metal", _parse_bm_plan)


def parse_eco_catalog(data: Dict[str, Any], source: CatalogSource = EU_SOURCE) -> List[Dict[str, Any]]:
    """
    Eco-server plans (Kimsufi / RISE / ADVANCE / SYS lines). CPU lives in the
    linked product, RAM in the plan's default memory addon name. Monthly +
    1yr/2yr upfront commitment pricing are both captured.
    """
    return _parse_plan_catalog(data, source, "Eco", _parse_eco_plan)


_VPS_PROMO_MARKERS = ("-10percent", "degressivity", "vps-2020v2")


def parse_vps_catalog(data: Dict[str, Any], source: CatalogSource = EU_SOURCE) -> List[Dict[str, Any]]:
    """
    VPS plans. Many plans are promotional variants of the same product; we
    pick one canonical plan per product (preferring planCode == productName,
    then the shortest non-promotional code). 'vps-2020v2-' products are
    promotional bundles of legacy plan codes and are skipped.

    For a region-filtered source, plans not sold in an allowed datacenter
    are dropped before the canonical choice (the US catalog also lists
    -ca / -eu variants of each product).
    """
    candidates = data.get("plans") or []
    if source.region_filter is not None:
        allowed = source.region_filter
        candidates = [
            p for p in candidates
            if any(c in allowed for c in _us_region_codes(_config_values(p, "vps_datacenter")))
        ]

    canonical: Dict[str, Dict[str, Any]] = {}
    for plan in candidates:
        prod_name = plan.get("product") or ""
        plan_code = (plan.get("planCode") or "").strip()
        if not plan_code or not prod_name:
            continue
        if any(m in plan_code for m in _VPS_PROMO_MARKERS) or any(m in prod_name for m in _VPS_PROMO_MARKERS):
            continue
        existing = canonical.get(prod_name)
        if existing is None:
            canonical[prod_name] = plan
        elif plan_code == prod_name:
            # Exact match wins immediately
            canonical[prod_name] = plan
        elif plan_code != prod_name and len(plan_code) < len(existing.get("planCode", "")):
            canonical[prod_name] = plan

    return _parse_plan_catalog(data, source, "VPS", _parse_vps_plan, list(canonical.values()))


# (catalog API name, log label, parser)
_CATALOGS: Tuple[Tuple[str, str, Any], ...] = (
    ("cloud", "cloud", parse_cloud_catalog),
    ("baremetalServers", "bare-metal", parse_bm_catalog),
    ("eco", "eco", parse_eco_catalog),
    ("vps", "VPS", parse_vps_catalog),
)


class OVHFetcher:
    def __init__(self, sources: Tuple[CatalogSource, ...] = CATALOG_SOURCES) -> None:
        self.session = make_session()
        self.sources = sources

    def _get_catalog(self, source: CatalogSource, catalog: str) -> Dict[str, Any]:
        url = source.url(catalog)
        logger.info(f"Fetching OVH [{source.key}] {catalog} catalog from {url}...")
        data = get_json(self.session, url)
        if not isinstance(data, dict):
            raise ValueError(f"Unexpected response type: {type(data)}")
        return data

    def _fetch(self, source: CatalogSource, catalog: str, parser: Any) -> List[Dict[str, Any]]:
        return parser(self._get_catalog(source, catalog), source)

    def fetch_all(self) -> List[Dict[str, Any]]:
        """
        Fetch every catalog from every source and combine.

        Required sources (EU) are fetched first so their records — and their
        headline prices — come first when aggregate merges same-type records.
        A failed required catalog aborts the run; a failed optional (US)
        catalog is logged and skipped so it never blocks EU data.
        """
        instances: List[Dict[str, Any]] = []
        failed: List[str] = []

        for source in self.sources:
            if failed and not source.required:
                break  # the run is going to fail anyway
            for catalog, label, parser in _CATALOGS:
                try:
                    instances.extend(self._fetch(source, catalog, parser))
                except Exception as exc:
                    if source.required:
                        logger.error(f"Failed to fetch OVH [{source.key}] {label} catalog: {exc}")
                        failed.append(label)
                    else:
                        logger.warning(
                            f"Skipping OVH [{source.key}] {label} catalog (best-effort): {exc}"
                        )

        if failed:
            # Publishing the remaining catalogs would silently drop whole
            # product lines; fail so the pipeline keeps the last good data.
            raise RuntimeError(f"OVH catalog(s) failed: {', '.join(failed)}")

        by_source: Dict[str, int] = {}
        for inst in instances:
            key = (inst.get("raw") or {}).get("ovhSubsidiary", EU_SOURCE.subsidiary)
            by_source[key] = by_source.get(key, 0) + 1
        logger.info(f"Total OVH instances fetched: {len(instances)} {by_source}")
        return instances


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _validate_output(instances: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Validate each instance and return only valid ones."""
    valid = []
    for inst in instances:
        if validate_instance_data(inst):
            valid.append(inst)
        else:
            logger.warning(f"Dropping invalid instance: {inst.get('instanceType', 'unknown')}")
    return valid


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="OVHcloud pricing fetcher (CloudPriceFinder v3)")
    parser.add_argument(
        "--output",
        default="data/providers/ovh.raw.json",
        help="Output JSON file path (default: data/providers/ovh.raw.json)",
    )
    args = parser.parse_args(argv)

    logger.info("=== OVH Fetcher (CloudPriceFinder v3) ===")
    logger.info(f"Timestamp: {datetime.now(timezone.utc).isoformat()}")

    fetcher = OVHFetcher()
    instances = fetcher.fetch_all()

    if not instances:
        logger.error("No instances collected — aborting")
        return 1

    valid = _validate_output(instances)
    logger.info(f"Valid instances: {len(valid)}/{len(instances)}")

    if len(valid) < 30:
        logger.error(f"Too few valid instances ({len(valid)}), expected >=30")
        return 1

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(valid, f, indent=2, ensure_ascii=False)
    logger.info(f"Wrote {len(valid)} instances to {out_path}")

    # Summary
    by_family: Dict[str, int] = {}
    by_type: Dict[str, int] = {}
    for inst in valid:
        fam = inst.get("family", "unknown")
        by_family[fam] = by_family.get(fam, 0) + 1
        t = inst.get("type", "unknown")
        by_type[t] = by_type.get(t, 0) + 1

    logger.info("Summary by family:")
    for k, v in sorted(by_family.items()):
        logger.info(f"  {k}: {v}")
    logger.info("Summary by type:")
    for k, v in sorted(by_type.items()):
        logger.info(f"  {k}: {v}")

    with_commitments = sum(1 for i in valid if i.get("commitments"))
    logger.info(
        f"Instances with commitments: {with_commitments}/{len(valid)} "
        f"(OVH does not publish per-instance commitment pricing)"
    )

    return 0


# ---------------------------------------------------------------------------
# Orchestrator compatibility
# ---------------------------------------------------------------------------

def fetch_ovh_data() -> List[Dict[str, Any]]:
    """Entry point for the orchestrator."""
    fetcher = OVHFetcher()
    instances = fetcher.fetch_all()
    return _validate_output(instances)


if __name__ == "__main__":
    sys.exit(main())

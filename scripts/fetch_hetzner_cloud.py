#!/usr/bin/env python3
"""
Hetzner fetcher for CloudPriceFinder v3: cloud servers, dedicated root servers
and the Server Auction. Keyless: no API token is needed or read.

Sources (all public, no authentication):

1. Hetzner Price API  https://website-price-api.hetzner.com/  (its root serves
   the OpenAPI spec). ``GET /api/v1/products/{productId}`` returns, per
   datacenter (NBG1, FSN1, HEL1, ASH, HIL, SIN), net (excl. VAT) ``hourly`` /
   ``monthly`` / ``setup`` prices in EUR **and** in USD. Product IDs such as
   ``CLOUD_140`` or ``ROBOT_1719`` are opaque, so names and specs come from:

2. The plan pages, which embed the price API key on every plan, e.g.
   ``product-key="CLOUD_140+CLOUD_21"`` (server + primary IPv4 add-on):
       https://www.hetzner.com/cloud/cost-optimized/        CX (x86) / CAX (Arm)
       https://www.hetzner.com/cloud/regular-performance/   CPX
       https://www.hetzner.com/cloud/general-purpose/       CCX (dedicated vCPU)
       https://www.hetzner.com/dedicated-rootserver/matrix-{ax,ex,sx,dell}/
       https://www.hetzner.com/dedicated-rootserver/matrix-gpu/   GEX GPU servers
   Specs (and, for cloud plans, the locations a plan is sold in) are joined
   with the API prices by product ID. The API quotes every datacenter for
   every product, even where a plan is not sold, so a record's regions are the
   page's locations intersected with the API's active datacenters.

3. Server Auction  https://www.hetzner.com/_resources/app/data/app/live_data_sb.json
   (full specs, EUR + USD hourly/monthly/setup per server). One record per
   auction server; the list changes daily, which is fine for a nightly feed.

Pricing decisions
-----------------
* Currency: Hetzner publishes a native USD list price for every product in
  every datacenter (what an account billed in USD pays), so ``priceUSD_*`` and
  ``regionPricing`` use those USD prices everywhere, with no EUR->USD
  conversion. ``originalPrice`` keeps the EUR list price of the headline
  location for reference. EUR->USD conversion is only a fallback for a
  datacenter entry that lacks a USD price (none do today).
* Primary IPv4: the pages show server + primary IPv4 (cloud €0.50/mo,
  dedicated €1.70/mo). The API prices the server and the IPv4 add-on as
  separate products, and IPv4 is optional (IPv6-only servers are allowed), so
  records carry the **server price excluding the primary IPv4**. The add-on
  price is stated in the description and in ``raw.ipv4MonthlyUSD``. Auction
  prices are likewise server-only (``Prices``; the IPv4 is ``IPPrices``).
* Setup fees (dedicated servers) go to ``raw.setupFeeUSD`` / ``raw.setupFeeEUR``;
  no dataset-wide field exists for them.
* Plans marked "not available" on the page are kept (like fetch_contabo keeps
  sold-out plans), with ``raw.notAvailable = true`` and a note in the description.
* Headline price = cheapest location (native USD hourly); ``regionPricing``
  maps every location to its hourly USD price.

Usage:
    python scripts/fetch_hetzner_cloud.py [--output PATH]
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
from typing import Any, Dict, List, Optional, Tuple

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.currency_converter import convert_currency  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH, USER_AGENT, get_json, make_session, redact  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("fetch_hetzner_cloud")

PROVIDER = "hetzner"
PRICE_API = "https://website-price-api.hetzner.com/api/v1"
SITE = "https://www.hetzner.com"
CLOUD_PAGES = {
    "cost-optimized": f"{SITE}/cloud/cost-optimized/",
    "regular-performance": f"{SITE}/cloud/regular-performance/",
    "general-purpose": f"{SITE}/cloud/general-purpose/",
}
# Plan tables on the general-purpose page are dedicated vCPU (CCX); the others shared.
PAGE_CPU_TYPE = {"cost-optimized": "shared", "regular-performance": "shared", "general-purpose": "dedicated"}
DEDICATED_PAGES = {
    "ax": f"{SITE}/dedicated-rootserver/matrix-ax/",
    "ex": f"{SITE}/dedicated-rootserver/matrix-ex/",
    "sx": f"{SITE}/dedicated-rootserver/matrix-sx/",
    "dell": f"{SITE}/dedicated-rootserver/matrix-dell/",
}
GPU_PAGE = f"{SITE}/dedicated-rootserver/matrix-gpu/"
AUCTION_URL = f"{SITE}/_resources/app/data/app/live_data_sb.json"
AUCTION_PAGE = f"{SITE}/sb/"

MIN_CLOUD_PLANS = 15
MIN_DEDICATED = 8
MIN_AUCTION = 10
REQUEST_PAUSE = 0.2  # seconds between Price API product calls (politeness)

KNOWN_LOCATIONS: Dict[str, Dict[str, str]] = {
    "fsn1": {"city": "Falkenstein", "country": "Germany", "countryCode": "DE", "region": "eu-central"},
    "nbg1": {"city": "Nuremberg", "country": "Germany", "countryCode": "DE", "region": "eu-central"},
    "hel1": {"city": "Helsinki", "country": "Finland", "countryCode": "FI", "region": "eu-central"},
    "ash": {"city": "Ashburn, VA", "country": "United States", "countryCode": "US", "region": "us-east"},
    "hil": {"city": "Hillsboro, OR", "country": "United States", "countryCode": "US", "region": "us-west"},
    "sin": {"city": "Singapore", "country": "Singapore", "countryCode": "SG", "region": "ap-southeast"},
}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _get_text(session: requests.Session, url: str, max_retries: int = 3, backoff: float = 5.0) -> str:
    """GET an HTML page with the same retry policy as http_client.get_json."""
    for attempt in range(1, max_retries + 1):
        try:
            r = session.get(url, timeout=60, headers={"Accept": "text/html"})
            r.raise_for_status()
            return r.text
        except requests.RequestException as exc:
            if attempt == max_retries:
                raise RuntimeError(f"Hetzner page {url} failed: {redact(exc)}") from None
            wait = backoff * (2 ** (attempt - 1))
            logger.warning(f"Attempt {attempt}/{max_retries} failed for {url}: {redact(exc)}. Retrying in {wait:.0f}s")
            time.sleep(wait)
    raise RuntimeError(f"Hetzner page {url} failed")


class PriceApi:
    """Price API client with a per-run product cache."""

    def __init__(self, session: requests.Session):
        self.session = session
        self.cache: Dict[str, Optional[Dict[str, Any]]] = {}

    def product(self, product_id: str) -> Optional[Dict[str, Any]]:
        if product_id not in self.cache:
            if self.cache and REQUEST_PAUSE:
                time.sleep(REQUEST_PAUSE)
            try:
                data = get_json(self.session, f"{PRICE_API}/products/{product_id}")
            except requests.HTTPError as exc:
                status = getattr(exc.response, "status_code", None)
                if status == 404:
                    logger.warning(f"Hetzner Price API: product {product_id} not found")
                    self.cache[product_id] = None
                    return None
                raise RuntimeError(f"Hetzner Price API {product_id} failed: {redact(exc)}") from None
            except (requests.RequestException, ValueError) as exc:
                raise RuntimeError(f"Hetzner Price API {product_id} failed: {redact(exc)}") from None
            if not isinstance(data, dict) or data.get("productId") != product_id:
                raise RuntimeError(f"Hetzner Price API {product_id}: unexpected response")
            self.cache[product_id] = data
        return self.cache[product_id]


# ---------------------------------------------------------------------------
# Price helpers
# ---------------------------------------------------------------------------

def _eur_to_usd_rate() -> float:
    rate = float(convert_currency(1.0, "EUR"))
    if not 0.5 < rate < 2.0:
        raise RuntimeError(f"Implausible EUR->USD rate {rate}")
    return rate


def _num(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f >= 0 else None


def product_prices(product: Optional[Dict[str, Any]], rate: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    """{location: {hourly, monthly, setup (USD), hourlyEUR, monthlyEUR, setupEUR, usdNative}} for active DCs.

    Location codes are lower-cased datacenter names ('fsn1', 'ash', ...) or 'all'.
    A missing USD price falls back to EUR x rate (``usdNative`` False).
    """
    out: Dict[str, Dict[str, Any]] = {}
    for loc in (product or {}).get("locations") or []:
        if not loc.get("active", True) or not loc.get("datacenter"):
            continue
        p = loc.get("prices") or {}
        entry: Dict[str, Any] = {"usdNative": True}
        for kind in ("hourly", "monthly", "setup"):
            cur = p.get(kind) or {}
            eur, usd = _num(cur.get("EUR")), _num(cur.get("USD"))
            if usd is None and eur is not None:
                if rate is None:
                    rate = _eur_to_usd_rate()
                usd = round(eur * rate, 6)
                entry["usdNative"] = False
            entry[kind] = usd
            entry[f"{kind}EUR"] = eur
        if entry["hourly"] is None and entry["monthly"] is None:
            continue
        if entry["hourly"] is None:
            entry["hourly"] = round(entry["monthly"] / HOURS_PER_MONTH, 6)
            entry["hourlyEUR"] = round(entry["monthlyEUR"] / HOURS_PER_MONTH, 6) if entry["monthlyEUR"] else None
        if entry["monthly"] is None:
            entry["monthly"] = round(entry["hourly"] * HOURS_PER_MONTH, 2)
            entry["monthlyEUR"] = round(entry["hourlyEUR"] * HOURS_PER_MONTH, 2) if entry["hourlyEUR"] else None
        out[str(loc["datacenter"]).lower()] = entry
    return out


def _addon_monthly_usd(api: PriceApi, product_id: Optional[str]) -> Optional[float]:
    if not product_id:
        return None
    try:
        prices = product_prices(api.product(product_id))
    except RuntimeError as exc:
        logger.warning(f"Hetzner: IPv4 add-on {product_id} price unavailable: {exc}")
        return None
    vals = [p["monthly"] for p in prices.values() if p.get("monthly")]
    return min(vals) if vals else None


def _location_details(codes: List[str]) -> List[Dict[str, Any]]:
    out = []
    for code in codes:
        meta = KNOWN_LOCATIONS.get(code) or {}
        out.append({
            "code": code,
            "city": meta.get("city", code),
            "country": meta.get("country", "Unknown"),
            "countryCode": meta.get("countryCode", ""),
            "region": meta.get("region", code),
        })
    return out


def _select_regions(page_locs: List[str], prices: Dict[str, Dict[str, Any]]) -> List[str]:
    """Page locations that the API prices; all API datacenters when the page names none."""
    api_locs = [loc for loc in prices if loc in KNOWN_LOCATIONS]
    if page_locs:
        return sorted(loc for loc in set(page_locs) if loc in prices)
    return sorted(api_locs)


def _base_record(
    *, rec_type: str, name: str, family: str, vcpu: int, memory_gib: float, disk_gb: Optional[float],
    prices: Dict[str, Dict[str, Any]], regions: List[str], source: str, description: str,
    fetched_at: str, tenancy: str, arch: str = "x86_64", raw: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    cheapest = min(regions, key=lambda loc: (prices[loc]["hourly"], loc))
    head = prices[cheapest]
    rec: Dict[str, Any] = {
        "provider": PROVIDER,
        "type": rec_type,
        "instanceType": name.lower(),
        "family": family,
        "architecture": arch,
        "vCPU": int(vcpu),
        "memoryGiB": float(memory_gib),
        "diskSizeGB": disk_gb,
        "priceUSD_hourly": round(head["hourly"], 6),
        "priceUSD_monthly": round(head["monthly"], 2),
        "originalPrice": {"hourly": head.get("hourlyEUR"), "monthly": head.get("monthlyEUR"), "currency": "EUR"},
        "regions": regions,
        "regionPricing": {loc: round(prices[loc]["hourly"], 6) for loc in regions},
        "locationDetails": _location_details(regions),
        "commitments": [],
        "source": source,
        "dataSource": "price-api",
        "description": description,
        "lastUpdated": fetched_at,
        "operatingSystem": "Linux",
        "tenancy": tenancy,
    }
    if disk_gb is None:
        del rec["diskSizeGB"]
    raw = dict(raw or {})
    raw["usdNative"] = all(prices[loc].get("usdNative", True) for loc in regions)
    setups = {loc: prices[loc].get("setup") for loc in regions if prices[loc].get("setup")}
    if setups:
        raw["setupFeeUSD"] = setups[cheapest] if cheapest in setups else min(setups.values())
        raw["setupFeeEUR"] = head.get("setupEUR")
    rec["raw"] = raw
    return rec


def _check_plausible(rec: Dict[str, Any]) -> Optional[str]:
    """Return a reason string if the record looks wrong, else None."""
    if not 0 < rec["vCPU"] <= 512:
        return f"vCPU {rec['vCPU']}"
    if not 0 < rec["memoryGiB"] <= 4096:
        return f"memoryGiB {rec['memoryGiB']}"
    if not 0.0005 <= rec["priceUSD_hourly"] <= 50:
        return f"hourly {rec['priceUSD_hourly']}"
    # Hetzner bills hourly up to a monthly cap, so monthly sits between
    # ~500 and ~HOURS_PER_MONTH hours' worth of the hourly rate.
    ratio = rec["priceUSD_monthly"] / rec["priceUSD_hourly"]
    if not 400 <= ratio <= HOURS_PER_MONTH + 10:
        return f"monthly/hourly ratio {ratio:.0f}"
    if rec["architecture"] not in ("x86_64", "arm64"):
        return f"architecture {rec['architecture']}"
    return None


def _split_key(key: str) -> Tuple[str, List[str]]:
    """'CLOUD_140+CLOUD_21' -> ('CLOUD_140', ['CLOUD_21'])."""
    parts = [p.strip() for p in (key or "").split("+") if p.strip()]
    return (parts[0] if parts else ""), parts[1:]


def _text(el: Any) -> str:
    return " ".join(el.get_text(" ", strip=True).split()) if el is not None else ""


def _first_num(text: str) -> Optional[float]:
    m = re.search(r"(\d+(?:[.,]\d+)?)", text or "")
    return float(m.group(1).replace(",", ".")) if m else None


# ---------------------------------------------------------------------------
# Cloud servers
# ---------------------------------------------------------------------------

def parse_cloud_page(html: str, page_key: str) -> List[Dict[str, Any]]:
    """Plan rows (specs + price API key + page locations). Raises if the layout changed."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select("div.cloud-matrix-product")
    if not rows:
        raise RuntimeError(f"Hetzner page {page_key}: no plan rows (div.cloud-matrix-product) — layout changed?")
    out = []
    for row in rows:
        def cell(cls: str) -> str:
            el = row.select_one(f".cell.{cls}")
            if el is None:
                raise RuntimeError(f"Hetzner page {page_key}: row without .{cls}")
            return _text(el)

        name = cell("name-cell")
        if not re.fullmatch(r"[A-Za-z]+\d+", name):
            raise RuntimeError(f"Hetzner page {page_key}: malformed plan name {name!r}")
        price_el = row.select_one(".month-price-cell [product-key]")
        if price_el is None:
            raise RuntimeError(f"Hetzner page {page_key}: {name} has no product-key")
        product_id, addons = _split_key(price_el["product-key"])
        locs: List[str] = []
        for pc in row.select(".product-details-container ho-price-container[location]"):
            if _split_key(pc.get("product-key", ""))[0] != product_id:
                continue  # traffic add-on prices
            locs.extend(x.strip().lower() for x in pc["location"].split(",") if x.strip() and x.strip() != "ALL")
        cpu_text = cell("cpu-cell")
        vcpu, mem, disk = _first_num(cpu_text), _first_num(cell("ram-cell")), _first_num(cell("drive-cell"))
        if not vcpu or not mem or not disk:
            raise RuntimeError(f"Hetzner page {page_key}: cannot parse specs for {name}")
        out.append({
            "name": name.lower(),
            "productId": product_id,
            "addonIds": addons,
            "vcpu": int(vcpu),
            "arm": "ampere" in cpu_text.lower(),
            "cpu_text": cpu_text,
            "memory_gb": mem,
            "disk_gb": disk,
            "locations": sorted(set(locs)),
            "notAvailable": "not-available" in (row.get("class") or []),
            "page": page_key,
        })
    return out


def _family(name: str, cpu_type: str) -> str:
    """'cx23' + shared -> 'cx-shared'; 'ccx13' + dedicated -> 'ccx-dedicated'."""
    prefix = re.match(r"[a-z]+", name.lower())
    return f"{prefix.group(0) if prefix else name.lower()}-{cpu_type}"


def build_cloud_records(rows: List[Dict[str, Any]], api: PriceApi, fetched_at: str) -> List[Dict[str, Any]]:
    records: Dict[str, Dict[str, Any]] = {}
    ipv4_cache: Dict[str, Optional[float]] = {}
    for row in rows:
        prices = product_prices(api.product(row["productId"]))
        regions = _select_regions(row["locations"], prices)
        if not regions:
            logger.warning(f"Hetzner cloud {row['name']}: no priced locations ({row['productId']}), skipped")
            continue
        addon = row["addonIds"][0] if row["addonIds"] else None
        if addon not in ipv4_cache:
            ipv4_cache[addon] = _addon_monthly_usd(api, addon)
        ipv4 = ipv4_cache[addon]
        cpu_type = PAGE_CPU_TYPE[row["page"]]
        brand = row["cpu_text"].split(" ", 1)[-1] if " " in row["cpu_text"] else ""
        desc = (f"Hetzner {row['name'].upper()} — {row['vcpu']} {cpu_type} vCPU"
                f"{f' ({brand})' if brand else ''}, {row['memory_gb']:g} GB RAM, {row['disk_gb']:g} GB NVMe. "
                "Hetzner USD list price excl. VAT, excl. primary IPv4"
                f"{f' (+${ipv4:.2f}/mo)' if ipv4 else ''}")
        if row["notAvailable"]:
            desc += "; currently not available to order"
        rec = _base_record(
            rec_type="cloud-server", name=row["name"], family=_family(row["name"], cpu_type),
            vcpu=row["vcpu"], memory_gib=row["memory_gb"], disk_gb=row["disk_gb"], prices=prices,
            regions=regions, source=CLOUD_PAGES[row["page"]], description=desc, fetched_at=fetched_at,
            tenancy="dedicated" if cpu_type == "dedicated" else "shared",
            arch="arm64" if row["arm"] else "x86_64",
            raw={"productId": row["productId"], "priceIncludesIPv4": False, "ipv4MonthlyUSD": ipv4,
                 "notAvailable": row["notAvailable"]},
        )
        reason = _check_plausible(rec)
        if reason:
            raise RuntimeError(f"Hetzner cloud: implausible values for {rec['instanceType']}: {reason}")
        records[rec["instanceType"]] = rec
    return list(records.values())


def fetch_cloud(session: requests.Session, api: PriceApi, fetched_at: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for key, url in CLOUD_PAGES.items():
        rows.extend(parse_cloud_page(_get_text(session, url), key))
    records = build_cloud_records(rows, api, fetched_at)
    logger.info(f"Hetzner cloud: {len(rows)} plan rows -> {len(records)} records")
    if len(records) < MIN_CLOUD_PLANS:
        raise RuntimeError(f"Hetzner cloud: too few plans ({len(records)} < {MIN_CLOUD_PLANS})")
    return records


# ---------------------------------------------------------------------------
# Dedicated root servers (matrix pages)
# ---------------------------------------------------------------------------

_WORD_CORES = {"dual": 2, "quad": 4, "hexa": 6, "octa": 8, "deca": 10, "dodeca": 12}


def parse_cores_threads(details: str) -> Tuple[Optional[int], Optional[int]]:
    """CPU-details text -> (cores, threads).

    '8-Performance-Cores + 12-Efficient-Cores Arrow Lake' -> (20, 20)
    '48-Core Genoa (Zen4) Simultaneous Multithreading'    -> (48, 96)
    'Octa-Core Phoenix 1 (Zen4) Simultaneous Multithreading' -> (8, 16)
    SMT / Hyper-Threading doubles threads (for hybrid CPUs only the P-cores).
    """
    t = details or ""
    smt = bool(re.search(r"(?i)multi-?threading|hyper-?threading", t))
    m = re.search(r"(?i)(\d+)\s*-?\s*Performance-?\s*Cores?\s*\+\s*(\d+)\s*-?\s*Efficien\w*-?\s*Cores?", t)
    if m:
        p, e = int(m.group(1)), int(m.group(2))
        return p + e, (2 * p + e) if smt else p + e
    m = re.search(r"(?i)\b(\d+)[\s-]*Cores?\b", t)
    cores = int(m.group(1)) if m else None
    if cores is None:
        m = re.search(r"(?i)\b(" + "|".join(_WORD_CORES) + r")-?Core", t)
        cores = _WORD_CORES[m.group(1).lower()] if m else None
    if cores is None:
        return None, None
    return cores, cores * 2 if smt else cores


_DISK_RE = re.compile(r"(\d+)\s*x\s*(\d+(?:[.,]\d+)?)\s*(TB|GB)", re.I)


def parse_storage_gb(text: str) -> Optional[float]:
    """Base configuration in GB: '2x 1.92 TB up to 2x 7.68 TB ...' -> 3840 (TB = 1000 GB)."""
    base = re.split(r"(?i)\bup to\b", text or "", maxsplit=1)[0]
    m = _DISK_RE.search(base)
    if not m:
        return None
    size = float(m.group(2).replace(",", "."))
    return round(int(m.group(1)) * size * (1000 if m.group(3).upper() == "TB" else 1), 1)


def _table_columns(table: Any, n: int) -> Dict[str, List[str]]:
    """{row label: [cell text per server column]}, expanding colspans."""
    out: Dict[str, List[str]] = {}
    for tr in table.find_all("tr"):
        cells = tr.find_all(["td", "th"], recursive=False)
        if len(cells) < 2:
            continue
        label_el = cells[0]
        # Labels carry tooltips; the first text node is the label itself.
        label = next((s.strip() for s in label_el.stripped_strings), "")
        vals: List[str] = []
        for c in cells[1:]:
            span = int(c.get("colspan") or 1)
            vals.extend([_text(c)] * span)
        out.setdefault(label, (vals + [""] * n)[:n])
    return out


def parse_matrix_page(html: str, family: str) -> List[Dict[str, Any]]:
    """Server cards + spec table of a dedicated-rootserver matrix page."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".product-wrapper .product")
    table = soup.select_one("table.product-overview")
    if not cards or table is None:
        raise RuntimeError(f"Hetzner matrix {family}: no server cards / spec table — layout changed?")
    flags = []
    for el in soup.select(".location-info-flags [data-bs-original-title]"):
        m = re.search(r"\b([A-Z]{3}\d?)\b", el.get("data-bs-original-title", ""))
        if m:
            flags.append(m.group(1).lower())
    cols = _table_columns(table, len(cards))
    cpu_row = cols.get("CPU")
    det_row = cols.get("CPU-Details")
    ram_row = cols.get("RAM")
    if not cpu_row or not det_row or not ram_row:
        raise RuntimeError(f"Hetzner matrix {family}: spec rows CPU / CPU-Details / RAM missing")
    disk_rows = {k: v for k, v in cols.items() if re.match(r"(?i)(NVMe|SATA|SSD|HDD)", k)}
    out = []
    for i, card in enumerate(cards):
        name_el = card.select_one(".product-text-name")
        m = re.search(r"\b([A-Z]{2,4}\d{2,4})\b", _text(name_el))
        key_el = card.select_one(".default-price [product-key]") or card.select_one("[product-key]")
        if not m or key_el is None:
            raise RuntimeError(f"Hetzner matrix {family}: card {i} without name / product-key")
        product_id, addons = _split_key(key_el["product-key"])
        cores, threads = parse_cores_threads(det_row[i])
        ram = _first_num(ram_row[i])
        storage = []
        disk_gb = 0.0
        for label, vals in disk_rows.items():
            gb = parse_storage_gb(vals[i])
            if gb:
                disk_gb += gb
                base = re.split(r"(?i)\bup to\b", vals[i])[0].strip()
                kind = label.split()[0]  # 'NVMe SSD ...' -> 'NVMe', 'SATA HDD' -> 'SATA'
                storage.append(base if kind.lower() in base.lower() else f"{base} {kind}")
        out.append({
            "name": m.group(1).lower(),
            "family": family,
            "productId": product_id,
            "addonIds": addons,
            "cpu": cpu_row[i].replace("™", "").replace("®", ""),
            "cores": cores,
            "threads": threads,
            "memory_gb": ram,
            "disk_gb": disk_gb or None,
            "storage": " + ".join(storage),
            "locations": flags,
            "gpu": None,
        })
    return out


def parse_gpu_page(html: str) -> List[Dict[str, Any]]:
    """GEX GPU server cards (+ their details dialogs)."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".baremetal-product")
    if not cards:
        raise RuntimeError("Hetzner GPU matrix: no .baremetal-product cards — layout changed?")
    out = []
    for card in cards:
        m = re.search(r"\b([A-Z]{2,4}\d{2,4})\b", _text(card.select_one(".baremetal-card-header")))
        key_el = card.select_one("[product-key]")
        btn = card.select_one("[id^=details-]")
        if not m or key_el is None or btn is None:
            raise RuntimeError("Hetzner GPU matrix: card without name / product-key / details")
        det = soup.select_one(f"#baremetal-container-details-{btn['id'].split('-', 1)[1]}")
        if det is None:
            raise RuntimeError(f"Hetzner GPU matrix: no details for {m.group(1)}")
        product_id, addons = _split_key(key_el["product-key"])
        cd = [_text(x) for x in det.select(".detail-coredetail-cell > div")]
        cores = next((int(_first_num(x)) for x in cd if x.endswith("Cores")), None)
        threads = next((int(_first_num(x)) for x in cd if x.endswith("Threads")), None)
        specs = [_text(x) for x in card.select(".server-card-element-content-specs-item")]
        ram_text = next((s for s in specs if re.search(r"GB DDR\d", s)), "")
        disk_text = ""
        for x in det.select(".detail-specs-cell > div"):
            if x.select_one(".ho-icon-ssd-m, .ho-icon-hdd-m"):
                disk_text = _text(x)
        disk_gb = parse_storage_gb(disk_text) if not re.match(r"(?i)up to", disk_text) else None
        gpu_name = _text(det.select_one(".details-highlight-cell-1"))
        gpu_mem_text = _text(det.select_one(".details-highlight-cell-3"))
        count_m = re.match(r"(\d+)\s*x\s*", gpu_name)
        count = int(count_m.group(1)) if count_m else 1
        if not count_m:
            gm = next((s for s in specs if "NVIDIA" in s.upper()), "")
            cm = re.match(r"(\d+)\s*x\s*", gm)
            count = int(cm.group(1)) if cm else 1
        gpu_type = re.sub(r"^\d+\s*x\s*", "", gpu_name).replace("™", "").replace("®", "").strip()
        per_gpu = _first_num(re.sub(r"^\d+\s*x\s*", "", gpu_mem_text)) or 0.0
        locs = [_text(x).lower() for x in det.select(".location-box [data-location]")]
        cpu = re.sub(r"^.*?▪\s*", "", next((s for s in specs if "Cores" in s), "")).replace("™", "").replace("®", "")
        out.append({
            "name": m.group(1).lower(),
            "family": "gex",
            "productId": product_id,
            "addonIds": addons,
            "cpu": cpu.strip(),
            "cores": cores,
            "threads": threads,
            "memory_gb": _first_num(ram_text),
            "disk_gb": disk_gb,
            "storage": disk_text,
            "locations": locs,
            "gpu": {"count": count, "type": gpu_type, "memoryGiB": float(per_gpu * count)} if gpu_type else None,
        })
    return out


def build_dedicated_records(rows: List[Dict[str, Any]], api: PriceApi, fetched_at: str,
                            sources: Dict[str, str]) -> List[Dict[str, Any]]:
    records: Dict[str, Dict[str, Any]] = {}
    ipv4_cache: Dict[str, Optional[float]] = {}
    for row in rows:
        if not row.get("threads") or not row.get("memory_gb"):
            logger.warning(f"Hetzner dedicated {row['name']}: incomplete specs, skipped")
            continue
        prices = product_prices(api.product(row["productId"]))
        regions = _select_regions(row["locations"], prices)
        if not regions:
            logger.warning(f"Hetzner dedicated {row['name']}: no priced locations ({row['productId']}), skipped")
            continue
        addon = row["addonIds"][0] if row["addonIds"] else None
        if addon not in ipv4_cache:
            ipv4_cache[addon] = _addon_monthly_usd(api, addon)
        ipv4 = ipv4_cache[addon]
        gpu = row.get("gpu")
        desc = [f"Hetzner {row['name'].upper()} dedicated server — {row['cpu']} "
                f"({row['cores']} cores / {row['threads']} threads)", f"{row['memory_gb']:g} GB RAM"]
        if row.get("storage"):
            desc.append(row["storage"])
        if gpu:
            desc.append(f"{gpu['count']}x {gpu['type']} ({gpu['memoryGiB']:g} GB VRAM total)")
        description = (", ".join(desc) + ". Hetzner USD list price excl. VAT, excl. primary IPv4"
                       + (f" (+${ipv4:.2f}/mo)" if ipv4 else "") + "; one-time setup fee applies")
        rec = _base_record(
            rec_type="dedicated-server", name=row["name"], family=row["family"], vcpu=row["threads"],
            memory_gib=row["memory_gb"], disk_gb=row.get("disk_gb"), prices=prices, regions=regions,
            source=sources[row["family"]], description=description, fetched_at=fetched_at, tenancy="dedicated",
            raw={"productId": row["productId"], "cpu": row["cpu"], "cores": row["cores"],
                 "threads": row["threads"], "storage": row.get("storage"),
                 "priceIncludesIPv4": False, "ipv4MonthlyUSD": ipv4},
        )
        if gpu:
            rec["gpu"] = gpu
        reason = _check_plausible(rec)
        if reason:
            raise RuntimeError(f"Hetzner dedicated: implausible values for {rec['instanceType']}: {reason}")
        records[rec["instanceType"]] = rec
    return list(records.values())


def fetch_dedicated(session: requests.Session, api: PriceApi, fetched_at: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for family, url in DEDICATED_PAGES.items():
        rows.extend(parse_matrix_page(_get_text(session, url), family))
    rows.extend(parse_gpu_page(_get_text(session, GPU_PAGE)))
    sources = dict(DEDICATED_PAGES, gex=GPU_PAGE)
    records = build_dedicated_records(rows, api, fetched_at, sources)
    logger.info(f"Hetzner dedicated: {len(rows)} servers -> {len(records)} records")
    if len(records) < MIN_DEDICATED:
        raise RuntimeError(f"Hetzner dedicated: too few servers ({len(records)} < {MIN_DEDICATED})")
    return records


# ---------------------------------------------------------------------------
# Server Auction
# ---------------------------------------------------------------------------

# CPU model -> (cores, threads) per socket. The auction feed names the CPU and
# the socket count ("CoreCount") but not cores/threads. Servers with a model
# missing here are skipped (and logged) rather than guessed.
AUCTION_CPUS: Dict[str, Tuple[int, int]] = {
    "intel core i7-2600": (4, 8), "intel core i7-3770": (4, 8), "intel core i7-4770": (4, 8),
    "intel core i7-6700": (4, 8), "intel core i7-7700": (4, 8), "intel core i7-8700": (6, 12),
    "intel core i9-9900k": (8, 16), "intel core i5-12500": (6, 12), "intel core i5-13500": (14, 20),
    "intel core i7-12700": (12, 20), "intel core i9-12900k": (16, 24), "intel core i9-13900": (24, 32),
    "intel core ultra 7 265": (20, 20),
    "intel xeon e3-1230v3": (4, 8), "intel xeon e3-1245v2": (4, 8), "intel xeon e3-1246v3": (4, 8),
    "intel xeon e3-1270v3": (4, 8), "intel xeon e3-1271v3": (4, 8), "intel xeon e3-1275v3": (4, 8),
    "intel xeon e3-1275v5": (4, 8), "intel xeon e3-1275v6": (4, 8),
    "intel xeon e5-1650v2": (6, 12), "intel xeon e5-1650v3": (6, 12), "intel xeon e5-1650v4": (6, 12),
    "intel xeon e-2176g": (6, 12), "intel xeon e-2236": (6, 12), "intel xeon e-2276g": (6, 12),
    "intel xeon w-2145": (8, 16), "intel xeon w-2245": (8, 16), "intel xeon w-2295": (18, 36),
    "intel xeon gold 5412u": (24, 48), "intel xeon gold 6731p": (32, 64),
    "amd ryzen 5 3600": (6, 12), "amd ryzen 5 pro 3600": (6, 12), "amd ryzen 7 1700x": (8, 16),
    "amd ryzen 7 pro 1700x": (8, 16), "amd ryzen 7 3700x": (8, 16), "amd ryzen 7 7700": (8, 16),
    "amd ryzen 7 pro 8700ge": (8, 16), "amd ryzen 9 3900": (12, 24), "amd ryzen 9 5900x": (12, 24),
    "amd ryzen 9 5950x": (16, 32), "amd ryzen 9 7950x": (16, 32), "amd ryzen 9 7950x3d": (16, 32),
    "amd ryzen threadripper 2950x": (16, 32),
    "amd epyc 7401p": (24, 48), "amd epyc 7443p": (24, 48), "amd epyc 7502p": (32, 64),
    "amd epyc 9454p": (48, 96),
}
# GPU model (lower-case substring) -> memory GiB per card.
AUCTION_GPU_MEMORY: Dict[str, float] = {
    "rtx 6000 ada": 48.0, "rtx 4000 sff ada": 20.0, "rtx 4000 ada": 20.0, "rtx a4000": 16.0,
    "rtx a6000": 48.0, "geforce gtx 1080": 8.0, "gtx 1080": 8.0, "rtx pro 6000": 96.0, "rtx pro 4000": 24.0,
}


def _auction_cpu_key(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").lower().replace("®", "").replace("™", "")).strip()


def _auction_gpu(server: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    lines = [x for x in (server.get("Details") or {}).get("Information") or [] if re.match(r"(?i)GPU\s*-", x)]
    if not lines:
        return None
    gpu_type = re.sub(r"(?i)^GPU\s*-\s*", "", lines[0]).strip()
    gpu_type = re.sub(r"(?i)^nvidia\b", "NVIDIA", gpu_type)
    low = gpu_type.lower()
    per = next((mem for key, mem in AUCTION_GPU_MEMORY.items() if key in low), 0.0)
    return {"count": len(lines), "type": gpu_type, "memoryGiB": per * len(lines)}


def build_auction_records(data: Dict[str, Any], fetched_at: str) -> List[Dict[str, Any]]:
    servers = data.get("server") if isinstance(data, dict) else None
    if not isinstance(servers, list):
        raise RuntimeError("Hetzner auction: unexpected JSON (no 'server' list)")
    records = []
    unknown_cpus: Dict[str, int] = {}
    for s in servers:
        try:
            sid = int(s["Id"])
            hw = s.get("Hardware") or {}
            cpu_name = str((hw.get("CPU") or {}).get("Name") or "").strip()
            sockets = int((hw.get("CPU") or {}).get("CoreCount") or 1)
            ram = hw.get("RAM") or {}
            prices = s.get("Prices") or {}
            dc_name = str(((s.get("Details") or {}).get("Datacenter") or {}).get("Name") or "")
        except (KeyError, TypeError, ValueError):
            logger.warning(f"Hetzner auction: malformed server entry {str(s)[:80]}")
            continue
        spec = AUCTION_CPUS.get(_auction_cpu_key(cpu_name))
        if spec is None:
            unknown_cpus[cpu_name] = unknown_cpus.get(cpu_name, 0) + 1
            continue
        loc = dc_name.split("-")[0].lower()
        if loc not in KNOWN_LOCATIONS:
            logger.warning(f"Hetzner auction {sid}: unknown datacenter {dc_name!r}, skipped")
            continue
        hourly_usd = _num((prices.get("hourly") or {}).get("USD"))
        monthly_usd = _num((prices.get("monthly") or {}).get("USD"))
        if not hourly_usd or not monthly_usd:
            continue
        mem_gb = float(ram.get("Size") or 0)
        storage = hw.get("Storage") or {}
        det = storage.get("Details") or {}
        disk_gb = float(sum(det.get("nvme") or []) + sum(det.get("sata") or []) + sum(det.get("hdd") or []))
        disks = storage.get("Disks") or []
        disk_text = ", ".join(f"{disks.count(d)}x {d}" for d in dict.fromkeys(disks))
        gpu = _auction_gpu(s)
        ram_desc = next((x for x in (s.get("Details") or {}).get("Information") or [] if "RAM" in x), "")
        ram_type = re.search(r"DDR\d(?: ECC(?: reg\.)?)?", ram_desc)
        cores, threads = spec[0] * sockets, spec[1] * sockets
        ip = (s.get("IPPrices") or {}).get("monthly") or {}
        desc = (f"Hetzner Server Auction #{sid} — {f'{sockets}x ' if sockets > 1 else ''}{cpu_name} "
                f"({cores} cores / {threads} threads), {mem_gb:g} GB {ram_type.group(0) if ram_type else 'RAM'}"
                f"{', ' + disk_text if disk_text else ''}"
                f"{', ' + str(gpu['count']) + 'x ' + gpu['type'] if gpu else ''}, {dc_name}. "
                "Refurbished; descending-price auction, USD list price excl. VAT and excl. primary IPv4"
                f"{' (+$' + format(float(ip['USD']), '.2f') + '/mo)' if ip.get('USD') else ''}, no setup fee")
        rec: Dict[str, Any] = {
            "provider": PROVIDER,
            "type": "dedicated-server",
            "instanceType": f"auction-{sid}",
            "family": "server-auction",
            "architecture": "x86_64",
            "vCPU": threads,
            "memoryGiB": mem_gb,
            "diskSizeGB": disk_gb or None,
            "priceUSD_hourly": round(hourly_usd, 6),
            "priceUSD_monthly": round(monthly_usd, 2),
            "originalPrice": {"hourly": _num((prices.get("hourly") or {}).get("EUR")),
                              "monthly": _num((prices.get("monthly") or {}).get("EUR")), "currency": "EUR"},
            "regions": [loc],
            "regionPricing": {loc: round(hourly_usd, 6)},
            "locationDetails": _location_details([loc]),
            "commitments": [],
            "source": AUCTION_PAGE,
            "dataSource": "server-auction-json",
            "description": desc,
            "lastUpdated": fetched_at,
            "operatingSystem": "Linux",
            "tenancy": "dedicated",
            "raw": {
                "auctionId": sid, "cpu": cpu_name, "sockets": sockets, "cores": cores, "threads": threads,
                "datacenter": dc_name, "disks": disks, "ecc": bool(ram.get("ecc")),
                "setupFeeUSD": _num((prices.get("setup") or {}).get("USD")),
                "fixedPrice": bool(prices.get("fixed")),
                "nextPriceDropAt": (s.get("Timer") or {}).get("ReduceNextTimestamp"),
                "specials": (s.get("Details") or {}).get("Specials") or [],
                "priceIncludesIPv4": False, "ipv4MonthlyUSD": _num(ip.get("USD")), "usdNative": True,
            },
        }
        if not disk_gb:
            del rec["diskSizeGB"]
        if gpu:
            rec["gpu"] = gpu
        reason = _check_plausible(rec)
        if reason:
            logger.warning(f"Hetzner auction {sid}: implausible ({reason}), skipped")
            continue
        records.append(rec)
    if unknown_cpus:
        logger.warning(f"Hetzner auction: skipped servers with unmapped CPUs: {unknown_cpus}")
    return records


def fetch_auction(session: requests.Session, fetched_at: str) -> List[Dict[str, Any]]:
    try:
        data = get_json(session, AUCTION_URL)
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"Hetzner auction feed failed: {redact(exc)}") from None
    records = build_auction_records(data, fetched_at)
    logger.info(f"Hetzner auction: {len(data.get('server') or [])} servers -> {len(records)} records")
    if len(records) < MIN_AUCTION:
        raise RuntimeError(f"Hetzner auction: too few servers ({len(records)} < {MIN_AUCTION})")
    return records


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def fetch_hetzner_cloud_data() -> List[Dict[str, Any]]:
    """Orchestrator entry point: cloud + dedicated servers (required) and the auction (best effort)."""
    session = make_session(USER_AGENT)
    api = PriceApi(session)
    fetched_at = datetime.now(timezone.utc).isoformat()
    records = fetch_cloud(session, api, fetched_at)
    records += fetch_dedicated(session, api, fetched_at)
    try:
        records += fetch_auction(session, fetched_at)
    except RuntimeError as exc:
        # The auction is a separate, fast-changing feed; losing it for one run
        # should not discard the cloud/dedicated prices.
        logger.error(f"Hetzner auction skipped this run: {exc}")
    return records


fetch_hetzner_data = fetch_hetzner_cloud_data


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Hetzner pricing fetcher (CloudPriceFinder v3)")
    parser.add_argument("--output", default="data/providers/hetzner.raw.json",
                        help="Output JSON file path (default: data/providers/hetzner.raw.json)")
    args = parser.parse_args(argv)
    try:
        records = fetch_hetzner_cloud_data()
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

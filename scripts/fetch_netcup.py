#!/usr/bin/env python3
"""
netcup VPS / Root Server Fetcher for CloudPriceFinder v3.

netcup has no public price API; prices are published only on its product
pages. These are server-rendered Nuxt pages whose state is embedded in the
HTML as ``<script id="__NUXT_DATA__" type="application/json">`` (a flat
"devalue" array). Each ``dce.product-group-cards`` component in that payload
lists the plan cards (title + feature bullets) and, per card, every orderable
product variant with its net EUR monthly price (excl. VAT), minimum contract
period (1/12/24 months) and location (EU = "no preference", NUE, VIE, AMS,
MNZ, SIN).

Pages read (one GET each per run):
    https://www.netcup.com/en/server/vps          (VPS x86)
    https://www.netcup.com/en/server/arm-server   (VPS ARM64)
    https://www.netcup.com/en/server/root-server  (root servers, dedicated cores)

IPv4: the product prices in the payload exclude the IPv4 add-on, while the
price rendered on each card ("from monthly €x incl. VAT") includes it. The
fetcher derives that add-on from the rendered cards (card price / (1 + VAT)
minus the product price; currently €0.50 net) and adds it, so records match
what netcup shows. It refuses to publish if the derived add-on is not
consistent across cards.

robots.txt allows /en/server/* (it disallows /en/product/*, /api/*, checkout,
admin and jobs). netcup's T&Cs and legal disclaimer contain no clause against
automated access; the disclaimer reserves copyright in site content, which
plain price facts are not.

Usage:
    python scripts/fetch_netcup.py [--output PATH]
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.currency_converter import convert_currency
from scripts.utils.http_client import HOURS_PER_MONTH, USER_AGENT, make_session, redact

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fetch_netcup")

BASE_URL = "https://www.netcup.com"
PAGES: Dict[str, str] = {
    "vps": f"{BASE_URL}/en/server/vps",
    "arm": f"{BASE_URL}/en/server/arm-server",
    "root": f"{BASE_URL}/en/server/root-server",
}
REQUEST_TIMEOUT = 60
MAX_RETRIES = 3
RETRY_BACKOFF = 5

NO_PREFERENCE_LOCATION = "EU"
TERM_MAP = {12: "1yr", 24: "2yr"}

# Sanity bounds. Currently 5 VPS + 5 ARM VPS + 7 root servers per run.
MIN_PLANS_PER_PAGE = 3
MIN_RECORDS = 12
MAX_IPV4_ADDON_EUR = 2.0
MAX_MONTHLY_EUR = 5000.0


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
# Nuxt payload ("devalue" flat array) decoding
# ---------------------------------------------------------------------------

_WRAPPERS = {"Reactive", "ShallowReactive", "Ref", "ShallowRef", "EmptyRef", "EmptyShallowRef",
             "NuxtError", "Island"}
_SPECIAL_NEG = {-1: None, -2: None, -3: float("nan"), -4: float("inf"), -5: float("-inf"), -6: 0}


def devalue_unflatten(arr: List[Any]) -> Any:
    """Decode a devalue-serialised array (as used by Nuxt's __NUXT_DATA__)."""
    if not isinstance(arr, list) or not arr:
        raise RuntimeError("netcup page structure changed: __NUXT_DATA__ is not a devalue array")
    cache: Dict[int, Any] = {}

    def hydrate(i: Any) -> Any:
        if not isinstance(i, int):
            raise RuntimeError(f"netcup __NUXT_DATA__: bad reference {i!r}")
        if i < 0:
            return _SPECIAL_NEG.get(i)
        if i in cache:
            return cache[i]
        v = arr[i]
        if isinstance(v, list):
            tag = v[0] if v and isinstance(v[0], str) else None
            if tag in _WRAPPERS:
                out = hydrate(v[1]) if len(v) > 1 else None
                cache[i] = out
                return out
            if tag in ("Date", "BigInt", "RegExp", "URL"):
                cache[i] = v[1]
                return v[1]
            if tag == "Set":
                out_list: List[Any] = []
                cache[i] = out_list
                out_list.extend(hydrate(x) for x in v[1:])
                return out_list
            if tag in ("Map", "null"):
                out_map: Dict[str, Any] = {}
                cache[i] = out_map
                for k, x in zip(v[1::2], v[2::2]):
                    out_map[str(hydrate(k) if tag == "Map" else k)] = hydrate(x)
                return out_map
            out_list = []
            cache[i] = out_list
            out_list.extend(hydrate(x) for x in v)
            return out_list
        if isinstance(v, dict):
            out_dict: Dict[str, Any] = {}
            cache[i] = out_dict
            for k, x in v.items():
                out_dict[k] = hydrate(x)
            return out_dict
        cache[i] = v
        return v

    return hydrate(0)


def _nuxt_payload(soup: BeautifulSoup) -> Dict[str, Any]:
    tag = soup.find("script", id="__NUXT_DATA__")
    if tag is None or not tag.string:
        raise RuntimeError("netcup page structure changed: __NUXT_DATA__ not found")
    try:
        payload = devalue_unflatten(json.loads(tag.string))
    except (ValueError, IndexError, RecursionError) as exc:
        raise RuntimeError(f"netcup page structure changed: cannot decode __NUXT_DATA__ ({exc})")
    if not isinstance(payload, dict):
        raise RuntimeError("netcup page structure changed: __NUXT_DATA__ root is not an object")
    return payload


def _product_cards(payload: Any) -> List[Dict[str, Any]]:
    cards: List[Dict[str, Any]] = []
    stack = [payload]
    seen = set()
    while stack:
        o = stack.pop()
        if id(o) in seen:
            continue
        seen.add(id(o))
        if isinstance(o, dict):
            if o.get("__component") == "dce.product-group-cards" and isinstance(o.get("cards"), list):
                cards.extend(c for c in o["cards"] if isinstance(c, dict))
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)
    # Payload traversal order is not document order; de-duplicate by title.
    unique: Dict[str, Dict[str, Any]] = {}
    for c in cards:
        if c.get("title"):
            unique.setdefault(str(c["title"]).strip(), c)
    return list(unique.values())


# ---------------------------------------------------------------------------
# Spec parsing
# ---------------------------------------------------------------------------

def _num(text: str) -> float:
    return float(text.replace(",", "."))


def _parse_specs(card: Dict[str, Any]) -> Dict[str, Any]:
    feats = []
    for f in card.get("features") or []:
        feats.append(" ".join(str(x or "") for x in (f.get("highlightedText"), f.get("description"))))
    text = re.sub(r"\s+", " ", " | ".join(feats))

    cores = re.search(r"(\d+)\s*(?:vCores?|dedicated cores?)", text, re.I)
    ram = re.search(r"([\d.,]+)\s*GB\s*RAM", text, re.I)
    disk = re.search(r"([\d.,]+)\s*(GB|TB)\s*(SSD|NVMe)", text, re.I)
    if not (cores and ram and disk):
        raise RuntimeError(f"netcup: cannot parse specs for {card.get('title')!r}: {text!r}")
    disk_gb = _num(disk.group(1)) * (1000 if disk.group(2).upper() == "TB" else 1)
    return {
        "vCPU": int(cores.group(1)),
        "dedicatedCores": "dedicated core" in cores.group(0).lower(),
        "memoryGiB": _num(ram.group(1)),
        "diskSizeGB": int(round(disk_gb)),
        "diskType": "NVMe" if disk.group(3).lower() == "nvme" else "SSD",
        "arm": bool(re.search(r"\bARM", f"{card.get('title')} {text}")),
        "cpuModel": next((t.strip() for t in feats if re.search(r"EPYC|Xeon|Ampere|Ryzen", t)), None),
    }


def _products(card: Dict[str, Any]) -> Dict[Tuple[int, str], Dict[str, Any]]:
    """Map (contract months, location) -> product for one card."""
    out: Dict[Tuple[int, str], Dict[str, Any]] = {}
    group = card.get("productGroup") or {}
    for p in group.get("products") or []:
        name = str(p.get("name") or "")
        loc = name.split()[-1] if name.split() else ""
        try:
            months = int(p.get("minimumContractPeriod"))
            price = float(p.get("price"))
        except (TypeError, ValueError):
            raise RuntimeError(f"netcup: bad product entry in {card.get('title')!r}: {name!r}")
        if not re.fullmatch(r"[A-Z]{2,4}", loc):
            raise RuntimeError(f"netcup: unexpected product name {name!r}")
        out[(months, loc)] = {**p, "price": price, "minimumContractPeriod": months, "location": loc}
    return out


# ---------------------------------------------------------------------------
# Rendered card prices (used only to derive the IPv4 add-on)
# ---------------------------------------------------------------------------

def _money(text: str) -> float:
    m = re.search(r"([\d.,]+)", text)
    if not m:
        raise RuntimeError(f"netcup: unparseable price {text!r}")
    s = m.group(1)
    if "," in s and "." in s:
        s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    return float(s)


def _ipv4_addon_samples(soup: BeautifulSoup, cards: Dict[str, Dict[str, Any]], vat_pct: float) -> List[float]:
    samples = []
    for item in soup.select('[data-test="product-group-card-item"]'):
        title_el = item.find(["h2", "h3", "h4"])
        price_el = item.select_one('[data-test="product-group-card-price"]')
        info_el = item.select_one('[data-test="product-group-card-price-info"]')
        if not (title_el and price_el and info_el):
            continue
        card = cards.get(title_el.get_text(strip=True))
        months_m = re.search(r"(\d+)\s*month", info_el.get_text(" ", strip=True))
        if card is None or not months_m:
            continue
        product = _products(card).get((int(months_m.group(1)), NO_PREFERENCE_LOCATION))
        if not product:
            continue
        net = _money(price_el.get_text(strip=True)) / (1 + vat_pct / 100)
        samples.append(net - product["price"])
    return samples


# ---------------------------------------------------------------------------
# Page parsing
# ---------------------------------------------------------------------------

def parse_netcup_page(html: str, page_key: str) -> Tuple[List[Dict[str, Any]], List[float]]:
    """Return (plans, ipv4-addon samples in net EUR) for one product page."""
    soup = BeautifulSoup(html, "html.parser")
    payload = _nuxt_payload(soup)
    cards = _product_cards(payload)
    if len(cards) < MIN_PLANS_PER_PAGE:
        raise RuntimeError(f"netcup {page_key}: only {len(cards)} product cards found (floor {MIN_PLANS_PER_PAGE})")

    state = payload.get("state") or {}
    vat_map = state.get("$svatMap") or {}
    vat_country = state.get("$svatCountry")
    if vat_country not in vat_map:
        raise RuntimeError(f"netcup {page_key}: VAT settings not found in page state")
    samples = _ipv4_addon_samples(soup, {str(c["title"]).strip(): c for c in cards}, float(vat_map[vat_country]))

    plans = []
    for card in cards:
        products = _products(card)
        if not products:
            raise RuntimeError(f"netcup {page_key}: no products for {card.get('title')!r}")
        plans.append({"title": str(card["title"]).strip(), "page": page_key, "specs": _parse_specs(card),
                      "products": products})
    return plans, samples


def _derive_ipv4_addon(samples: List[float]) -> float:
    if not samples:
        raise RuntimeError("netcup: no rendered card prices matched the embedded product data")
    addon = round(statistics.median(samples), 2)
    if not (0 <= addon <= MAX_IPV4_ADDON_EUR) or max(samples) - min(samples) > 0.03:
        raise RuntimeError(f"netcup: inconsistent card vs. product prices (IPv4 add-on samples {samples})")
    return addon


def _family(plan: Dict[str, Any]) -> str:
    if plan["page"] == "root":
        return "root-server"
    return "vps-arm" if plan["specs"]["arm"] else "vps"


def build_records(plans: List[Dict[str, Any]], ipv4_addon_eur: float, eur_usd: float,
                  fetched_at: str) -> List[Dict[str, Any]]:
    records = []
    for plan in plans:
        specs, products = plan["specs"], plan["products"]
        title = plan["title"]

        def monthly_eur(months: int) -> Optional[float]:
            p = products.get((months, NO_PREFERENCE_LOCATION))
            if p is None:  # fall back to the cheapest specific location
                prices = [v["price"] for (m, _), v in products.items() if m == months]
                if not prices:
                    return None
                return min(prices) + ipv4_addon_eur
            return p["price"] + ipv4_addon_eur

        on_demand_eur = monthly_eur(1)
        if on_demand_eur is None:
            raise RuntimeError(f"netcup: no 1-month price for {title}")
        if not (0 < on_demand_eur < MAX_MONTHLY_EUR) or specs["vCPU"] <= 0 or specs["memoryGiB"] <= 0:
            raise RuntimeError(f"netcup: implausible price/specs for {title}: {on_demand_eur} EUR, {specs}")

        monthly_usd = round(on_demand_eur * eur_usd, 4)
        # netcup publishes monthly prices only; hourly = monthly / hours per month.
        hourly_usd = round(monthly_usd / HOURS_PER_MONTH, 6)

        commitments = []
        for months, term in TERM_MAP.items():
            eur = monthly_eur(months)
            if eur is None or eur >= on_demand_eur:
                continue
            c_hourly = round(eur * eur_usd / HOURS_PER_MONTH, 6)
            commitments.append({
                "term": term,
                "payment": "no-upfront",   # billed monthly over a minimum contract period
                "product": "reserved",
                "priceUSD_hourly": c_hourly,
                "effectiveHourlyUSD": c_hourly,
                "savingsVsOnDemandPct": round((1 - eur / on_demand_eur) * 100, 2),
            })

        locations = sorted({loc.lower() for (_, loc), p in products.items()
                            if loc != NO_PREFERENCE_LOCATION and p.get("availableToOrder", True)
                            and not p.get("soldOut")})
        specific = [v["price"] for (m, loc), v in products.items() if m == 1 and loc != NO_PREFERENCE_LOCATION]
        base = products.get((1, NO_PREFERENCE_LOCATION))
        loc_surcharge = round(min(specific) - base["price"], 2) if specific and base else 0.0

        cores_word = "dedicated cores" if specs["dedicatedCores"] else "vCores"
        desc = (f"netcup {title} — {specs['vCPU']} {cores_word}"
                f"{' (ARM64)' if specs['arm'] else ''}, {specs['memoryGiB']:g} GB RAM, "
                f"{specs['diskSizeGB']} GB {specs['diskType']}"
                f"{', ' + specs['cpuModel'] if specs['cpuModel'] else ''}. "
                f"Monthly contract, location 'no preference (EU)', incl. IPv4, excl. VAT; "
                f"converted from EUR {on_demand_eur:.2f}")
        if loc_surcharge > 0:
            desc += f"; choosing a specific location adds EUR {loc_surcharge:.2f}/month"

        records.append({
            "provider": "netcup",
            "type": "cloud-server",
            "instanceType": title.lower().replace(" ", "-"),
            "family": _family(plan),
            "architecture": "arm64" if specs["arm"] else "x86_64",
            "vCPU": specs["vCPU"],
            "memoryGiB": specs["memoryGiB"],
            "diskSizeGB": specs["diskSizeGB"],
            "priceUSD_hourly": hourly_usd,
            "priceUSD_monthly": monthly_usd,
            "regions": locations,
            "commitments": commitments,
            "source": PAGES[plan["page"]],
            "description": desc,
            "lastUpdated": fetched_at,
            "operatingSystem": "Linux",
            "tenancy": "shared",
            "raw": {
                "priceEUR_monthly": round(on_demand_eur, 2),
                "ipv4AddonEUR": ipv4_addon_eur,
                "locationSurchargeEUR": loc_surcharge,
                "dedicatedCores": specs["dedicatedCores"],
                "cpuModel": specs["cpuModel"],
            },
        })

    if len(records) < MIN_RECORDS:
        raise RuntimeError(f"netcup: parsed only {len(records)} plans (floor {MIN_RECORDS})")
    names = [r["instanceType"] for r in records]
    if len(set(names)) != len(names):
        raise RuntimeError("netcup: duplicate plan names across pages")
    return records


def parse_netcup(pages_html: Dict[str, str], eur_usd: float, fetched_at: str) -> List[Dict[str, Any]]:
    """Parse all product pages (keys as in PAGES) into records. Raises RuntimeError on bad input."""
    if not (0.5 < eur_usd < 2.5):
        raise RuntimeError(f"netcup: implausible EUR->USD rate {eur_usd}")
    plans: List[Dict[str, Any]] = []
    samples: List[float] = []
    for key in PAGES:
        if key not in pages_html:
            raise RuntimeError(f"netcup: page {key} missing")
        p, s = parse_netcup_page(pages_html[key], key)
        plans.extend(p)
        samples.extend(s)
    return build_records(plans, _derive_ipv4_addon(samples), eur_usd, fetched_at)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def fetch_netcup_data() -> List[Dict[str, Any]]:
    """Entry point for the orchestrator. Raises on any fetch/parse failure."""
    session = make_session(USER_AGENT)
    pages_html = {key: _get_html(session, url) for key, url in PAGES.items()}
    fetched_at = datetime.now(timezone.utc).isoformat()
    eur_usd = convert_currency(1.0, "EUR")
    records = parse_netcup(pages_html, eur_usd, fetched_at)
    logger.info(f"Built {len(records)} netcup plans (EUR->USD {eur_usd:.4f})")
    return records


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="netcup pricing-page fetcher (CloudPriceFinder v3)")
    parser.add_argument("--output", default="data/providers/netcup.raw.json",
                        help="Output JSON file path (default: data/providers/netcup.raw.json)")
    args = parser.parse_args(argv)

    try:
        records = fetch_netcup_data()
    except Exception as exc:
        logger.error(f"netcup fetch failed: {redact(exc)}")
        return 1

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(records, f, indent=2, ensure_ascii=False)
    logger.info(f"Wrote {len(records)} instances to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

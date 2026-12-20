#!/usr/bin/env python3
"""
Hetzner non-compute product pricing for CloudPriceFinder extras. Keyless.

Sources (public, no authentication; the inference ``/v1/models`` endpoint needs
a token and is not used):
    https://www.hetzner.com/ai/inference-api/      Inference API model table
    https://www.hetzner.com/cloud/block-storage/   Volumes product id, priced by the
        Hetzner Price API (as Object Storage below)
    https://www.hetzner.com/storage/object-storage/ + Hetzner Price API
        https://website-price-api.hetzner.com/api/v1/products/{CLOUD_84,85,86}

Hetzner publishes a native USD list price next to every EUR price (the
``usdPrice`` attributes on the pages, the ``USD`` entries in the Price API).
Records use those USD prices directly, as fetch_hetzner_cloud does; EUR->USD
conversion is only a fallback when a USD figure is missing. All prices are net
(excl. VAT).

Record shapes follow the other provider modules:

  fetch_ai()              type "ai-model" (as ovh_products / scaleway_products):
                          one record per chat model with input / cached input /
                          output USD per 1M tokens. Embedding-only models
                          (BGE M3: input price, free output) are skipped, as the
                          other fetchers skip embedding models.
  fetch_storage()         type "cloud-volume" (as linode_products): one record
                          for Volumes, priceUSD_monthly = $/GB-month, same price
                          in every cloud location (no regionPricing).
  fetch_object_storage()  type "object-storage" (as linode_products): one record
                          per location. pricePerGiBMonth is the pay-as-you-go
                          rate beyond the included quota (Hetzner bills storage
                          per TB-hour; converted with HOURS_PER_MONTH and
                          1 TB = 1024 GB). The flat base price is
                          ``minimumMonthlyUSD``; its allowance is
                          ``includedStorageGB`` / ``includedTransferGB``; egress
                          beyond it is ``egressPerGBUSD``.

Not emitted: Storage Boxes (fixed-size plans, not object storage), Storage
Share, load balancers / IPs (no product category), managed databases and
Kubernetes (Hetzner sells neither).

Usage:
    python scripts/extras/hetzner_products.py --out-dir DIR [--category ai storage object-storage]
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.currency_converter import convert_currency  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH, USER_AGENT, get_json, make_session, redact  # noqa: E402

logger = logging.getLogger("hetzner_products")

PROVIDER = "hetzner"
SITE = "https://www.hetzner.com"
PRICE_API = "https://website-price-api.hetzner.com/api/v1"
INFERENCE_URL = f"{SITE}/ai/inference-api/"
BLOCK_STORAGE_URL = f"{SITE}/cloud/block-storage/"
OBJECT_STORAGE_URL = f"{SITE}/storage/object-storage/"

# Hetzner Cloud locations (Volumes are offered in every one of them).
CLOUD_LOCATIONS = ["ash", "fsn1", "hel1", "hil", "nbg1", "sin"]
OBJECT_STORAGE_DEFAULT_LOCATIONS = ["fsn1", "hel1", "nbg1"]
AI_REGIONS = ["eu-central"]  # "Hosted in Europe" (Hetzner's eu-central network zone)

# fetch_storage.py converts $/GiB-month to hourly with a flat 730 h month.
_STORAGE_MONTH_HOURS = 730.0
GB_PER_TB = 1024
# Object Storage price-API products, in page order: base, storage TB-hour, egress TB.
OBJECT_STORAGE_PRODUCTS = ("CLOUD_84", "CLOUD_85", "CLOUD_86")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_text(session: requests.Session, url: str) -> str:
    try:
        r = session.get(url, timeout=60, headers={"Accept": "text/html"})
        r.raise_for_status()
        return r.text
    except requests.RequestException as exc:
        raise RuntimeError(f"Hetzner page {url} failed: {redact(exc)}") from None


def _num(v: Any) -> Optional[float]:
    if v is None:
        return None
    m = re.search(r"\d[\d,]*(?:\.\d+)?", str(v))
    return float(m.group(0).replace(",", "")) if m else None


def _usd(usd: Any, eur: Any) -> Optional[float]:
    """Native USD price, or EUR converted when no USD figure is published."""
    u = _num(usd)
    if u is not None:
        return u
    e = _num(eur)
    return float(convert_currency(e, "EUR")) if e is not None else None


def _text(el: Any) -> str:
    return " ".join(el.get_text(" ", strip=True).split()) if el is not None else ""


def _slug(name: str) -> str:
    s = name.lower()
    s = re.sub(r"(\d)\.(\d)", r"\1-\2", s)
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_]+", "-", s)
    return re.sub(r"-+", "-", s).strip("-")


def _context_k(text: str) -> Optional[int]:
    """'1,048,576 tokens' -> 1048 (thousands of tokens, as fetch_ai_vendors._context_k)."""
    n = _num(text)
    return int(n / 1000) if n and n >= 1000 else None


# ---------------------------------------------------------------------------
# Inference API
# ---------------------------------------------------------------------------

def parse_ai(html: str, fetched_at: str) -> List[Dict[str, Any]]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select(".inference-models-row")
    if not rows:
        raise RuntimeError("Hetzner Inference API: no .inference-models-row — layout changed?")
    records: List[Dict[str, Any]] = []
    for row in rows:
        name = _text(row.select_one(".inference-models-model-name"))
        tasks = (row.get("data-tasks") or "").split()
        inputs = row.select(".inference-models-input ho-price-container")
        outputs = row.select(".inference-models-output ho-price-container")
        if not name:
            continue
        if not outputs or (tasks and set(tasks) <= {"embedding", "embeddings", "rerank"}):
            logger.info(f"Hetzner Inference API: skipped {name} (embedding model, no output-token price)")
            continue
        inp = cached = None
        for pc in inputs:
            price = _usd(pc.get("usdprice"), pc.get("eurprice"))
            if "cached" in _text(pc).lower():
                cached = price
            elif inp is None:
                inp = price
        out = _usd(outputs[0].get("usdprice"), outputs[0].get("eurprice"))
        if inp is None or out is None:
            logger.warning(f"Hetzner Inference API: {name} lacks an input/output price, skipped")
            continue
        details = None
        btn = row.select_one("[aria-controls]")
        if btn is not None:
            details = soup.select_one(f"#{btn['aria-controls']}")
        fields: Dict[str, str] = {}
        developer = None
        if details is not None:
            for f in details.select(".inference-details-field"):
                h = _text(f.select_one(".inference-details-heading"))
                p = _text(f.select_one("p"))
                if h:
                    fields[h.lower()] = p
            dev = re.search(r"Developer:\s*(\S+)", _text(details))
            developer = dev.group(1) if dev else None
        modal_in = fields.get("input", "").lower()
        multimodal = "vision" in tasks or "image" in modal_in or "audio" in modal_in
        rec: Dict[str, Any] = {
            "provider": PROVIDER,
            "type": "ai-model",
            "instanceType": _slug(name),
            "family": _slug(developer) if developer else _slug(name.split()[0]),
            "modelName": name,
            "priceUSD_hourly": None,
            "pricePerMInputTokens": round(inp, 6),
            "pricePerMOutputTokens": round(out, 6),
            "contextWindowK": _context_k(fields.get("context window", "")),
            "modality": "multimodal" if multimodal else "text",
            "regions": list(AI_REGIONS),
            "source": INFERENCE_URL,
            "lastUpdated": fetched_at,
            "pricingModel": "on-demand",
        }
        if cached is not None:
            rec["pricePerMCachedInputTokens"] = round(cached, 6)
        records.append(rec)
    return records


def fetch_ai(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """Hetzner Inference API chat models, USD per 1M tokens. Raises RuntimeError on failure."""
    session = session or make_session(USER_AGENT)
    recs = parse_ai(_get_text(session, INFERENCE_URL), _now())
    if not recs:
        raise RuntimeError("Hetzner Inference API: no priced chat models parsed")
    logger.info(f"Hetzner Inference API: {len(recs)} models")
    return recs


# ---------------------------------------------------------------------------
# Volumes (block storage)
# ---------------------------------------------------------------------------

def _volume_product_id(html: str) -> str:
    """Price API product id from the Volumes calculator (public id, e.g. CLOUD_23)."""
    from bs4 import BeautifulSoup

    calc = BeautifulSoup(html, "html.parser").select_one("ho-block-storage-calculator[product-key]")
    if calc is None or not re.fullmatch(r"CLOUD_\d+", calc["product-key"]):
        raise RuntimeError("Hetzner Volumes: no calculator product id — layout changed?")
    return calc["product-key"]


def build_storage(product: Dict[str, Any], fetched_at: str) -> List[Dict[str, Any]]:
    per_gb = _all_price(product, "hourly")  # the API files the per-GB-month rate under "hourly"
    if not per_gb or not 0.005 <= per_gb <= 1.0:
        raise RuntimeError(f"Hetzner Volumes: implausible $/GB-month {per_gb}")
    return [{
        "provider": PROVIDER,
        "type": "cloud-volume",
        "instanceType": "volume",
        "family": "block-storage",
        "priceUSD_monthly": round(per_gb, 6),
        "priceUSD_hourly": round(per_gb / _STORAGE_MONTH_HOURS, 8),
        "storageGiB": None,
        "maxIops": None,
        "maxThroughputMBps": None,
        "regions": list(CLOUD_LOCATIONS),
        "source": BLOCK_STORAGE_URL,
        "lastUpdated": fetched_at,
        "pricingModel": "on-demand",
    }]


def fetch_storage(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """Hetzner Cloud Volumes ($/GB-month). Raises RuntimeError on failure."""
    session = session or make_session(USER_AGENT)
    product_id = _volume_product_id(_get_text(session, BLOCK_STORAGE_URL))
    try:
        product = get_json(session, f"{PRICE_API}/products/{product_id}")
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"Hetzner Price API {product_id} failed: {redact(exc)}") from None
    return build_storage(product, _now())


# ---------------------------------------------------------------------------
# Object Storage
# ---------------------------------------------------------------------------

def _all_price(product: Dict[str, Any], kind: str) -> Optional[float]:
    """USD price of a location-independent ('ALL') price API product."""
    for loc in product.get("locations") or []:
        if loc.get("active", True):
            p = (loc.get("prices") or {}).get(kind) or {}
            v = _usd(p.get("USD"), p.get("EUR"))
            if v is not None:
                return v
    return None


def _object_storage_page(html: str) -> Dict[str, Any]:
    """Locations, included quota and price API keys from the Object Storage page."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    text = " ".join(soup.get_text(" ", strip=True).split())
    m = re.search(r"available in the following locations:(.{0,300})", text)
    locs = [x.lower() for x in re.findall(r"\(([A-Z]{3}\d)\)", m.group(1))] if m else []
    inc = re.search(r"includes\s+(\d+(?:\.\d+)?)\s*TB of storage.{0,60}?(\d+(?:\.\d+)?)\s*TB of egress", text)
    keys = []
    for pc in soup.select("ho-price-container[product-key]"):
        k = pc["product-key"]
        if re.fullmatch(r"CLOUD_\d+", k) and k not in keys:
            keys.append(k)
    return {
        "locations": locs or list(OBJECT_STORAGE_DEFAULT_LOCATIONS),
        "includedStorageTB": float(inc.group(1)) if inc else 1.0,
        "includedEgressTB": float(inc.group(2)) if inc else 1.0,
        "keys": tuple(keys[:3]) if len(keys) >= 3 else OBJECT_STORAGE_PRODUCTS,
    }


def build_object_storage(page: Dict[str, Any], products: Dict[str, Dict[str, Any]],
                         fetched_at: str) -> List[Dict[str, Any]]:
    base_id, storage_id, egress_id = page["keys"]
    base = _all_price(products[base_id], "monthly")
    tb_hour = _all_price(products[storage_id], "hourly")
    egress_tb = _all_price(products[egress_id], "hourly")  # the API files the per-TB rate under "hourly"
    if not base or not tb_hour:
        raise RuntimeError("Hetzner Object Storage: base or storage price missing from the Price API")
    per_gib_month = tb_hour * HOURS_PER_MONTH / GB_PER_TB
    if not 0.001 <= per_gib_month <= 0.1:
        raise RuntimeError(f"Hetzner Object Storage: implausible $/GiB-month {per_gib_month}")
    out = []
    for code in page["locations"]:
        rec: Dict[str, Any] = {
            "provider": PROVIDER,
            "type": "object-storage",
            "instanceType": "hetzner-object-storage",
            "family": "object-storage",
            "storageClass": "Standard",
            "pricePerGiBMonth": round(per_gib_month, 6),
            "pricePerGiBHour": per_gib_month / HOURS_PER_MONTH,
            "pricePerGetRequest": None,
            "pricePerPutRequest": None,
            "regions": [code],
            "redundancy": None,
            "source": OBJECT_STORAGE_URL,
            "lastUpdated": fetched_at,
            "pricingModel": "on-demand",
            "minimumMonthlyUSD": round(base, 2),
            "includedStorageGB": int(page["includedStorageTB"] * GB_PER_TB),
            "includedTransferGB": int(page["includedEgressTB"] * GB_PER_TB),
        }
        if egress_tb is not None:
            rec["egressPerGBUSD"] = round(egress_tb / GB_PER_TB, 6)
        out.append(rec)
    return out


def fetch_object_storage(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """Hetzner Object Storage, one record per location. Raises RuntimeError on failure."""
    session = session or make_session(USER_AGENT)
    page = _object_storage_page(_get_text(session, OBJECT_STORAGE_URL))
    products: Dict[str, Dict[str, Any]] = {}
    # Hetzner product IDs (e.g. CLOUD_84) — public identifiers, not credentials.
    for product_id in page["keys"]:
        try:
            products[product_id] = get_json(session, f"{PRICE_API}/products/{product_id}")
        except (requests.RequestException, ValueError) as exc:
            raise RuntimeError(f"Hetzner Price API {product_id} failed: {redact(exc)}") from None
    return build_object_storage(page, products, _now())


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

FETCHERS: Dict[str, Callable[..., List[Dict[str, Any]]]] = {
    "ai": fetch_ai,
    "storage": fetch_storage,
    "object-storage": fetch_object_storage,
}


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description="Hetzner non-compute product pricing")
    ap.add_argument("--out-dir", required=True, help="Directory for hetzner.<category>.raw.json files")
    ap.add_argument("--category", choices=sorted(FETCHERS), nargs="*")
    args = ap.parse_args(argv)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    status = 0
    session = make_session(USER_AGENT)
    for cat in args.category or sorted(FETCHERS):
        try:
            recs = FETCHERS[cat](session)
        except RuntimeError as exc:
            logger.error(f"{cat}: {exc}")
            status = 1
            continue
        path = out / f"hetzner.{cat}.raw.json"
        path.write_text(json.dumps(recs, indent=2, ensure_ascii=False), encoding="utf-8")
        logger.info(f"{cat}: wrote {len(recs)} records to {path}")
    return status


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
Oracle Cloud Infrastructure (OCI) non-compute products for CloudPriceFinder extras.

Source: the public OCI price list API (no authentication), the same endpoint
scripts/fetch_oci.py and extras/fetch_storage.fetch_oci_storage use:

    https://apexapps.oracle.com/pls/apex/cetools/api/v1/products/?currencyCode=USD

Each item has partNumber, displayName, metricName, serviceCategory and USD
PAY_AS_YOU_GO prices (tiered items list one price per range, e.g. the free
first 10 GB of Object Storage). OCI list prices are the same in every
commercial region.

Public functions (records in the existing category shapes; each raises
RuntimeError on total failure and returns [] only if the price list
legitimately has nothing for the category):

  fetch_ai()              type "ai-model": one record per OCI Generative AI
                          on-demand model priced per token (OpenAI gpt-oss,
                          Google Gemini, xAI Grok incl. "Priority" tiers).
                          Input/output/cached SKUs are grouped per model;
                          ">200K" / "Long Context" SKUs become the
                          *LongContext fields. Gemini audio-input SKUs are not
                          the standard input rate and are only kept in raw.
                          Skipped (listed in the log): SKUs priced per
                          "10,000 Transactions" (older Cohere / Meta Llama
                          models -- OCI bills those per character, not per
                          token, so they are not converted), dedicated AI
                          clusters (hourly AI units), rerank search units,
                          images, voice minutes and text-to-speech characters.
                          OCI publishes no per-region model list in the price
                          list; records carry us-chicago-1, the Generative AI
                          region where these on-demand models are offered.
  fetch_object_storage()  type "object-storage": Standard, Infrequent Access
                          and Archive ($/GB-month above the 10 GB free tier),
                          one record per class covering every OCI region.
                          Requests ($0.0034 per 10,000 after the first 50,000)
                          are set on Standard only; the price list does not tie
                          the request SKU to the other classes. The IA
                          retrieval fee and free-tier allowances are kept in
                          raw (no shape fields for them).

Not provided:
  fetch_databases()  OCI Database with PostgreSQL is listed only as an OCPU-hour
                     price (no memory price, no node shapes), MySQL HeatWave as
                     an ECPU-hour price and Cache with Redis as a memory
                     GB-hour price. Turning any of them into rds-instance
                     records (vCPU, memoryGiB, hourly) would mean inventing
                     shape sizes and memory ratios that the price list does not
                     publish, so no database records are emitted.
  fetch_storage()    OCI Block Volumes are fetched by extras/fetch_storage.py.

CLI (writes to --output-dir, never to data/ unless pointed there):
    python scripts/extras/oci_products.py --output-dir /tmp/oci
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.fetch_oci import OCI_PRICING_URL, OCI_REGIONS  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH, get_json, make_session, redact  # noqa: E402

logger = logging.getLogger("oci_products")

PROVIDER = "oci"
SOURCE = "oci_cetools_pricing_api"
SOURCE_URL = "https://www.oracle.com/cloud/price-list/"
REGION_CODES: List[str] = [r["code"] for r in OCI_REGIONS]

AI_CATEGORY = "OCI Generative AI - Models"
AI_REGIONS: Tuple[str, ...] = ("us-chicago-1",)
OBJECT_STORAGE_CATEGORY = "Storage - Object Storage"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _usd_prices(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    """USD PAY_AS_YOU_GO price entries of an item, sorted by rangeMin."""
    out: List[Dict[str, Any]] = []
    for loc in item.get("currencyCodeLocalizations") or []:
        if loc.get("currencyCode") != "USD":
            continue
        for p in loc.get("prices") or []:
            if p.get("model") == "PAY_AS_YOU_GO" and isinstance(p.get("value"), (int, float)):
                out.append(p)
    return sorted(out, key=lambda p: p.get("rangeMin") or 0)


def _list_price(item: Dict[str, Any]) -> Optional[float]:
    """The paid list rate: the first non-zero tier (free tiers come first), else 0/None."""
    prices = _usd_prices(item)
    for p in prices:
        if p["value"] > 0:
            return float(p["value"])
    return float(prices[0]["value"]) if prices else None


def _free_allowance(item: Dict[str, Any]) -> Optional[float]:
    """Upper bound of a leading $0 tier (in the metric's units), if any."""
    prices = _usd_prices(item)
    if len(prices) > 1 and prices[0]["value"] == 0 and prices[0].get("rangeMax") is not None:
        return float(prices[0]["rangeMax"])
    return None


def _metric_quantity(metric: str, unit: str) -> Optional[int]:
    """'1,000,000 Tokens' -> 1000000 for unit 'Tokens'; None if the metric is another unit."""
    m = re.match(rf"^\s*([\d,]+)\s+{unit}\b", metric or "", re.I)
    return int(m.group(1).replace(",", "")) if m else None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def fetch_price_list(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """All price-list items. Raises RuntimeError on HTTP failure or an unexpected payload."""
    session = session or make_session()
    try:
        data = get_json(session, OCI_PRICING_URL, params={"currencyCode": "USD"})
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"OCI price list request failed: {redact(exc)}") from None
    items = data.get("items") if isinstance(data, dict) else None
    if not items:
        raise RuntimeError("OCI price list returned no items (unexpected response)")
    return items


# ---------------------------------------------------------------------------
# Generative AI
# ---------------------------------------------------------------------------

# "OCI Generative AI - Google - Gemini 2.5 Pro - Input Tokens - Text, ... less than 200K input tokens"
# "Oracle Cloud Infrastructure Generative AI - xAI - Grok 4.2 - Cached Input Tokens less than 200K Tokens"
# "OCI - Generative AI - xAI - Grok 4.6 Priority - Output Tokens Long Context"
# "OCI Generative AI - OpenAI - gpt-oss-120b - Input Tokens"
_TOKEN_SKU_RE = re.compile(
    r"Generative AI\s*-\s*(?P<vendor>[A-Za-z][\w.]*)\s*-\s*(?P<model>.+?)\s+-\s+"
    r"(?P<kind>Cached Input|Input|Output)\s+Tokens\b(?P<rest>.*)$",
    re.I,
)
_LONG_RE = re.compile(r"greater than\s+\d+\s*K|long context", re.I)
_TIER_PHRASE_RE = re.compile(
    r"(?:less|greater) than\s+\d+\s*K(?:\s+input)?\s+tokens|(?:short|long) context", re.I
)
_KIND_KEY = {"input": "input", "cached input": "cached", "output": "output"}


def _skip_reason(metric: str) -> str:
    m = (metric or "").lower()
    if "transaction" in m:
        return "priced per 10,000 transactions (characters), not tokens"
    if "hour" in m:
        return "dedicated / hosted capacity priced per hour"
    return f"unit '{metric}' is not per token"


def parse_ai(items: List[Dict[str, Any]], fetched_at: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    (records, skipped) from price-list items. ``skipped`` holds one
    "displayName: reason" line per Generative AI model SKU that was not used.
    """
    models: Dict[str, Dict[str, Any]] = {}
    skipped: List[str] = []
    for item in items:
        if item.get("serviceCategory") != AI_CATEGORY:
            continue
        name = re.sub(r"\s+", " ", item.get("displayName") or "").strip()
        metric = item.get("metricName") or ""
        per = _metric_quantity(metric, "Tokens")
        if not per:
            skipped.append(f"{name}: {_skip_reason(metric)}")
            continue
        m = _TOKEN_SKU_RE.search(name)
        price = _list_price(item)
        if not m or price is None:
            skipped.append(f"{name}: unrecognised token SKU name")
            continue
        model = re.sub(r"\s+GA$", "", m["model"].strip(), flags=re.I)
        kind = _KIND_KEY[m["kind"].lower()]
        rest = m["rest"].strip(" -")
        tier = "long" if _LONG_RE.search(rest) else "standard"
        qualifier = _TIER_PHRASE_RE.sub("", rest).strip(" -,")
        per_m = round(price * 1_000_000 / per, 6)
        entry = models.setdefault(model, {"vendor": m["vendor"], "prices": {}, "raw": {},
                                          "multimodal": False, "parts": []})
        entry["parts"].append(item.get("partNumber"))
        if qualifier.lower() == "audio":
            entry["raw"][f"audio{kind.capitalize()}PerM"] = per_m
            continue
        if kind == "input" and re.search(r"image|video", qualifier, re.I):
            entry["multimodal"] = True
        entry["prices"].setdefault((tier, kind), per_m)

    records: List[Dict[str, Any]] = []
    for model, e in sorted(models.items()):
        p = e["prices"]
        inp, out = p.get(("standard", "input")), p.get(("standard", "output"))
        if inp is None or out is None:
            skipped.append(f"{model}: no standard input+output token price pair")
            continue
        slug = _slug(model)
        rec: Dict[str, Any] = {
            "provider": PROVIDER,
            "type": "ai-model",
            "instanceType": slug,
            "family": re.sub(r"-?\d.*$", "", slug) or slug,
            "modelName": model,
            "priceUSD_hourly": None,
            "pricePerMInputTokens": inp,
            "pricePerMOutputTokens": out,
            "contextWindowK": None,
            "modality": "multimodal" if e["multimodal"] else "text",
            "regions": list(AI_REGIONS),
            "source": SOURCE,
            "sourceUrl": SOURCE_URL,
            "lastUpdated": fetched_at,
            "pricingModel": "on-demand",
        }
        optional = {
            "pricePerMCachedInputTokens": p.get(("standard", "cached")),
            "pricePerMInputTokensLongContext": p.get(("long", "input")),
            "pricePerMOutputTokensLongContext": p.get(("long", "output")),
        }
        rec.update({k: v for k, v in optional.items() if v is not None})
        raw: Dict[str, Any] = {"vendor": e["vendor"], "partNumbers": sorted(x for x in e["parts"] if x)}
        if ("long", "cached") in p:
            raw["cachedInputPerMLongContext"] = p[("long", "cached")]
        raw.update(e["raw"])
        rec["raw"] = raw
        records.append(rec)
    return records, skipped


def fetch_ai(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """OCI Generative AI on-demand models priced per token. Raises RuntimeError on failure."""
    items = fetch_price_list(session)
    ai_items = [i for i in items if i.get("serviceCategory") == AI_CATEGORY]
    if not ai_items:
        raise RuntimeError(f"OCI price list has no '{AI_CATEGORY}' items (category renamed?)")
    records, skipped = parse_ai(items, _now())
    if skipped:
        logger.info("OCI Generative AI: skipped %d SKUs:\n  %s", len(skipped), "\n  ".join(skipped))
    if not records and any(_metric_quantity(i.get("metricName") or "", "Tokens") for i in ai_items):
        raise RuntimeError("OCI Generative AI: token-priced SKUs present but none could be parsed")
    return records


# ---------------------------------------------------------------------------
# Object Storage
# ---------------------------------------------------------------------------

# displayName (lower-case) -> (instanceType, storageClass)
_OBJECT_CLASSES: Dict[str, Tuple[str, str]] = {
    "object storage - storage": ("oci-object-storage-standard", "Standard"),
    "infrequent access storage - storage": ("oci-object-storage-infrequent-access", "Infrequent Access"),
    "archive storage - storage": ("oci-object-storage-archive", "Archive"),
}
_REQUESTS_NAME = "object storage - requests"
_IA_RETRIEVAL_NAME = "infrequent access storage - data retrieval"


def parse_object_storage(items: List[Dict[str, Any]], fetched_at: str) -> List[Dict[str, Any]]:
    by_name = {
        re.sub(r"\s+", " ", (i.get("displayName") or "")).strip().lower(): i
        for i in items if i.get("serviceCategory") == OBJECT_STORAGE_CATEGORY
    }
    request_usd: Optional[float] = None
    req = by_name.get(_REQUESTS_NAME)
    if req:
        per = _metric_quantity(req.get("metricName") or "", "Requests")
        price = _list_price(req)
        if per and price is not None:
            request_usd = price / per
    retrieval = by_name.get(_IA_RETRIEVAL_NAME)

    records: List[Dict[str, Any]] = []
    for name, (instance_type, storage_class) in _OBJECT_CLASSES.items():
        item = by_name.get(name)
        if not item:
            logger.warning("OCI Object Storage: '%s' missing from the price list", name)
            continue
        metric = (item.get("metricName") or "").lower()
        pgm = _list_price(item)
        if "gigabyte" not in metric or "month" not in metric or not pgm:
            logger.warning("OCI Object Storage: unexpected metric/price for '%s': %s", name, metric)
            continue
        is_standard = storage_class == "Standard"
        raw: Dict[str, Any] = {"partNumber": item.get("partNumber")}
        if _free_allowance(item):
            raw["freeGBPerMonth"] = _free_allowance(item)
        if is_standard and req:
            raw["requestsPartNumber"] = req.get("partNumber")
            if _free_allowance(req) and _metric_quantity(req.get("metricName") or "", "Requests"):
                raw["freeRequestsPerMonth"] = int(
                    _free_allowance(req) * _metric_quantity(req.get("metricName") or "", "Requests")
                )
        if storage_class == "Infrequent Access" and retrieval and _list_price(retrieval):
            raw["retrievalPerGB"] = _list_price(retrieval)
        records.append({
            "provider": PROVIDER,
            "type": "object-storage",
            "instanceType": instance_type,
            "family": "oci-object-storage",
            "storageClass": storage_class,
            "pricePerGiBMonth": round(pgm, 6),
            "pricePerGiBHour": pgm / HOURS_PER_MONTH,
            "pricePerGetRequest": request_usd if is_standard else None,
            "pricePerPutRequest": request_usd if is_standard else None,
            "regions": list(REGION_CODES),
            "redundancy": None,
            "source": SOURCE,
            "lastUpdated": fetched_at,
            "pricingModel": "on-demand",
            "raw": raw,
        })
    return records


def fetch_object_storage(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """OCI Object Storage Standard / Infrequent Access / Archive. Raises RuntimeError on failure."""
    items = fetch_price_list(session)
    records = parse_object_storage(items, _now())
    if not records:
        raise RuntimeError("OCI Object Storage: no storage classes parsed from the price list")
    return records


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

_OUTPUTS = {
    "ai": (fetch_ai, "oci.ai.raw.json"),
    "object_storage": (fetch_object_storage, "oci.object-storage.raw.json"),
}


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="OCI product pricing (Generative AI, Object Storage)")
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

#!/usr/bin/env python3
"""
Verda (formerly DataCrunch) serverless inference pricing for CloudPriceFinder extras.

Source: the public pricing page (no authentication, no API key):

    https://verda.com/pricing?currency=usd

Its "Inference" section has a server-rendered table (Model / Context / Input /
Cache read / Output, "Prices are per 1M tokens", Standard service tier). The
page is an Astro site with no embedded JSON data blob, and the public Verda API
(api.verda.com) exposes compute instance types only, so the HTML table is the
machine-readable source. verda.com/inference shows the same prices as cards.

Promotional prices are shown as an offer price next to the struck-through usual
price (e.g. "$0.98 usual price $1.40 -30%"); records carry the price charged
today (the offer price) and keep the usual price in raw.listPrices.

Prices are requested in USD; should the page ever answer in EUR they are
converted with scripts/utils/currency_converter.py.

Public function:
    fetch_ai()  -> type "ai-model" records (category "ai"); raises RuntimeError
                   on HTTP failure or when the inference table cannot be found.

CLI (writes to --output-dir, never to data/ unless pointed there):
    python scripts/extras/verda_products.py --output-dir /tmp/verda
"""

from __future__ import annotations

import argparse
import html as html_lib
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

from scripts.utils.currency_converter import convert_currency  # noqa: E402
from scripts.utils.http_client import make_session, redact  # noqa: E402

logger = logging.getLogger("verda_products")

PROVIDER = "verda"
SOURCE = "verda_pricing_page"
PRICING_URL = "https://verda.com/pricing"
PRICING_PARAMS = {"currency": "usd"}
# One OpenAI-compatible endpoint with no region choice.
AI_REGIONS: Tuple[str, ...] = ("global",)

_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR"}
_AMOUNT_RE = re.compile(r"([$€])\s*([0-9]+(?:[.,][0-9]+)?)")


# ---------------------------------------------------------------------------
# HTML helpers
# ---------------------------------------------------------------------------


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _cells(row: str) -> List[str]:
    return re.findall(r"<t[hd]\b.*?</t[hd]>", row, re.S | re.I)


def _amount(fragment: str) -> Optional[Tuple[float, str]]:
    m = _AMOUNT_RE.search(_text(fragment))
    if not m:
        return None
    return float(m.group(2).replace(",", ".")), _CURRENCY_SYMBOLS[m.group(1)]


def _price_cell(cell: str) -> Tuple[Optional[Tuple[float, str]], Optional[Tuple[float, str]]]:
    """(price charged, usual price if discounted) from a price cell."""
    usual_m = re.search(r"<del\b.*?</del>", cell, re.S | re.I)
    usual = _amount(usual_m.group(0)) if usual_m else None
    current = _amount(re.sub(r"<del\b.*?</del>", " ", cell, flags=re.S | re.I))
    return current, usual


def _context_k(cell: str) -> Optional[int]:
    """'1M' -> 1000, '256K' -> 256 (same convention as the other ai-model fetchers)."""
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*([KM])\b", _text(cell), re.I)
    if not m:
        return None
    value = float(m.group(1))
    return int(value * 1000) if m.group(2).upper() == "M" else int(value)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _to_usd(amount: float, currency: str) -> float:
    return amount if currency == "USD" else convert_currency(amount, currency, "USD")


def _find_inference_table(page: str) -> Optional[Tuple[List[str], List[str]]]:
    """(lower-case header names, body rows) of the first Model/Input/Output table."""
    for table in re.findall(r"<table\b.*?</table>", page, re.S | re.I):
        rows = re.findall(r"<tr\b.*?</tr>", table, re.S | re.I)
        if not rows:
            continue
        header = [_text(c).lower() for c in _cells(rows[0])]
        if header and header[0] == "model" and "input" in header and "output" in header:
            return header, rows[1:]
    return None


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_ai(page: str, fetched_at: str) -> List[Dict[str, Any]]:
    """ai-model records from the pricing page HTML. Raises RuntimeError if the table is missing."""
    found = _find_inference_table(page)
    if not found:
        raise RuntimeError("Verda pricing page: inference price table not found (layout changed?)")
    header, rows = found
    col = {name: i for i, name in enumerate(header)}
    cached_col = next((i for name, i in col.items() if "cache" in name), None)

    records: List[Dict[str, Any]] = []
    for row in rows:
        cells = _cells(row)
        if len(cells) < len(header):
            continue
        name = _text(cells[col["model"]])
        inp, inp_usual = _price_cell(cells[col["input"]])
        out, out_usual = _price_cell(cells[col["output"]])
        if not name or inp is None or out is None:
            logger.info("Verda inference: skipped row %r (no input/output price)", name)
            continue
        cached, cached_usual = _price_cell(cells[cached_col]) if cached_col is not None else (None, None)
        currency = inp[1]
        slug = _slug(name)
        rec: Dict[str, Any] = {
            "provider": PROVIDER,
            "type": "ai-model",
            "instanceType": slug,
            "family": slug.split("-")[0],
            "modelName": name,
            "priceUSD_hourly": None,
            "pricePerMInputTokens": round(_to_usd(*inp), 6),
            "pricePerMOutputTokens": round(_to_usd(*out), 6),
            "contextWindowK": _context_k(cells[col["context"]]) if "context" in col else None,
            "modality": "text",
            "regions": list(AI_REGIONS),
            "source": SOURCE,
            "sourceUrl": PRICING_URL,
            "lastUpdated": fetched_at,
            "pricingModel": "on-demand",
        }
        if cached is not None:
            rec["pricePerMCachedInputTokens"] = round(_to_usd(*cached), 6)
        raw: Dict[str, Any] = {"currency": currency}
        usual = {k: v[0] for k, v in (("input", inp_usual), ("cachedInput", cached_usual),
                                      ("output", out_usual)) if v}
        if usual:
            raw["listPrices"] = usual
        rec["raw"] = raw
        records.append(rec)
    return records


def fetch_ai(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """Verda inference models (USD per 1M tokens). Raises RuntimeError on failure."""
    session = session or make_session()
    try:
        r = session.get(PRICING_URL, params=PRICING_PARAMS, timeout=60,
                        headers={"Accept": "text/html,application/xhtml+xml"})
        r.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f"Verda pricing page request failed: {redact(exc)}") from None
    # Decode explicitly: requests assumes ISO-8859-1 for text/html without a
    # charset, which would garble "€".
    page = r.content.decode("utf-8", errors="replace")
    records = parse_ai(page, datetime.now(timezone.utc).isoformat())
    if not records:
        raise RuntimeError("Verda pricing page: inference table has no priced models")
    return records


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Verda inference pricing")
    parser.add_argument("--output-dir", default="data/providers")
    args = parser.parse_args(argv)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        recs = fetch_ai()
    except RuntimeError as exc:
        logger.error(f"ai: {exc}")
        return 1
    path = out_dir / "verda.ai.raw.json"
    path.write_text(json.dumps(recs, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info(f"ai: wrote {len(recs)} records to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

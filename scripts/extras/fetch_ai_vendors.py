#!/usr/bin/env python3
"""First-party LLM API pricing for CloudPriceFinder.

Fetches each vendor's *official* pricing page in its Markdown form (served by
the vendors' docs sites) and turns the price tables into ``ai-model`` records:

  anthropic  platform.claude.com/docs/en/about-claude/pricing.md
  openai     developers.openai.com/api/docs/pricing.md
  google     aistudio.google.com/docs/pricing.md   (Gemini Developer API)
  xai        docs.x.ai/docs/models.md
  deepseek   api-docs.deepseek.com/quick_start/pricing.md

None of these vendors offers a pricing API, and their models APIs need a key
and don't return prices, so the docs pages are the official machine-readable
source. Parsers are deliberately strict: if a page's layout changes so that a
vendor yields fewer than MIN_MODELS models, the fetch raises and the pipeline
keeps the last published data instead of publishing a broken list.

Prices are USD per million tokens. ``pricePerMInputTokens`` /
``pricePerMOutputTokens`` are the standard (short-context, text, real-time)
rates; cache, batch and long-context rates are added when the page has them.

Usage:
  python scripts/extras/fetch_ai_vendors.py [--vendor anthropic|openai|google|xai|deepseek|all]
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.http_client import make_session  # noqa: E402

logger = logging.getLogger("fetch_ai_vendors")

OUTPUT_DIR = _REPO_ROOT / "data" / "providers"
# Fewer parsed models than this means the page layout changed: fail rather
# than publish a truncated list. Set well below each vendor's current count.
MIN_MODELS: Dict[str, int] = {"anthropic": 8, "openai": 10, "google": 10, "xai": 3, "deepseek": 1}

SOURCES: Dict[str, str] = {
    "anthropic": "https://platform.claude.com/docs/en/about-claude/pricing.md",
    "openai": "https://developers.openai.com/api/docs/pricing.md",
    "google": "https://aistudio.google.com/docs/pricing.md",
    "xai": "https://docs.x.ai/docs/models.md",
    "deepseek": "https://api-docs.deepseek.com/quick_start/pricing.md",
}

_PRICE_RE = re.compile(r"\$\s*([0-9]+(?:\.[0-9]+)?)")


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def _price(text: Optional[str]) -> Optional[float]:
    """First dollar amount in a cell, e.g. '$0.25 / MTok<sup>1</sup>' -> 0.25."""
    if not text:
        return None
    m = _PRICE_RE.search(text.replace("\\$", "$"))
    return float(m.group(1)) if m else None


def _clean_name(text: str) -> str:
    text = re.sub(r"<sup>.*?</sup>", "", text)
    text = re.sub(r"\(\[[^\]]*\]\([^)]*\)\)", "", text)  # "([limited availability](url))"
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)  # [label](url) -> label
    text = text.replace("`", "").replace("*", "")
    return re.sub(r"\s+", " ", text).strip()


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _context_k(text: Optional[str]) -> Optional[int]:
    """'500k' -> 500, '1M' -> 1000, '128,000' -> 128."""
    if not text:
        return None
    m = re.search(r"([0-9][0-9,.]*)\s*([kKmM])?", text)
    if not m:
        return None
    value = float(m.group(1).replace(",", ""))
    unit = (m.group(2) or "").lower()
    if unit == "m":
        return int(value * 1000)
    if unit == "k":
        return int(value)
    return int(value / 1000) if value >= 1000 else None


def _md_tables(md: str) -> Iterator[Tuple[str, List[str], List[List[str]]]]:
    """Yield (nearest heading, header cells, rows) for each Markdown pipe table."""
    heading = ""
    lines = md.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#"):
            heading = line.lstrip("#").strip()
        if line.startswith("|") and i + 1 < len(lines) and re.match(r"^\|\s*:?-{3,}", lines[i + 1]):
            header = _cells(line)
            rows = []
            i += 2
            while i < len(lines) and lines[i].startswith("|"):
                rows.append(_cells(lines[i]))
                i += 1
            yield heading, header, rows
            continue
        i += 1


def _cells(line: str) -> List[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _record(vendor: str, model_name: str, model_id: Optional[str], input_price: float,
            output_price: float, fetched_at: str, source_url: str, **extra: Any) -> Dict[str, Any]:
    instance_type = model_id or _slug(model_name)
    rec: Dict[str, Any] = {
        "provider": vendor,
        "type": "ai-model",
        "instanceType": instance_type,
        "family": re.sub(r"-?\d.*$", "", instance_type) or instance_type,
        "modelName": model_name,
        "priceUSD_hourly": None,
        "pricePerMInputTokens": input_price,
        "pricePerMOutputTokens": output_price,
        "contextWindowK": extra.pop("contextWindowK", None),
        "modality": extra.pop("modality", "text"),
        "regions": ["global"],
        "source": f"{vendor}_pricing_docs",
        "sourceUrl": source_url,
        "lastUpdated": fetched_at,
        "pricingModel": "on-demand",
    }
    rec.update({k: v for k, v in extra.items() if v is not None})
    return rec


# ---------------------------------------------------------------------------
# Vendor parsers (pure functions of the page text, unit-tested)
# ---------------------------------------------------------------------------

def parse_anthropic(md: str, fetched_at: str, url: str = SOURCES["anthropic"]) -> List[Dict[str, Any]]:
    batch: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
    for _h, header, rows in _md_tables(md):
        if header[:3] == ["Model", "Batch input", "Batch output"]:
            for r in rows:
                batch[_clean_name(r[0])] = (_price(r[1]), _price(r[2]))

    records: List[Dict[str, Any]] = []
    for heading, header, rows in _md_tables(md):
        if heading != "Model pricing" or not header or "Base input tokens" not in header[1]:
            continue
        col = {name: idx for idx, name in enumerate(header)}
        for r in rows:
            name = _clean_name(r[0])
            inp, out = _price(r[col["Base input tokens"]]), _price(r[col["Output tokens"]])
            if not name or inp is None or out is None:
                continue
            # Prompt-size tiers ("Claude Haiku 5.5 (for prompts up to/over 100,000
            # tokens)") are one model: the lower tier is the standard price, the
            # higher tier becomes long-context pricing on the same record.
            tier = re.match(r"^(.*?)\s*\(for prompts (up to|over) [\d,]+ tokens\)$", name, re.I)
            if tier:
                base_name, kind = tier.group(1).strip(), tier.group(2).lower()
                batch_key = name
                name = base_name
                if kind == "over":
                    existing = next((x for x in records if x["modelName"] == base_name), None)
                    if existing:
                        existing["pricePerMInputTokensLongContext"] = inp
                        existing["pricePerMOutputTokensLongContext"] = out
                    continue
            else:
                batch_key = name
            b_in, b_out = batch.get(batch_key, batch.get(name, (None, None)))
            records.append(_record(
                "anthropic", name, None, inp, out, fetched_at, url,
                modality="multimodal",
                pricePerMCachedInputTokens=_price(r[col.get("Cache hits and refreshes", -1)]) if "Cache hits and refreshes" in col else None,
                pricePerMCacheWriteTokens=_price(r[col["5m cache writes"]]) if "5m cache writes" in col else None,
                pricePerMBatchInputTokens=b_in,
                pricePerMBatchOutputTokens=b_out,
            ))
    return records


def parse_openai(md: str, fetched_at: str, url: str = SOURCES["openai"]) -> List[Dict[str, Any]]:
    """Standard-tier text token prices. Long-context columns become extra fields;
    the Batch tier's prices are attached to the matching standard record."""
    records: Dict[str, Dict[str, Any]] = {}
    batch: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
    for line_heading, header, rows in _md_tables(md):
        m = re.match(r"^(.*?)\s+pricing data$", line_heading, re.I)
        tier = m.group(1).strip().lower() if m else None
        if tier not in ("standard", "batch") or not header or header[0] != "Model":
            continue
        col = {name.lower(): idx for idx, name in enumerate(header)}
        in_key = "short context input" if "short context input" in col else "input"
        out_key = "short context output" if "short context output" in col else "output"
        cached_key = "short context cached input" if "short context cached input" in col else "cached input"
        if in_key not in col or out_key not in col:
            continue
        for r in rows:
            model_id = _clean_name(r[0])
            inp, out = _price(r[col[in_key]]), _price(r[col[out_key]])
            if not model_id or inp is None or out is None:
                continue
            if tier == "batch":
                batch[model_id] = (inp, out)
                continue
            records[model_id] = _record(
                "openai", model_id, _slug(model_id), inp, out, fetched_at, url,
                pricePerMCachedInputTokens=_price(r[col[cached_key]]) if cached_key in col else None,
                pricePerMInputTokensLongContext=_price(r[col["long context input"]]) if "long context input" in col else None,
                pricePerMOutputTokensLongContext=_price(r[col["long context output"]]) if "long context output" in col else None,
            )
    for model_id, (b_in, b_out) in batch.items():
        if model_id in records:
            records[model_id]["pricePerMBatchInputTokens"] = b_in
            records[model_id]["pricePerMBatchOutputTokens"] = b_out
    return list(records.values())


_DATED_RE = re.compile(r"\b(through|until|starting|from)\s+([A-Z][a-z]+ \d{1,2}, \d{4})")
_PER_ITEM_RE = re.compile(r"\s*(?:/|per)\s*(?:image|song|request|second|minute|min)\b", re.I)


def _price_on(text: str, today: date) -> Optional[float]:
    """The per-token price in force on `today`.

    Cells can hold an introductory and a later price: "$0.75 through December
    31, 2026. $1.50 starting January 1, 2027." Otherwise the first amount is
    the text price. None when the first amount is per image, song, etc.
    """
    amounts = list(_PRICE_RE.finditer(text))
    for i, m in enumerate(amounts):
        tail = text[m.end():amounts[i + 1].start() if i + 1 < len(amounts) else len(text)]
        if _PER_ITEM_RE.match(tail):
            return None
        dated = _DATED_RE.search(tail)
        if dated:
            day = datetime.strptime(dated.group(2), "%B %d, %Y").date()
            if (today > day) if dated.group(1) in ("through", "until") else (today < day):
                continue
        return float(m.group(1))
    return None


def _google_name(heading: str, model_id: str) -> str:
    """Heading without links/emoji; "Gemini Carbon" (gemini-4-carbon) -> "Gemini 4 Carbon"."""
    name = re.sub(r"\s*[\U0001F000-\U0001FAFF]+", "", _clean_name(heading)).strip()
    version = re.match(r"gemini-(\d+(?:\.\d+)?)-", model_id)
    if version and name.startswith("Gemini ") and not re.search(r"\d", name):
        name = f"Gemini {version.group(1)} {name[len('Gemini '):]}"
    return name


def parse_google(md: str, fetched_at: str, url: str = SOURCES["google"]) -> List[Dict[str, Any]]:
    """Gemini Developer API: one '## Model {#id}' section per model, each with
    HTML tables per service tier. The first table is the Standard tier; its
    last column is the Paid Tier."""
    from bs4 import BeautifulSoup

    today = datetime.fromisoformat(fetched_at).date()
    records: List[Dict[str, Any]] = []
    for section in re.split(r"(?m)^## ", md)[1:]:
        head, _, body = section.partition("\n")
        m = re.search(r"\{#([^}]+)\}\s*$", head)
        table = re.search(r"<table\b.*?</table>", body, re.S)
        if not m or not table:
            continue
        model_id = m.group(1)
        prices: Dict[str, Optional[float]] = {}
        for row in BeautifulSoup(table.group(0), "html.parser").find_all("tr"):
            cells = [" ".join(c.get_text(" ").split()) for c in row.find_all(["th", "td"])]
            if len(cells) < 3:
                continue
            label, paid = cells[0].lower(), cells[-1]
            if label.startswith("input price"):
                prices["in"] = _price_on(paid, today)
            elif label.startswith("output price"):
                prices["out"] = _price_on(paid, today)
            elif label.startswith("context caching price"):
                prices["cache"] = _price_on(paid, today)
        if prices.get("in") is None or prices.get("out") is None:
            continue  # e.g. image/video/embedding models priced per item
        records.append(_record(
            "google", _google_name(head[:m.start()], model_id), model_id, prices["in"], prices["out"],
            fetched_at, url, modality="multimodal", pricePerMCachedInputTokens=prices.get("cache"),
        ))
    return records


def parse_xai(md: str, fetched_at: str, url: str = SOURCES["xai"]) -> List[Dict[str, Any]]:
    records: Dict[str, Dict[str, Any]] = {}
    for _h, header, rows in _md_tables(md):
        if not header or header[0] != "Model" or not any("Input" in h for h in header):
            continue
        col = {name: idx for idx, name in enumerate(header)}
        in_col = next(i for h, i in col.items() if h.startswith("Input"))
        out_col = next((i for h, i in col.items() if h.startswith("Output")), None)
        cached_col = next((i for h, i in col.items() if h.startswith("Cached")), None)
        ctx_col = col.get("Context")
        for r in rows:
            raw = _clean_name(r[0])
            model_id = re.sub(r"\s*\(.*\)\s*$", "", raw).strip()
            long_tier = bool(re.search(r"[≥>]=?\s*\d", raw))
            inp = _price(r[in_col])
            out = _price(r[out_col]) if out_col is not None else None
            if not model_id or inp is None or out is None:
                continue
            if long_tier:
                if model_id in records:
                    records[model_id]["pricePerMInputTokensLongContext"] = inp
                    records[model_id]["pricePerMOutputTokensLongContext"] = out
                continue
            records[model_id] = _record(
                "xai", model_id, _slug(model_id), inp, out, fetched_at, url,
                contextWindowK=_context_k(r[ctx_col]) if ctx_col is not None else None,
                pricePerMCachedInputTokens=_price(r[cached_col]) if cached_col is not None else None,
            )
    return list(records.values())


def parse_deepseek(md: str, fetched_at: str, url: str = SOURCES["deepseek"]) -> List[Dict[str, Any]]:
    """Models are columns; PEAK is the standard price, OFF-PEAK a discount."""
    for _h, header, rows in _md_tables(md):
        if not header or header[0] != "MODEL":
            continue
        model_cols = [i for i, h in enumerate(header) if h and h != "MODEL"]
        grid: Dict[Tuple[str, str], List[str]] = {}
        meta: Dict[str, List[str]] = {}
        for r in rows:
            if r[0].startswith("PRICING"):
                grid[(r[1].upper(), r[2].upper())] = r
            else:
                meta.setdefault(r[0].upper(), r)
        records = []
        for i in model_cols:
            model_id = re.sub(r"\(\d+\)$", "", header[i]).strip()
            get = lambda kind, period: _price(grid.get((kind, period), [""] * len(header))[i])  # noqa: E731
            inp = get("1M INPUT TOKENS / (CACHE MISS)", "PEAK")
            out = get("1M OUTPUT TOKENS", "PEAK")
            if inp is None or out is None:
                continue
            records.append(_record(
                "deepseek", model_id, _slug(model_id), inp, out, fetched_at, url,
                contextWindowK=_context_k(meta.get("CONTEXT LENGTH", [""] * len(header))[i]),
                pricePerMCachedInputTokens=get("1M INPUT TOKENS / (CACHE HIT)", "PEAK"),
                pricePerMInputTokensOffPeak=get("1M INPUT TOKENS / (CACHE MISS)", "OFF-PEAK"),
                pricePerMOutputTokensOffPeak=get("1M OUTPUT TOKENS", "OFF-PEAK"),
            ))
        return records
    return []


PARSERS: Dict[str, Callable[..., List[Dict[str, Any]]]] = {
    "anthropic": parse_anthropic,
    "openai": parse_openai,
    "google": parse_google,
    "xai": parse_xai,
    "deepseek": parse_deepseek,
}


# ---------------------------------------------------------------------------
# Context windows (pricing pages don't list them; the official models pages do)
# ---------------------------------------------------------------------------

CONTEXT_SOURCES: Dict[str, str] = {
    "anthropic": "https://platform.claude.com/docs/en/about-claude/models/overview.md",
    "google": "https://aistudio.google.com/docs/models.md",
}


def parse_anthropic_context(md: str) -> Dict[str, int]:
    """{model slug: context K} from the 'Model | Capabilities: Context window' table."""
    out: Dict[str, int] = {}
    for _h, header, rows in _md_tables(md):
        if not header or header[0] != "Model":
            continue
        ctx_col = next((i for i, h in enumerate(header) if "Context window" in h), None)
        if ctx_col is None:
            continue
        for r in rows:
            k = _context_k(r[ctx_col])
            if k:
                out[_slug(_clean_name(r[0]))] = k
    return out


def parse_google_context(md: str) -> Dict[str, int]:
    """{model id: context K} from '*Model code* `id`' followed by '*Context* **1M tokens**'."""
    out: Dict[str, int] = {}
    current = None
    for line in md.splitlines():
        m = re.search(r"\*Model code\*\s+`([a-z0-9.\-]+)`", line)
        if m:
            current = m.group(1)
            continue
        m = re.search(r"\*Context\*\s+\*\*([0-9.,]+\s*[KkMm])", line)
        if m and current:
            out[current] = _context_k(m.group(1)) or 0
            current = None
    return {k: v for k, v in out.items() if v}


CONTEXT_PARSERS: Dict[str, Callable[[str], Dict[str, int]]] = {
    "anthropic": parse_anthropic_context,
    "google": parse_google_context,
}


def add_context_windows(vendor: str, records: List[Dict[str, Any]], session: Any) -> None:
    """Fill contextWindowK from the vendor's models page. Never fails the fetch."""
    url = CONTEXT_SOURCES.get(vendor)
    if not url:
        return
    try:
        resp = session.get(url, timeout=60)
        resp.raise_for_status()
        contexts = CONTEXT_PARSERS[vendor](resp.text)
    except Exception as exc:  # pricing still publishes without context windows
        logger.warning(f"{vendor}: context windows unavailable ({exc})")
        return
    filled = 0
    for rec in records:
        if rec.get("contextWindowK") is None and rec["instanceType"] in contexts:
            rec["contextWindowK"] = contexts[rec["instanceType"]]
            filled += 1
    logger.info(f"{vendor}: context window for {filled}/{len(records)} models")


# ---------------------------------------------------------------------------
# Fetch + entry points
# ---------------------------------------------------------------------------

def fetch_vendor(vendor: str) -> List[Dict[str, Any]]:
    url = SOURCES[vendor]
    session = make_session()
    resp = session.get(url, timeout=60)
    resp.raise_for_status()
    if "markdown" not in resp.headers.get("Content-Type", "") and "text/plain" not in resp.headers.get("Content-Type", ""):
        raise RuntimeError(f"{vendor}: expected Markdown from {url}, got {resp.headers.get('Content-Type')}")
    fetched_at = datetime.now(timezone.utc).isoformat()
    records = PARSERS[vendor](resp.text, fetched_at, url)
    add_context_windows(vendor, records, session)
    if len(records) < MIN_MODELS[vendor]:
        raise RuntimeError(
            f"{vendor}: parsed only {len(records)} models from {url} — page layout may have changed"
        )
    logger.info(f"{vendor}: {len(records)} models")
    return records


def fetch_data(provider: str) -> List[Dict[str, Any]]:
    """Dispatcher called by the extras orchestrator."""
    if provider not in SOURCES:
        raise ValueError(f"Unsupported vendor: {provider!r}")
    return fetch_vendor(provider)


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Fetch first-party LLM API pricing")
    parser.add_argument("--vendor", default="all", choices=[*SOURCES, "all"])
    args = parser.parse_args(argv)
    vendors = list(SOURCES) if args.vendor == "all" else [args.vendor]
    failed = 0
    for vendor in vendors:
        try:
            records = fetch_vendor(vendor)
        except Exception as exc:
            logger.error(f"{vendor}: {exc}")
            failed += 1
            continue
        out = OUTPUT_DIR / f"{vendor}.ai.raw.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
        logger.info(f"wrote {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

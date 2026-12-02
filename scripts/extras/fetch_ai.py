#!/usr/bin/env python3
"""AI/LLM model pricing fetcher for CloudPriceFinder.

Fetches token-based pricing for:
  - AWS Bedrock  (HTML scrape of aws.amazon.com/bedrock/pricing/)
  - GCP Vertex AI (Cloud Billing Catalog API)
  - Azure OpenAI  (Azure Retail Prices API)

Output:
  data/providers/aws.ai.raw.json
  data/providers/gcp.ai.raw.json
  data/providers/azure.ai.raw.json

Usage:
  python scripts/extras/fetch_ai.py [--provider aws|gcp|azure|all]
  python scripts/extras/fetch_ai.py --provider aws
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import provider_products  # noqa: E402  (scripts/extras is on sys.path)

import requests

# ---------------------------------------------------------------------------
# Path setup — scripts/extras/ is two levels below the repo root
# ---------------------------------------------------------------------------
_SCRIPT_DIR = Path(__file__).resolve().parent   # scripts/extras/
_REPO_ROOT = _SCRIPT_DIR.parent.parent          # repo root
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.http_client import USER_AGENT, make_session, get_json, redact

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fetch_ai")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
NOW = datetime.now(timezone.utc).isoformat()
OUTPUT_DIR = _REPO_ROOT / "data" / "providers"

AWS_BEDROCK_PRICING_URL = "https://aws.amazon.com/bedrock/pricing/"
GCP_BILLING_BASE = "https://cloudbilling.googleapis.com/v1"
AZURE_RETAIL_URL = "https://prices.azure.com/api/retail/prices"
AZURE_API_VERSION = "2023-01-01-preview"

# ---------------------------------------------------------------------------
# Models to exclude (image generation, audio synthesis, embeddings, etc.)
# ---------------------------------------------------------------------------
_SKIP_KEYWORDS = frozenset([
    "dall-e", "imagen", "stable diffusion", "midjourney",
    "image generation", "imagegeneration",
    "embedding", "embeddings",
    "whisper", "text-to-speech", "tts",
    "vision ai", "natural language api",
    "speech", "translation api",
])


def _is_excluded_model(name: str) -> bool:
    name_lower = name.lower()
    return any(kw in name_lower for kw in _SKIP_KEYWORDS)


# ---------------------------------------------------------------------------
# Known model metadata  (context_window_K, modality)
# Keyed by lowercase fragment matched against the model slug
# ---------------------------------------------------------------------------
_MODEL_META: Dict[str, Tuple[Optional[int], str]] = {
    # Claude 4.x
    "claude-opus-4":          (200,   "multimodal"),
    "claude-sonnet-4":        (200,   "multimodal"),
    "claude-haiku-4":         (200,   "multimodal"),
    # Claude 3.x
    "claude-3-7-sonnet":      (200,   "multimodal"),
    "claude-3-5-sonnet":      (200,   "multimodal"),
    "claude-3-5-haiku":       (200,   "multimodal"),
    "claude-3-opus":          (200,   "multimodal"),
    "claude-3-sonnet":        (200,   "multimodal"),
    "claude-3-haiku":         (200,   "multimodal"),
    # Meta Llama 4
    "llama-4-maverick":       (1000,  "multimodal"),
    "llama-4-scout":          (10000, "multimodal"),
    "llama-4":                (1000,  "multimodal"),
    # Meta Llama 3.x
    "llama-3-3":              (128,   "text"),
    "llama-3-2":              (128,   "multimodal"),
    "llama-3-1":              (128,   "text"),
    "llama-3":                (8,     "text"),
    # Mistral / Codestral / Pixtral
    "pixtral":                (128,   "multimodal"),
    "codestral":              (256,   "text"),
    "mistral-large":          (128,   "text"),
    "mistral-medium":         (128,   "text"),
    "mistral-small":          (32,    "text"),
    "mistral-7b":             (32,    "text"),
    "mixtral":                (32,    "text"),
    # Cohere Command
    "command-a":              (256,   "multimodal"),
    "command-r-plus":         (128,   "multimodal"),
    "command-r":              (128,   "text"),
    # Amazon
    "nova-premier":           (300,   "multimodal"),
    "nova-pro":               (300,   "multimodal"),
    "nova-lite":              (300,   "multimodal"),
    "nova-micro":             (128,   "text"),
    "titan-text-premier":     (32,    "text"),
    "titan-text-express":     (8,     "text"),
    "titan-text-lite":        (4,     "text"),
    # AI21 Jamba
    "jamba":                  (256,   "text"),
    # DeepSeek
    "deepseek-r1":            (128,   "text"),
    "deepseek-v3":            (128,   "text"),
    "deepseek":               (128,   "text"),
    # xAI Grok
    "grok-4":                 (2000,  "multimodal"),
    "grok-3":                 (131,   "multimodal"),
    "grok-2":                 (131,   "multimodal"),
    "grok":                   (131,   "multimodal"),
    # Microsoft Phi
    "phi-4-mini":             (16,    "multimodal"),
    "phi-4":                  (16,    "multimodal"),
    "phi-3-5":                (128,   "multimodal"),
    "phi-3":                  (128,   "multimodal"),
    # Google Gemma
    "gemma-3":                (128,   "multimodal"),
    "gemma-2":                (8,     "multimodal"),
    "gemma":                  (8,     "multimodal"),
    # Gemini 3.x
    "gemini-3-1-pro":         (1000,  "multimodal"),
    "gemini-3":               (1000,  "multimodal"),
    # Gemini 2.5
    "gemini-2-5-flash-lite":  (1000,  "multimodal"),
    "gemini-2-5-pro":         (1000,  "multimodal"),
    "gemini-2-5-flash":       (1000,  "multimodal"),
    # Gemini 2.0
    "gemini-2-0-flash":       (1000,  "multimodal"),
    "gemini-2-0":             (1000,  "multimodal"),
    # Gemini 1.x
    "gemini-1-5-pro":         (2000,  "multimodal"),
    "gemini-1-5-flash":       (1000,  "multimodal"),
    "gemini-1-0-pro":         (32,    "text"),
    "gemini-1-pro":           (32,    "text"),
    # GPT-5 (includes GPT-5.4, GPT-5.5 as substrings)
    "gpt-5-nano":             (128,   "multimodal"),
    "gpt-5-mini":             (128,   "multimodal"),
    "gpt-5":                  (128,   "multimodal"),
    # OpenAI open-weight models (GPT OSS 20B / 120B on Bedrock)
    "gpt-oss":                (128,   "text"),
    # GPT-4.1
    "gpt-4-1":                (1000,  "multimodal"),
    # GPT-4o
    "gpt-4o-mini":            (128,   "multimodal"),
    "gpt-4o":                 (128,   "multimodal"),
    # GPT-4
    "gpt-4-turbo":            (128,   "multimodal"),
    "gpt-4-32k":              (32,    "text"),
    "gpt-4":                  (8,     "text"),
    # GPT-3.5
    "gpt-35-turbo-16k":       (16,    "text"),
    "gpt-35-turbo":           (16,    "text"),
    # OpenAI o-series
    "o4-mini":                (200,   "multimodal"),
    "o4":                     (200,   "multimodal"),
    "o3-mini":                (200,   "text"),
    "o3":                     (200,   "text"),
    "o1-mini":                (128,   "text"),
    "o1":                     (200,   "text"),
}


def _get_model_meta(slug: str) -> Tuple[Optional[int], str]:
    slug_lower = slug.lower()
    for key, meta in sorted(_MODEL_META.items(), key=lambda x: -len(x[0])):
        if key in slug_lower:
            return meta
    return (None, "text")


# ---------------------------------------------------------------------------
# Slug / family helpers
# ---------------------------------------------------------------------------
def _slugify(name: str) -> str:
    s = name.lower()
    # Preserve dots between digits as hyphens (e.g. "3.5" -> "3-5")
    s = re.sub(r"(\d)\.(\d)", r"\1-\2", s)
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_]+", "-", s)
    return re.sub(r"-+", "-", s).strip("-")


_VARIANT_SUFFIXES = frozenset([
    "sonnet", "haiku", "opus", "flash", "pro", "turbo", "mini", "lite",
    "micro", "nano", "large", "small", "medium", "instruct", "vision",
    "chat", "it", "preview", "express", "premier", "plus", "inference",
    "fast", "reasoning", "thinking",
])

_SIZE_RE = re.compile(r"^\d+[bBkKmMgGtT]+$")
_DATE_RE = re.compile(r"-\d{8,}$")


def _extract_family(slug: str) -> str:
    s = _DATE_RE.sub("", slug)
    parts = s.split("-")
    while parts and (parts[-1].lower() in _VARIANT_SUFFIXES or _SIZE_RE.match(parts[-1])):
        parts.pop()
    return "-".join(parts) if parts else s


# ---------------------------------------------------------------------------
# Deduplication: collapse records with identical (model, input_price, output_price)
# into a single record with a merged regions list
# ---------------------------------------------------------------------------
def _dedup_records(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: Dict[Tuple, Dict[str, Any]] = {}
    for rec in records:
        key = (
            rec["instanceType"],
            rec.get("pricePerMInputTokens"),
            rec.get("pricePerMOutputTokens"),
        )
        if key in seen:
            merged = set(seen[key]["regions"]) | set(rec.get("regions", []))
            seen[key]["regions"] = sorted(merged)
        else:
            seen[key] = {**rec, "regions": sorted(rec.get("regions", []))}
    return list(seen.values())


# ===========================================================================
# AWS Bedrock — HTML scrape
# ===========================================================================

AWS_BEDROCK_MODEL_SLUGS: Dict[str, str] = {
    # Exact lower-case match → canonical instanceType slug
    # Claude 4.x — multiple display-name formats observed on Bedrock pricing page
    "claude opus 4.7":            "claude-opus-4-7",
    "claude opus 4":              "claude-opus-4-7",
    "claude 4 opus":              "claude-opus-4-7",
    "claude sonnet 4.6":          "claude-sonnet-4-6",
    "claude sonnet 4":            "claude-sonnet-4-6",
    "claude 4 sonnet":            "claude-sonnet-4-6",
    "claude haiku 4.5":           "claude-haiku-4-5-20251001",
    "claude haiku 4":             "claude-haiku-4-5-20251001",
    "claude 4 haiku":             "claude-haiku-4-5-20251001",
    # Claude 3.x
    "claude 3.7 sonnet":          "claude-3-7-sonnet-20250219",
    "claude 3.5 sonnet v2":       "claude-3-5-sonnet-20241022",
    "claude 3.5 sonnet":          "claude-3-5-sonnet-20240620",
    "claude 3.5 haiku":           "claude-3-5-haiku-20241022",
    "claude 3 opus":              "claude-3-opus-20240229",
    "claude 3 sonnet":            "claude-3-sonnet-20240229",
    "claude 3 haiku":             "claude-3-haiku-20240307",
    "amazon nova premier":        "nova-premier",
    "amazon nova pro":            "nova-pro",
    "amazon nova lite":           "nova-lite",
    "amazon nova micro":          "nova-micro",
    # Meta Llama 4
    "llama 4 maverick":           "llama-4-maverick-17b-instruct",
    "meta llama 4 maverick":      "llama-4-maverick-17b-instruct",
    "llama 4 scout":              "llama-4-scout-17b-instruct",
    "meta llama 4 scout":         "llama-4-scout-17b-instruct",
    # Meta Llama 3.x
    "llama 3.3 70b instruct":     "llama-3-3-70b-instruct",
    "llama 3.2 90b vision":       "llama-3-2-90b-vision-instruct",
    "llama 3.2 11b vision":       "llama-3-2-11b-vision-instruct",
    "llama 3.2 3b instruct":      "llama-3-2-3b-instruct",
    "llama 3.2 1b instruct":      "llama-3-2-1b-instruct",
    "llama 3.1 405b instruct":    "llama-3-1-405b-instruct",
    "llama 3.1 70b instruct":     "llama-3-1-70b-instruct",
    "llama 3.1 8b instruct":      "llama-3-1-8b-instruct",
    "llama 3 70b instruct":       "llama-3-70b-instruct",
    "llama 3 8b instruct":        "llama-3-8b-instruct",
    "mistral large":              "mistral-large-2402",
    "mistral small":              "mistral-small-2402",
    "mistral 7b instruct":        "mistral-7b-instruct-v0-2",
    "mixtral 8x7b instruct":      "mixtral-8x7b-instruct-v0-1",
    "command r+":                 "command-r-plus",
    "command r":                  "command-r",
    "titan text premier":         "titan-text-premier-v1",
    "titan text express":         "titan-text-express-v1",
    "titan text lite":            "titan-text-lite-v1",
    "jamba 1.5 large":            "jamba-1-5-large",
    "jamba 1.5 mini":             "jamba-1-5-mini",
    # OpenAI on Bedrock (limited preview April 2026)
    "gpt-5.4":                    "gpt-5-4",
    "gpt 5.4":                    "gpt-5-4",
    "openai gpt-5.4":             "gpt-5-4",
    "gpt-5.5":                    "gpt-5-5",
    "gpt 5.5":                    "gpt-5-5",
    "openai gpt-5.5":             "gpt-5-5",
    "gpt oss 20b":                "gpt-oss-20b",
    "gpt oss 120b":               "gpt-oss-120b",
    # DeepSeek
    "deepseek r1":                "deepseek-r1",
    "deepseek-r1":                "deepseek-r1",
    "deepseek r1 0528":           "deepseek-r1-0528",
    "deepseek v3":                "deepseek-v3",
    # Google Gemma (available via Bedrock Marketplace)
    "gemma 3 27b":                "gemma-3-27b",
    "gemma 3 12b":                "gemma-3-12b",
    "gemma 3 4b":                 "gemma-3-4b",
    "gemma 3 1b":                 "gemma-3-1b",
    # Writer Palmyra
    "palmyra x5":                 "palmyra-x5",
    "palmyra x4":                 "palmyra-x4",
}


def _aws_model_to_slug(display_name: str) -> str:
    key = display_name.lower().strip()
    # Try exact and substring matches
    for known, slug in AWS_BEDROCK_MODEL_SLUGS.items():
        if known == key or known in key:
            return slug
    return _slugify(display_name)


def _parse_price_value(text: str, headers: List[str], col_idx: int) -> Optional[float]:
    """
    Return USD per 1M tokens from a price cell.

    Detects whether the table header indicates per-1K or per-1M tokens and
    scales accordingly.  Falls back to a magnitude heuristic when headers
    are ambiguous.
    """
    text = text.strip().replace(",", "")
    m = re.search(r"\$?([\d.]+)", text)
    if not m:
        return None
    price = float(m.group(1))
    if price == 0:
        return None

    # Try to determine the unit from the column header
    header = headers[col_idx].lower() if col_idx < len(headers) else ""
    if "1k" in header or "1,000" in header or "per 1k" in header:
        return round(price * 1_000.0, 6)   # per-1K -> per-1M
    if "1m" in header or "million" in header or "per 1m" in header:
        return round(price, 6)              # already per-1M

    # Heuristic: prices below $0.05 are almost certainly per-1K tokens
    # (the cheapest models cost ~$0.035/1M; that would be $0.000035/1K,
    # well below the threshold, so per-1K prices are identifiable).
    if price < 0.05:
        return round(price * 1_000.0, 6)
    return round(price, 6)


def _parse_bedrock_html(html: str) -> List[Dict[str, Any]]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    records: List[Dict[str, Any]] = []
    tables = soup.find_all("table")
    logger.info(f"AWS Bedrock: found {len(tables)} tables in HTML")

    if not tables:
        raise ValueError("No <table> elements found — page structure may have changed")

    for table in tables:
        rows = table.find_all("tr")
        if not rows:
            continue

        # Parse header row
        header_cells = rows[0].find_all(["th", "td"])
        headers = [c.get_text(separator=" ", strip=True).lower() for c in header_cells]

        # Must have an input-token price column and an output-token price column
        input_idx = next(
            (i for i, h in enumerate(headers) if "input" in h and "output" not in h),
            None,
        )
        output_idx = next(
            (i for i, h in enumerate(headers) if "output" in h and "input" not in h),
            None,
        )
        if input_idx is None or output_idx is None:
            continue

        # Find model name column (first column that mentions "model" or is column 0)
        model_idx = next(
            (i for i, h in enumerate(headers) if "model" in h),
            0,
        )

        for row in rows[1:]:
            cells = row.find_all(["td", "th"])
            if len(cells) <= max(input_idx, output_idx):
                continue

            model_text = cells[model_idx].get_text(separator=" ", strip=True) if model_idx < len(cells) else ""
            input_text = cells[input_idx].get_text(separator=" ", strip=True)
            output_text = cells[output_idx].get_text(separator=" ", strip=True) if output_idx < len(cells) else ""

            if not model_text or model_text.lower() in ("model", "model id", "models"):
                continue
            if _is_excluded_model(model_text):
                continue

            input_price = _parse_price_value(input_text, headers, input_idx)
            if input_price is None:
                continue
            # Sanity gate: realistic LLM per-1M token prices are < $500;
            # larger values are likely scraping artifacts (throughput, context sizes, etc.)
            if input_price > 500:
                continue
            output_price = _parse_price_value(output_text, headers, output_idx)

            slug = _aws_model_to_slug(model_text)
            family = _extract_family(slug)
            ctx_k, modality = _get_model_meta(slug)

            records.append({
                "provider": "aws",
                "type": "ai-model",
                "instanceType": slug,
                "family": family,
                "modelName": model_text,
                "priceUSD_hourly": None,
                "pricePerMInputTokens": input_price,
                "pricePerMOutputTokens": output_price,
                "contextWindowK": ctx_k,
                "modality": modality,
                "regions": ["us-east-1"],
                "source": "aws_bedrock_pricing_page",
                "lastUpdated": NOW,
                "pricingModel": "on-demand",
            })

    if not records:
        raise ValueError(
            "Parsed 0 model records from pricing tables — page structure may have changed"
        )
    return records


def fetch_aws_bedrock() -> List[Dict[str, Any]]:
    url = AWS_BEDROCK_PRICING_URL
    print(f"AWS Bedrock: fetching {url}", flush=True)
    logger.info(f"Fetching AWS Bedrock pricing from: {url}")

    try:
        session = make_session()
        session.headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        resp = session.get(url, timeout=30)
        resp.raise_for_status()
        html = resp.text
    except Exception as exc:
        print(
            f"WARNING: failed to fetch AWS Bedrock pricing page ({url}): {exc}",
            file=sys.stderr,
        )
        logger.warning("AWS fetch failed: %s", exc)
        return []

    try:
        records = _parse_bedrock_html(html)
    except Exception as exc:
        print(
            f"WARNING: failed to parse AWS Bedrock pricing page ({url}): {exc}",
            file=sys.stderr,
        )
        logger.warning("AWS parse failed: %s", exc)
        return []

    logger.info("AWS Bedrock: parsed %d model records", len(records))
    return records


# ===========================================================================
# GCP Vertex AI — Cloud Billing Catalog API
# ===========================================================================

VERTEX_AI_SERVICE_NAME = "Vertex AI"
VERTEX_AI_SERVICE_ID = "C7E2-9256-1C43"  # fallback if the name ever changes

def _gcp_extract_unit_price(pricing_info: List[Dict]) -> Tuple[Optional[float], str]:
    if not pricing_info:
        return None, ""
    expr = pricing_info[0].get("pricingExpression", {})
    usage_unit = expr.get("usageUnit", "")
    tiers = expr.get("tieredRates", [])
    if not tiers:
        return None, usage_unit
    for tier in tiers:
        if tier.get("startUsageAmount", 0) == 0:
            up = tier.get("unitPrice", {})
            price = int(up.get("units", 0)) + int(up.get("nanos", 0)) / 1_000_000_000.0
            return price, usage_unit
    up = tiers[0].get("unitPrice", {})
    price = int(up.get("units", 0)) + int(up.get("nanos", 0)) / 1_000_000_000.0
    return price, usage_unit


def _gcp_get_adc_credentials():
    try:
        import google.auth
        import google.auth.transport.requests as g_transport
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-billing.readonly"]
        )
        creds.refresh(g_transport.Request())
        return creds
    except Exception as exc:
        logger.debug("GCP ADC not available: %s", exc)
        return None


def _gcp_make_session(api_key: Optional[str]) -> requests.Session:
    session = make_session()
    if not api_key:
        creds = _gcp_get_adc_credentials()
        if creds:
            try:
                import google.auth.transport.requests as g_transport
                creds.refresh(g_transport.Request())
                session.headers["Authorization"] = f"Bearer {creds.token}"
            except Exception:
                pass
    return session


def _gcp_paginate_skus(session: requests.Session, service_id: str, api_key: Optional[str]):
    url = f"{GCP_BILLING_BASE}/services/{service_id}/skus"
    page_token = None
    while True:
        params: Dict[str, Any] = {"pageSize": 5000, "currencyCode": "USD"}
        if api_key:
            params["key"] = api_key
        if page_token:
            params["pageToken"] = page_token
        data = get_json(session, url, params=params)
        yield from data.get("skus", [])
        page_token = data.get("nextPageToken")
        if not page_token:
            break


def _gcp_load_api_key() -> Optional[str]:
    api_key = os.environ.get("GCP_API_KEY", "").strip() or None
    if not api_key:
        env_path = _REPO_ROOT / ".env"
        if env_path.exists():
            for line in env_path.read_text().splitlines():
                if line.strip().startswith("GCP_API_KEY="):
                    api_key = line.split("=", 1)[1].strip().strip('"').strip("'") or None
                    break
    return api_key


# The catalogue has one SKU per (model, endpoint, modality, direction, tier,
# context band), e.g. "Gemini 3.5 Flash Global Text Input - Predictions" or
# "Gemini 3.5 Flash Regional Text Output Priority - Predictions". Each SKU is
# parsed into an entry, then the entries are grouped into one record per model
# using the standard on-demand tier (see _vertex_build_records).
#
# Units: token SKUs are usageUnit "count" (one token) with displayQuantity
# 1,000,000, so unitPrice * 1e6 is the price per 1M tokens. Legacy models
# (Gemini 1.x, PaLM, Codey) are billed per character and show
# displayQuantity 1,000 ("per 1k characters"); they are not converted to
# tokens (there is no exact ratio) and are skipped.

# Preference when a model is sold on several endpoints. "unmarked" is a SKU
# with no Global/Regional word (older models, a single global price).
_VERTEX_ENDPOINT_RANK: Dict[str, int] = {
    "global": 0, "unmarked": 1, "regional": 2, "us": 3, "eu": 4,
}

# Models the shared _MODEL_META matches too loosely ("gemma" -> 8K).
_VERTEX_META_OVERRIDES: Dict[str, Tuple[Optional[int], str]] = {
    "gemma-4": (None, "multimodal"),
}

# Model-name words marking variants that are not the public base model.
_VERTEX_SKIP_VARIANTS = ("codemender", "tuned", "cyber", "permissive")

_VERTEX_MAAS_PREFIX = re.compile(
    r"^Cloud Vertex AI Model Garden Model as a Service\s+", re.I)

# "<model> [Global|Regional] [Thinking] Text Input|Output <rest>" or
# "<model> [Global|Regional] Input Text Caching <rest>"
_VERTEX_GEMINI_RE = re.compile(
    r"^(?P<model>.+?)\s+(?:(?P<ep>Global|Regional)\s+)?"
    r"(?P<body>(?:Thinking\s+)?(?P<mod1>Text|Audio|Image|Video)\s+(?P<dir>Input|Output)"
    r"|Input\s+(?P<mod2>Text|Audio|Image|Video)\s+Caching)"
    r"(?P<rest>.*)$",
    re.I,
)

# Model Garden MaaS: "<model> [Batch] [Cached [Text]] Input|Output [Token(s)]"
_VERTEX_MAAS_RE = re.compile(
    r"^(?P<model>.+?)\s+(?P<batch>Batch\s+)?(?P<cached>Cached\s+(?:Text\s+)?)?"
    r"(?P<dir>Input|Output)(?:\s+Tokens?)?$",
    re.I,
)

# Anthropic on Vertex: "Claude Opus 5 5 — Input Tokens — global —
# Context Window Size from 0 to 200000 Tokens"
_VERTEX_CLAUDE_RE = re.compile(
    r"^(?P<model>Claude\s.+?)\s+—\s+(?P<kind>.+?)\s+—\s+(?P<ep>\w+)\s+—\s+"
    r"Context Window Size from (?P<lo>\d+) to (?P<hi>\d+) Tokens$",
    re.I,
)

_VERTEX_CLAUDE_KINDS: Dict[str, Tuple[str, str]] = {
    "input tokens":                ("input", "standard"),
    "output tokens":               ("output", "standard"),
    "input cache read tokens":     ("cached", "standard"),
    "offline batch input tokens":  ("input", "batch"),
    "offline batch output tokens": ("output", "batch"),
}


def _gcp_unit_price_per_m(sku: Dict[str, Any]) -> Tuple[Optional[float], str]:
    """(price per 1M tokens, unit kind) for a SKU.

    kind is "token", "character" (legacy per-character billing, price is per
    1M characters and must not be compared with token prices) or "unknown"."""
    price, usage_unit = _gcp_extract_unit_price(sku.get("pricingInfo", []))
    if price is None:
        return None, "unknown"
    pricing = sku.get("pricingInfo") or [{}]
    expr = pricing[0].get("pricingExpression", {})
    unit_desc = str(expr.get("usageUnitDescription", "")).lower()
    desc = sku.get("description", "").lower()
    if "character" in desc or "character" in unit_desc:
        return round(price * 1_000_000, 6), "character"
    if usage_unit.lower() in ("count", "token", "{token}"):
        display_qty = expr.get("displayQuantity")
        if display_qty == 1000:
            # Gemini 1.x / PaLM / Codey: "per 1k characters" pricing.
            return round(price * 1_000_000, 6), "character"
        if display_qty == 1_000_000:
            return round(price * 1_000_000, 6), "token"
    return None, "unknown"


def _vertex_model_key(name: str) -> str:
    return re.sub(r"[\s_-]+", "-", name.strip().lower())


def _vertex_clean_name(name: str) -> str:
    name = re.sub(r"\s+", " ", name).strip(" -")
    name = re.sub(r"\bFlash Lite\b", "Flash-Lite", name, flags=re.I)
    name = re.sub(r"^OpenAI\s+", "", name, flags=re.I)
    name = re.sub(r"\bLlama(\d)", r"Llama \1", name)
    name = re.sub(r"\bGemma-(\d)", r"Gemma \1", name)
    name = re.sub(r"\bDeepseek\b", "DeepSeek", name)
    # "Gemini 3.0 Pro" is sold as "Gemini 3 Pro" (2.0 keeps its ".0").
    name = re.sub(r"\b(Gemini [3-9])\.0\b", r"\1", name)
    return name


def _vertex_tier(rest: str) -> str:
    low = rest.lower()
    for word, tier in (("batch", "batch"), ("deferred", "deferred"),
                       ("off-peak", "offpeak"), ("offpeak", "offpeak"),
                       ("flex", "flex"), ("priority", "priority"),
                       ("provisioned", "provisioned")):
        if word in low:
            return tier
    return "standard"   # "- Predictions", "- Online Predictions", "Online", ""


def _vertex_parse_sku(sku: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Parse one Vertex AI SKU into zero or more price entries.

    An entry is {key, name, kind (input|output|cached|cache_write), tier,
    endpoint, long, thinking, ga, price, unit, skip, contextK}. ``skip`` holds
    a reason for entries that are recognised but not used (variant models,
    non-text modalities, character units). Most SKUs give one entry; a SKU
    shared by several models ("Gemini 3.0 Pro / 3.1 Pro / ...") gives one per
    model."""
    desc = re.sub(r"\s+", " ", sku.get("description", "")).strip()
    if not desc or _is_excluded_model(desc):
        return []

    base: Dict[str, Any] = {"long": False, "thinking": False, "ga": False,
                            "skip": None, "contextK": None}
    names: List[str] = []

    m = _VERTEX_CLAUDE_RE.match(desc)
    if m:
        kind_tier = _VERTEX_CLAUDE_KINDS.get(m.group("kind").lower())
        if kind_tier is None:
            if m.group("kind").lower().startswith("input cache write tokens (ttl 300"):
                kind_tier = ("cache_write", "standard")
            else:
                return []
        model = re.sub(r"(\d) (\d)$", r"\1.\2", m.group("model").strip())
        base.update(kind=kind_tier[0], tier=kind_tier[1],
                    endpoint=m.group("ep").lower(), long=int(m.group("lo")) > 0,
                    contextK=int(m.group("hi")) // 1000)
        names = [model]
    else:
        maas = bool(_VERTEX_MAAS_PREFIX.match(desc))
        stripped = _VERTEX_MAAS_PREFIX.sub("", desc)
        g = _VERTEX_GEMINI_RE.match(stripped) if not maas else None
        if g and g.group("model").lower().startswith("gemini"):
            modality = (g.group("mod1") or g.group("mod2")).lower()
            body, rest = g.group("body").lower(), g.group("rest")
            cached = "caching" in body or "caching" in rest.lower()
            direction = "input" if (g.group("dir") or "input").lower() == "input" else "output"
            model = g.group("model").strip(" -")
            ga = bool(re.search(r"\bGA\b", model, re.I))
            model = re.sub(r"\s+GA\b", "", model, flags=re.I)
            low_model = model.lower()
            skip = next((v for v in _VERTEX_SKIP_VARIANTS if v in low_model), None)
            if skip is None and modality != "text":
                skip = f"{modality} modality"
            base.update(
                kind="cached" if cached else direction,
                tier=_vertex_tier(rest),
                endpoint=(g.group("ep") or "unmarked").lower(),
                long=bool(re.search(r"\blong\b", rest, re.I)),
                thinking=body.startswith("thinking") or "thinking" in rest.lower(),
                ga=ga, skip=skip,
            )
            # "Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image": one SKU, several models.
            parts = [p.strip() for p in model.split(" / ")]
            prefix = parts[0].split(" ")[0]
            for i, part in enumerate(parts):
                if i and not part.lower().startswith(prefix.lower()):
                    part = f"{prefix} {part}"
                names.append(part)
        else:
            mm = _VERTEX_MAAS_RE.match(stripped)
            if not mm:
                return []
            cached = bool(mm.group("cached"))
            base.update(
                kind="cached" if cached else mm.group("dir").lower(),
                tier="batch" if mm.group("batch") else "standard",
                # Model Garden MaaS is a single global price.
                endpoint="global",
                maas=maas,
            )
            names = [mm.group("model")]
            low_model = names[0].lower()
            base["skip"] = next((v for v in _VERTEX_SKIP_VARIANTS if v in low_model), None)

    price, unit = _gcp_unit_price_per_m(sku)
    if price is None:
        return []
    if unit != "token" and not base["skip"]:
        base["skip"] = f"{unit} units"
    out = []
    for raw in names:
        name = _vertex_clean_name(raw)
        if not name:
            continue
        out.append({**base, "key": _vertex_model_key(name), "name": name,
                    "price": price, "unit": unit, "description": desc})
    return out


def _vertex_pick(entries: List[Dict[str, Any]], kind: str, tier: str, long: bool,
                 endpoint: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Best entry of a kind/tier/context band: preferred endpoint first, then
    plain over "thinking" output."""
    cands = [e for e in entries
             if e["kind"] == kind and e["tier"] == tier and e["long"] == long
             and (endpoint is None or e["endpoint"] == endpoint)]
    if not cands:
        return None
    return min(cands, key=lambda e: (_VERTEX_ENDPOINT_RANK.get(e["endpoint"], 9),
                                     e["thinking"], e["price"]))


def _vertex_build_records(skus: List[Dict[str, Any]], fetched_at: str = NOW,
                          ) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Group Vertex AI SKUs into one record per model.

    Standard tier = on-demand "Predictions"/"Online Predictions" text input
    and output on the global endpoint when sold there, else the unmarked or
    regional endpoint. Cached-input, batch and long-context (>200K prompt)
    prices from the same endpoint fill the optional fields used by the vendor
    records. Returns (records, skipped-reason counts)."""
    skipped: Dict[str, int] = {}

    def skip(reason: str, n: int = 1) -> None:
        skipped[reason] = skipped.get(reason, 0) + n

    by_model: Dict[str, List[Dict[str, Any]]] = {}
    for sku in skus:
        for e in _vertex_parse_sku(sku):
            if e["skip"]:
                skip(e["skip"])
                continue
            by_model.setdefault(e["key"], []).append(e)

    # A partner-model SKU without the "Model Garden Model as a Service" prefix
    # ("Llama 4 Maverick Output Tokens") only counts when the model is known.
    for key in list(by_model):
        es = by_model[key]
        if all(e.get("maas") is False for e in es):
            skip("unrecognised non-Gemini SKU", len(es))
            del by_model[key]

    records: List[Dict[str, Any]] = []
    for key, entries in by_model.items():
        # "Gemini 2.5 Flash GA ..." SKUs replace the preview-era ones.
        if any(e["ga"] for e in entries):
            dropped = [e for e in entries if not e["ga"]]
            if dropped:
                skip("superseded non-GA SKU", len(dropped))
            entries = [e for e in entries if e["ga"]]
        for e in entries:
            if e["tier"] not in ("standard", "batch"):
                skip(f"{e['tier']} tier")

        endpoint = next(
            (ep for ep in sorted(_VERTEX_ENDPOINT_RANK, key=_VERTEX_ENDPOINT_RANK.get)
             if _vertex_pick(entries, "input", "standard", False, ep)
             and _vertex_pick(entries, "output", "standard", False, ep)),
            None,
        )
        if endpoint is None:
            skip("no standard input+output pair")
            continue

        def price(kind: str, tier: str = "standard", long: bool = False,
                  same_endpoint: bool = True) -> Optional[float]:
            e = _vertex_pick(entries, kind, tier, long, endpoint)
            if e is None and not same_endpoint:
                e = _vertex_pick(entries, kind, tier, long)
            return e["price"] if e else None

        inp = price("input")
        out = price("output")
        inp_long = price("input", long=True)
        out_long = price("output", long=True)
        name = _vertex_pick(entries, "input", "standard", False, endpoint)["name"]
        slug = _slugify(name)
        ctx_k, modality = _VERTEX_META_OVERRIDES.get(slug) or _get_model_meta(slug)
        claude_ctx = max((e["contextK"] or 0 for e in entries), default=0)
        if claude_ctx:
            ctx_k = claude_ctx
        elif ctx_k is None and slug.startswith("gemini"):
            ctx_k = 1000
        if slug.startswith(("gemini", "claude")):
            modality = "multimodal"

        rec: Dict[str, Any] = {
            "provider": "gcp",
            "type": "ai-model",
            "instanceType": slug,
            "family": _extract_family(slug),
            "modelName": name,
            "priceUSD_hourly": None,
            "pricePerMInputTokens": inp,
            "pricePerMOutputTokens": out,
            "contextWindowK": ctx_k,
            "modality": modality,
            "regions": ["global"],
            "source": "gcp_billing_catalog_api",
            "lastUpdated": fetched_at,
            "pricingModel": "on-demand",
        }
        extras = {
            "pricePerMCachedInputTokens": price("cached", same_endpoint=False),
            "pricePerMCacheWriteTokens": price("cache_write", same_endpoint=False),
            "pricePerMBatchInputTokens": price("input", "batch", same_endpoint=False),
            "pricePerMBatchOutputTokens": price("output", "batch", same_endpoint=False),
        }
        # Long-context (>200K prompt) prices only when they differ.
        if inp_long is not None and out_long is not None and (inp_long, out_long) != (inp, out):
            extras["pricePerMInputTokensLongContext"] = inp_long
            extras["pricePerMOutputTokensLongContext"] = out_long
        rec.update({k: v for k, v in extras.items() if v is not None})
        rec["_endpoint"] = endpoint
        records.append(rec)

    records.sort(key=lambda r: r["instanceType"])
    # Two catalogue names can slug the same ("Gemini 3.0 Pro" / "Gemini 3 Pro"):
    # keep the first.
    seen: set = set()
    unique = []
    for r in records:
        if r["instanceType"] in seen:
            skip("duplicate model slug")
            continue
        seen.add(r["instanceType"])
        unique.append(r)
    return unique, skipped


def fetch_gcp_vertex() -> List[Dict[str, Any]]:
    api_key = _gcp_load_api_key()
    session = _gcp_make_session(api_key)

    # Resolve Vertex AI service ID from the billing catalog
    logger.info("GCP Vertex AI: resolving service ID from Billing Catalog API...")
    try:
        # ~1,800 services (mostly Marketplace listings): ask for them all in
        # one page, and match the name exactly. A substring match picked up
        # third-party listings like "... and Vertex AI" with no model SKUs.
        params: Dict[str, Any] = {"pageSize": 5000}
        if api_key:
            params["key"] = api_key
        services_data = get_json(session, f"{GCP_BILLING_BASE}/services", params=params)
    except Exception as exc:
        print(
            f"WARNING: GCP Billing API unreachable (auth or network): {redact(exc)}",
            file=sys.stderr,
        )
        logger.warning("GCP services fetch failed: %s", redact(exc))
        return []

    vertex_service_id: Optional[str] = next(
        (svc["name"].split("/")[-1] for svc in services_data.get("services", [])
         if svc.get("displayName", "").strip() == VERTEX_AI_SERVICE_NAME),
        None,
    )
    if vertex_service_id is None:
        logger.warning("Vertex AI not found by name; using its known service ID %s", VERTEX_AI_SERVICE_ID)
        vertex_service_id = VERTEX_AI_SERVICE_ID
    logger.info("Found Vertex AI service (%s)", vertex_service_id)

    logger.info("GCP Vertex AI: fetching SKUs...")
    try:
        all_skus = list(_gcp_paginate_skus(session, vertex_service_id, api_key))
    except Exception as exc:
        print(f"WARNING: GCP Vertex AI SKU fetch failed: {redact(exc)}", file=sys.stderr)
        logger.warning("GCP SKU fetch failed: %s", redact(exc))
        return []

    logger.info("GCP Vertex AI: fetched %d SKUs", len(all_skus))

    records, skipped = _vertex_build_records(all_skus)
    for reason, n in sorted(skipped.items(), key=lambda kv: -kv[1]):
        logger.info("GCP Vertex AI: skipped %d SKU entries (%s)", n, reason)
    for rec in records:
        endpoint = rec.pop("_endpoint", None)
        if endpoint != "global":
            logger.info("GCP Vertex AI: %s priced from the %s endpoint", rec["modelName"], endpoint)

    logger.info("GCP Vertex AI: built %d model records", len(records))
    return records


# ===========================================================================
# Azure AI — Azure Retail Prices API ("Foundry Models" service)
#
# Azure renamed "Azure OpenAI" to the "Foundry Models" service in 2025.
# The meterName format is: "{model} {Inp|Outp} {region} [unit] Tokens"
# unitOfMeasure is "1K" or "1M" (tokens), which drives price conversion.
# ===========================================================================

AZURE_FOUNDRY_SERVICE = "Foundry Models"

# Products that are NOT LLM inference (image gen, embeddings, tools)
_AZURE_SKIP_PRODUCTS = frozenset([
    "Azure OpenAI Embedding",
    "Azure OpenAI Media",       # DALL-E / image generation
    "Azure BFL Flux Models",    # Flux image generation
    "Azure OpenAI PP GPT4s",    # provisioned GPT-4s
    "Azure Fireworks Models",   # fine-tuning tools
    "Foundry Tools",
])

# Meter-name word tokens (after split on whitespace+hyphens) that flag non-standard items.
# Also checked as substrings of the full lowercase meter name for compound words like "fine-tuned".
_AZURE_SKIP_WORDS = frozenset([
    "batch", "ft", "training", "trng", "cached", "grader",
    "provisioned", "hosting", "hstng", "deploy", "embed",
    "session", "code-interpreter", "tuned",
])

_AZURE_REGION_TAGS = frozenset([
    "glbl", "gl", "regnl", "dzone", "dz", "global", "regional", "local",
])
_AZURE_REGION_2WORD = frozenset(["data zone"])
_AZURE_UNIT_TAGS = frozenset(["1m", "1k"])
_AZURE_INPUT_TAGS = frozenset(["inp", "input", "prompt"])
_AZURE_OUTPUT_TAGS = frozenset(["outp", "output", "opt", "out"])


def _azure_should_skip(item: Dict) -> bool:
    if item.get("productName", "") in _AZURE_SKIP_PRODUCTS:
        return True
    meter = item.get("meterName", "").lower()
    if not meter.endswith("tokens"):
        return True
    meter_words = set(re.split(r"[\s\-]+", meter))
    return bool(meter_words & _AZURE_SKIP_WORDS)


def _azure_parse_meter(meter_name: str) -> Optional[Tuple[str, str]]:
    """
    Extract (raw_model_name, token_type) from a Foundry Models meterName.
    Handles:
      - Space-separated:  "Llama 3.3 70B Inp glbl Tokens"
      - With 2-word region: "gpt 4.1 Inp Data Zone Tokens"
      - With unit tag: "5.4 opt Dz 1M Tokens"
      - Hyphen-separated: "gpt-4o-0806-Inp-glbl Tokens"
    """
    if not meter_name.lower().endswith(" tokens"):
        return None

    name = meter_name[:-7].strip()  # strip " Tokens"
    parts = name.split()

    # Strip trailing 2-word region tag ("Data Zone")
    if len(parts) >= 2 and " ".join(parts[-2:]).lower() in _AZURE_REGION_2WORD:
        parts = parts[:-2]

    # Strip trailing unit tag ("1M", "1K") and 1-word region tag
    for _ in range(2):
        if parts and parts[-1].lower() in _AZURE_UNIT_TAGS:
            parts.pop()
        if parts and parts[-1].lower() in _AZURE_REGION_TAGS:
            parts.pop()

    if not parts:
        return None

    # Token type from last space-separated word
    if parts[-1].lower() in _AZURE_INPUT_TAGS:
        raw = " ".join(parts[:-1]).strip()
        return (raw, "input") if raw else None
    if parts[-1].lower() in _AZURE_OUTPUT_TAGS:
        raw = " ".join(parts[:-1]).strip()
        return (raw, "output") if raw else None

    # Fallback: hyphen-separated (e.g. "gpt-4o-0806-Inp-glbl Tokens" → name="gpt-4o-0806-Inp-glbl")
    hyph = name.split("-")
    if len(hyph) >= 3:
        if hyph[-1].lower() in _AZURE_REGION_TAGS:
            hyph.pop()
        if hyph and hyph[-1].lower() in _AZURE_INPUT_TAGS:
            raw = "-".join(hyph[:-1]).strip()
            return (raw, "input") if raw else None
        if hyph and hyph[-1].lower() in _AZURE_OUTPUT_TAGS:
            raw = "-".join(hyph[:-1]).strip()
            return (raw, "output") if raw else None

    return None


# For model names that are just version numbers (e.g. "5.4" from GPT5 product),
# prepend a provider-specific prefix derived from productName.
_AZURE_PRODUCT_PREFIX: Dict[str, str] = {
    "Azure OpenAI GPT5":       "GPT-5",
    "Azure Mistral Models":    "Mistral",
    "Azure Deepseek Models":   "DeepSeek",
    "Cohere Models":           "Command",
    "Azure Phi Models":        "Phi",
    "Azure Grok Models":       "Grok",
    "Azure Kimi":              "Kimi",
    "MAI Models":              "MAI",
    "Qwen models":             "Qwen",
    "Azure OpenAI OSS Models": "OSS",
}

_AZURE_KNOWN_PREFIXES = (
    "gpt", "o1", "o2", "o3", "o4", "llama", "mistral", "deepseek",
    "command", "phi", "grok", "kimi", "qwen", "codestral", "cohere",
    "azure", "oss", "jamba", "mai", "gemma", "palmyra", "pixtral",
)


def _azure_resolve_model(raw: str, product_name: str) -> str:
    """Prepend product-specific prefix to ambiguous raw model names."""
    raw = raw.strip()
    # Strip "Az " or "Az-" provider prefix that some Azure meter names include
    if re.match(r"^az[\s\-]", raw, re.IGNORECASE):
        raw = raw[3:].strip()
    if any(raw.lower().startswith(p) for p in _AZURE_KNOWN_PREFIXES):
        return raw
    prefix = _AZURE_PRODUCT_PREFIX.get(product_name, "")
    if prefix and not raw.lower().startswith(prefix.lower()):
        return f"{prefix} {raw}"
    return raw


def _azure_price_to_per_m(retail_price: float, unit_of_measure: str) -> float:
    uom = unit_of_measure.strip().upper()
    if uom == "1K":
        return round(retail_price * 1_000.0, 6)
    if uom == "1M":
        return round(retail_price, 6)
    # Heuristic fallback
    if retail_price < 0.05:
        return round(retail_price * 1_000.0, 6)
    return round(retail_price, 6)


def _azure_paginate(session: requests.Session):
    """Yield all Foundry Models Consumption items from the Azure Retail Prices API."""
    url: Optional[str] = AZURE_RETAIL_URL
    params: Optional[Dict] = {
        "api-version": AZURE_API_VERSION,
        "$filter": f"serviceName eq '{AZURE_FOUNDRY_SERVICE}' and priceType eq 'Consumption'",
    }
    while url:
        data = get_json(session, url, params=params)
        params = None   # NextPageLink already embeds all params
        yield from data.get("Items", [])
        url = data.get("NextPageLink")


def fetch_azure_openai() -> List[Dict[str, Any]]:
    session = make_session()
    logger.info("Azure AI (Foundry Models): fetching from Retail Prices API...")

    # (slug, region) -> {model_name, input, output}
    per_region: Dict[Tuple[str, str], Dict[str, Any]] = {}

    try:
        for item in _azure_paginate(session):
            if _azure_should_skip(item):
                continue

            meter_name = item.get("meterName", "")
            product_name = item.get("productName", "")
            region = item.get("armRegionName", "")
            retail_price = float(item.get("retailPrice", 0))
            uom = item.get("unitOfMeasure", "")

            parsed = _azure_parse_meter(meter_name)
            if parsed is None:
                continue
            raw_model, token_type = parsed

            model_name = _azure_resolve_model(raw_model, product_name)
            if not model_name or _is_excluded_model(model_name):
                continue

            slug = _slugify(model_name)
            price_per_m = _azure_price_to_per_m(retail_price, uom)

            key = (slug, region)
            if key not in per_region:
                per_region[key] = {
                    "model_name": model_name,
                    "slug": slug,
                    "region": region,
                }
            entry = per_region[key]
            if token_type == "input":
                if "input" not in entry or price_per_m < entry["input"]:
                    entry["input"] = price_per_m
            else:
                if "output" not in entry or price_per_m < entry["output"]:
                    entry["output"] = price_per_m

    except Exception as exc:
        print(f"WARNING: Azure AI fetch failed: {exc}", file=sys.stderr)
        logger.warning("Azure fetch failed: %s", exc)
        return []

    raw: List[Dict[str, Any]] = []
    for (slug, region), data in per_region.items():
        if "input" not in data:
            continue
        ctx_k, modality = _get_model_meta(slug)
        raw.append({
            "provider": "azure",
            "type": "ai-model",
            "instanceType": slug,
            "family": _extract_family(slug),
            "modelName": data["model_name"],
            "priceUSD_hourly": None,
            "pricePerMInputTokens": data["input"],
            "pricePerMOutputTokens": data.get("output"),
            "contextWindowK": ctx_k,
            "modality": modality,
            "regions": [region] if region else [],
            "source": "azure_retail_prices_api",
            "lastUpdated": NOW,
            "pricingModel": "on-demand",
        })

    records = _dedup_records(raw)
    logger.info("Azure AI: built %d model records (after dedup)", len(records))
    return records


# ===========================================================================
# Output + CLI
# ===========================================================================

def fetch_data(provider: str) -> List[Dict[str, Any]]:
    """Dispatcher called by the extras orchestrator."""
    records = provider_products.fetch(provider, "fetch_ai")
    if records is not None:
        return records
    if provider == "aws":
        return _dedup_records(fetch_aws_bedrock())
    if provider == "gcp":
        return _dedup_records(fetch_gcp_vertex())
    if provider == "azure":
        return fetch_azure_openai()
    raise ValueError(f"Unsupported provider: {provider!r}")


def _write(records: List[Dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(records, f, indent=2)
    print(f"  Wrote {len(records)} records -> {path}", flush=True)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch AI/LLM token pricing for AWS Bedrock, GCP Vertex AI, Azure OpenAI"
    )
    parser.add_argument(
        "--provider",
        choices=["aws", "gcp", "azure", "all"],
        default="all",
        help="Provider to fetch (default: all)",
    )
    parser.add_argument(
        "--output-dir",
        default=str(OUTPUT_DIR),
        help=f"Output directory (default: {OUTPUT_DIR})",
    )
    args = parser.parse_args(argv)

    out_dir = Path(args.output_dir)
    providers = ["aws", "gcp", "azure"] if args.provider == "all" else [args.provider]

    for provider in providers:
        print(f"\n=== {provider.upper()} AI model pricing ===", flush=True)
        if provider == "aws":
            records = _dedup_records(fetch_aws_bedrock())
            _write(records, out_dir / "aws.ai.raw.json")
        elif provider == "gcp":
            records = _dedup_records(fetch_gcp_vertex())
            _write(records, out_dir / "gcp.ai.raw.json")
        elif provider == "azure":
            records = fetch_azure_openai()  # already deduped internally
            _write(records, out_dir / "azure.ai.raw.json")

    return 0


if __name__ == "__main__":
    sys.exit(main())

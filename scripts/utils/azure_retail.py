"""Shared client for the Azure Retail Prices API (public, no key).

The API rate-limits per client with a 60 s window and answers HTTP 429 once
the allowance is used. The extras orchestrator runs several Azure fetchers at
once, so:

- requests from all threads go through one lock, instead of competing for the
  same allowance;
- each page is retried for ~155 s in total, longer than the window;
- a page that still fails raises. A partial result must never be returned: it
  looks like a successful fetch and gets published with prices missing. When
  a fetcher raises, the previously published data is kept instead.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List, Optional

import requests

from scripts.utils.http_client import get_json, make_session

logger = logging.getLogger(__name__)

RETAIL_PRICES_URL = "https://prices.azure.com/api/retail/prices"
API_VERSION = "2023-01-01-preview"
MAX_RETRIES = 6  # waits 5 + 10 + 20 + 40 + 80 s
_MAX_PAGES = 1000

_request_lock = threading.Lock()


def fetch_all(filter_str: str, session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """Every item matching an OData $filter, across all pages. Raises if any page fails."""
    session = session or make_session()
    url: str = RETAIL_PRICES_URL
    params: Optional[Dict[str, str]] = {"api-version": API_VERSION, "$filter": filter_str}
    items: List[Dict[str, Any]] = []
    for _ in range(_MAX_PAGES):
        with _request_lock:
            body = get_json(session, url, params=params, max_retries=MAX_RETRIES)
        items.extend(body.get("Items") or [])
        next_link = body.get("NextPageLink")
        if not next_link:
            logger.info("Azure retail prices: %d items for %s", len(items), filter_str)
            return items
        url, params = next_link, None  # NextPageLink already carries every parameter
    raise RuntimeError(f"Azure retail prices: more than {_MAX_PAGES} pages for {filter_str}")

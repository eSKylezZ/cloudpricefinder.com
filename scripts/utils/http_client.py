"""Shared HTTP utilities for CloudPriceFinder fetch scripts."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import requests

HOURS_PER_MONTH = 730.44  # 365.25 * 24 / 12

USER_AGENT = "CloudPriceFinder/3.0 (cloudpricefinder.com)"


_SECRET_PARAM_RE = re.compile(r"(?i)([?&](?:key|api_key|apikey|access_token|token|signature|sig)=)[^&\s'\"]+")


def redact(text: object) -> str:
    """Mask credential query parameters (e.g. ?key=...) in URLs and error text.

    requests' exception messages include the fully prepared URL, query string
    and all, so anything logged from a failed keyed request must pass through
    here first. CI logs for this public repo are public.
    """
    return _SECRET_PARAM_RE.sub(r"\1REDACTED", str(text))


def make_session(user_agent: str = USER_AGENT) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": user_agent, "Accept": "application/json"})
    return s


def get_json(
    session: requests.Session,
    url: str,
    params: dict | None = None,
    max_retries: int = 3,
    backoff: float = 5.0,
    timeout: int = 60,
) -> Any:
    for attempt in range(1, max_retries + 1):
        try:
            r = session.get(url, params=params, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except requests.RequestException as exc:
            if attempt == max_retries:
                raise
            wait = backoff * (2 ** (attempt - 1))
            # Error type + HTTP status only: exception text can embed the full
            # request URL, and URLs never reach the logs unredacted.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            logging.getLogger(__name__).warning(
                "Attempt %d/%d failed for %s: %s%s. Retrying in %.1fs...",
                attempt, max_retries, redact(url).split("?", 1)[0], type(exc).__name__,
                f" (HTTP {status})" if status else "", wait,
            )
            time.sleep(wait)
    raise RuntimeError(f"Failed to fetch {url} after {max_retries} attempts")

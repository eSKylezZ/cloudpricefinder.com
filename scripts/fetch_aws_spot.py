#!/usr/bin/env python3
"""
AWS EC2 Spot price fetcher for CloudPriceFinder.

Reads the public, keyless feed behind the AWS "Amazon EC2 Spot Instances
Pricing" page:
    https://website.spot.ec2.aws.a2z.com/spot.js

It is JSONP (``callback({...});``, ~7.6 MB) with the *current* Spot price per
region x instance type for Linux and Windows. Spot prices move with supply and
demand, so this is a snapshot; the site labels it "as of <fetchedAt>".

Output (data/providers/aws.spot.raw.json, gitignored):
    {
      "source": "<feed url>",
      "fetchedAt": "<ISO timestamp>",
      "regions": {"us-east-1": {"m5.large|Linux": 0.0434, "m5.large|Windows": 0.1311}, ...}
    }

aggregate.py merges it into AWS records (spotPriceUSD_hourly + per-region spot
files). The orchestrator runs it whenever AWS is fetched; a failure is
non-fatal (aggregate.py then keeps the previously published spot prices).

Usage:
    python scripts/fetch_aws_spot.py [--output PATH]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.http_client import make_session, redact  # noqa: E402

logger = logging.getLogger("fetch_aws_spot")

SPOT_FEED_URL = "https://website.spot.ec2.aws.a2z.com/spot.js"
DEFAULT_OUTPUT = _REPO_ROOT / "data" / "providers" / "aws.spot.raw.json"

# Feed column -> operatingSystem used by the AWS on-demand records.
OS_COLUMNS = {"linux": "Linux", "mswin": "Windows"}

# The feed uses region codes today; older versions used these names.
LEGACY_REGION_NAMES = {
    "us-east": "us-east-1",
    "us-west": "us-west-1",
    "eu-ireland": "eu-west-1",
    "apac-sin": "ap-southeast-1",
    "apac-syd": "ap-southeast-2",
    "apac-tokyo": "ap-northeast-1",
}

# Sanity floors: ~36 regions and ~20k prices at the time of writing.
MIN_REGIONS = 15
MIN_PRICES = 5000


def parse_jsonp(text: str) -> Dict[str, Any]:
    """Strip the ``callback(...)`` wrapper and parse the JSON body."""
    start, end = text.find("("), text.rfind(")")
    if start < 0 or end <= start:
        raise ValueError("Spot feed is not JSONP (no callback wrapper)")
    return json.loads(text[start + 1:end])


def normalize_region(name: str) -> str:
    return LEGACY_REGION_NAMES.get(name, name)


def parse_spot_feed(data: Dict[str, Any]) -> Dict[str, Dict[str, float]]:
    """{region: {"<instanceType>|<OS>": hourly USD}} from the parsed feed."""
    regions = (data.get("config") or {}).get("regions")
    if not isinstance(regions, list):
        raise ValueError("Spot feed has no config.regions list")
    out: Dict[str, Dict[str, float]] = {}
    for reg in regions:
        code = normalize_region(str(reg.get("region") or ""))
        if not code:
            continue
        prices = out.setdefault(code, {})
        for group in reg.get("instanceTypes") or []:
            for size in group.get("sizes") or []:
                itype = size.get("size")
                if not itype:
                    continue
                for col in size.get("valueColumns") or []:
                    os_name = OS_COLUMNS.get(col.get("name"))
                    raw = (col.get("prices") or {}).get("USD")
                    if not os_name or raw is None:
                        continue
                    try:
                        price = float(raw)  # "N/A*" = not offered
                    except (TypeError, ValueError):
                        continue
                    if price > 0:
                        prices[f"{itype}|{os_name}"] = round(price, 6)
        if not prices:
            del out[code]
    return out


def validate(regions: Dict[str, Dict[str, float]]) -> None:
    total = sum(len(v) for v in regions.values())
    if len(regions) < MIN_REGIONS or total < MIN_PRICES:
        raise RuntimeError(
            f"Spot feed looks incomplete: {len(regions)} regions, {total} prices "
            f"(expected >= {MIN_REGIONS} regions, >= {MIN_PRICES} prices)"
        )
    if "us-east-1" not in regions:
        raise RuntimeError("Spot feed has no us-east-1 prices")


def fetch_aws_spot(output_path: Optional[Path] = None, timeout: int = 120) -> Dict[str, Any]:
    """Download, parse, validate and write the spot snapshot. Raises on failure
    (the caller decides whether that is fatal); never writes a bad file."""
    session = make_session()
    session.headers["Accept"] = "*/*"
    try:
        resp = session.get(SPOT_FEED_URL, timeout=timeout)
        resp.raise_for_status()
    except Exception as exc:  # requests errors carry the URL; nothing secret here
        raise RuntimeError(f"Spot feed download failed: {redact(exc)}") from exc
    regions = parse_spot_feed(parse_jsonp(resp.text))
    validate(regions)
    payload = {
        "source": SPOT_FEED_URL,
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "regions": {r: dict(sorted(p.items())) for r, p in sorted(regions.items())},
    }
    out = Path(output_path) if output_path else DEFAULT_OUTPUT
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    tmp.replace(out)
    total = sum(len(v) for v in regions.values())
    logger.info(f"AWS spot: {total} prices across {len(regions)} regions -> {out}")
    return payload


def main(argv: Optional[list] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="AWS EC2 Spot price fetcher")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    args = parser.parse_args(argv)
    try:
        fetch_aws_spot(Path(args.output))
    except Exception as exc:
        logger.error(str(exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

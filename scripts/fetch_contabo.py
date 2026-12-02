#!/usr/bin/env python3
"""
Contabo VPS / VDS / Dedicated Server Fetcher for CloudPriceFinder v3.

Contabo has no public price API; prices are published only on its website.
The pricing overview (https://contabo.com/en/pricing/) server-renders one
table per product line (Core VPS, Performance VPS, Max Performance VPS (VDS),
Storage VPS, Dedicated Servers). Each table row carries:

  * the plan name and spec cells (CPU, RAM, Storage, ...), and
  * ``data-sort-prices`` - embedded JSON with the plan's list price in
    EUR, USD and GBP (in millionths), e.g. {"EUR":5500000,"USD":6600000,...};
  * the rendered price, which the page footnotes as "the effective monthly
    rate for a 24-month term" (currently 15-20% below list).

Records use Contabo's own USD list price (no FX conversion needed), and the
24-month rate as a 2yr commitment (rendered/list ratio applied to the USD list
price). The page is rendered for a neutral, VAT-free locale, so prices are net.

Caveats, also stated in each record's description: the list price is what
Contabo shows struck-through next to the 24-month rate; monthly contracts for
the smallest plans (Cloud VPS 4, Storage VPS 10) carry a one-time setup fee,
and some locations carry a monthly surcharge. Neither is shown on this page.

One GET per run. robots.txt allows /en/pricing/ (it disallows server-outlet,
limited sales, ds-* detail pages and a few path patterns). Contabo's terms and
conditions contain no clause against automated access.

Usage:
    python scripts/fetch_contabo.py [--output PATH]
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
from typing import Any, Dict, List, Optional

import requests
from bs4 import BeautifulSoup, Tag

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.http_client import HOURS_PER_MONTH, USER_AGENT, make_session, redact

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fetch_contabo")

PRICING_URL = "https://contabo.com/en/pricing/"
REQUEST_TIMEOUT = 60
MAX_RETRIES = 3
RETRY_BACKOFF = 5

# Section heading -> (record type, family)
SECTIONS: Dict[str, tuple] = {
    "core vps": ("cloud-server", "cloud-vps"),
    "performance vps": ("cloud-server", "cloud-vps-plus"),
    "max performance vps": ("cloud-server", "cloud-vds"),
    "storage vps": ("cloud-server", "storage-vps"),
    "dedicated servers": ("dedicated-server", "dedicated"),
}
DEFAULT_REGIONS = ["EU"]  # Contabo's default location; the pricing page lists no per-plan regions.

# Sanity bounds. The current page has 26 plans in 5 sections.
MIN_RECORDS = 15
MIN_SECTIONS = 3
MAX_MONTHLY_USD = 10000.0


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
# Parsing helpers
# ---------------------------------------------------------------------------

def _cell_text(td: Tag) -> str:
    return re.sub(r"\s+", " ", td.get_text(" ", strip=True))


def _primary_text(td: Tag) -> str:
    """Main value of a spec cell (the first <span>), without 'More storage available' etc."""
    span = td.find("span")
    return re.sub(r"\s+", " ", (span or td).get_text(" ", strip=True))


def _plan_name(td: Tag) -> str:
    title = td.select_one(".table-title-spec") or td
    for s in title.find_all(string=True, recursive=False):
        if s.strip():
            return re.sub(r"\s+", " ", s.strip())
    raise RuntimeError("Contabo: plan name cell is empty")


def _parse_cpu(text: str) -> int:
    m = re.search(r"(\d+)\s*(?:x\b|vCPU|Virtual Cores?|Cores?)", text, re.I)
    if not m:
        raise RuntimeError(f"Contabo: cannot parse CPU cell {text!r}")
    return int(m.group(1))


def _parse_ram(text: str) -> float:
    m = re.search(r"([\d.]+)\s*GB", text, re.I)
    if not m:
        raise RuntimeError(f"Contabo: cannot parse RAM cell {text!r}")
    return float(m.group(1))


def _parse_storage(text: str) -> tuple:
    m = re.search(r"(?:(\d+)\s*x\s*)?([\d.]+)\s*(GB|TB)\s*(SSD|NVMe|HDD)?", text, re.I)
    if not m:
        raise RuntimeError(f"Contabo: cannot parse storage cell {text!r}")
    count = int(m.group(1) or 1)
    size = float(m.group(2)) * (1000 if m.group(3).upper() == "TB" else 1)
    return int(round(count * size)), (m.group(4) or "").upper().replace("NVME", "NVMe")


def _rendered_price(td: Tag) -> Optional[tuple]:
    wrap = td.select_one(".price-wrapper")
    if wrap is None:
        return None
    whole = wrap.select_one(".pre-decimal-col")
    dec = wrap.select_one(".decimal")
    sym = wrap.select_one(".currency-symbol")
    if whole is None:
        return None
    try:
        value = float(f"{whole.get_text(strip=True)}.{dec.get_text(strip=True) if dec else '0'}")
    except ValueError:
        return None
    return value, (sym.get_text(strip=True) if sym else "")


# ---------------------------------------------------------------------------
# Main parser
# ---------------------------------------------------------------------------

def parse_contabo(html: str, fetched_at: str) -> List[Dict[str, Any]]:
    """Parse the pricing page into records. Raises RuntimeError on bad input."""
    soup = BeautifulSoup(html, "html.parser")
    records: List[Dict[str, Any]] = []
    sections_found = 0

    for panel in soup.select("div.tab-panel"):
        heading = panel.find(["h2", "h3"])
        table = panel.select_one("table.table-body.desktop")
        if heading is None or table is None:
            continue
        section = heading.get_text(" ", strip=True)
        type_family = SECTIONS.get(section.lower())
        if type_family is None:
            logger.warning(f"Contabo: skipping unknown section {section!r}")
            continue
        rec_type, family = type_family

        headers = [_cell_text(th).lower() for th in table.select("thead th")]
        col = {}
        for name in ("model", "cpu", "ram", "storage", "price"):
            idx = next((i for i, h in enumerate(headers) if h.startswith(name)), None)
            if idx is None:
                raise RuntimeError(f"Contabo {section}: table column {name!r} missing (headers {headers})")
            col[name] = idx

        rows = table.select("tr.desktop-data-row")
        if not rows:
            raise RuntimeError(f"Contabo {section}: no plan rows")
        sections_found += 1

        for tr in rows:
            tds = tr.find_all("td", recursive=False)
            if len(tds) <= max(col.values()):
                raise RuntimeError(f"Contabo {section}: row has {len(tds)} cells")
            name = _plan_name(tds[col["model"]])
            try:
                list_prices = {k: v / 1_000_000 for k, v in json.loads(tr["data-sort-prices"]).items()}
                list_usd = float(list_prices["USD"])
            except (KeyError, ValueError, TypeError):
                raise RuntimeError(f"Contabo {section}/{name}: data-sort-prices missing or invalid")

            cpu_text = _cell_text(tds[col["cpu"]])
            vcpu = _parse_cpu(cpu_text)
            ram = _parse_ram(_primary_text(tds[col["ram"]]))
            disk_gb, disk_type = _parse_storage(_primary_text(tds[col["storage"]]))
            if not (0 < list_usd < MAX_MONTHLY_USD) or vcpu <= 0 or ram <= 0 or disk_gb <= 0:
                raise RuntimeError(f"Contabo {section}/{name}: implausible price/specs "
                                   f"(USD {list_usd}, {vcpu} vCPU, {ram} GB, {disk_gb} GB)")

            # 24-month rate: rendered price relative to the list price in the same currency.
            commitments = []
            term_ratio = None
            rendered = _rendered_price(tds[col["price"]])
            if rendered:
                value, sym = rendered
                cur = {"€": "EUR", "$": "USD", "£": "GBP"}.get(sym)
                if cur and list_prices.get(cur):
                    ratio = value / list_prices[cur]
                    if 0.4 < ratio < 0.999:  # a >= list or absurd ratio means VAT/promo semantics changed
                        term_ratio = ratio
            if term_ratio is not None:
                c_hourly = round(list_usd * term_ratio / HOURS_PER_MONTH, 6)
                commitments.append({
                    "term": "2yr",
                    "payment": "no-upfront",   # billed monthly over a 24-month term
                    "product": "reserved",
                    "priceUSD_hourly": c_hourly,
                    "effectiveHourlyUSD": c_hourly,
                    "savingsVsOnDemandPct": round((1 - term_ratio) * 100, 2),
                })

            cpu_model = None
            span = tds[col["cpu"]].find_all("span")
            if len(span) > 1:
                cpu_model = re.sub(r"\s+", " ", span[-1].get_text(" ", strip=True)) or None
            if cpu_model is None:
                extra = cpu_text.replace(_primary_text(tds[col["cpu"]]), "").strip(" |")
                cpu_model = extra or None
            sold_out = tr.has_attr("data-sold-out")

            desc = (f"Contabo {name} — {cpu_text}, {ram:g} GB RAM, {disk_gb} GB {disk_type}".rstrip()
                    + ". List price, excl. VAT (Contabo USD pricing)")
            if term_ratio is not None:
                desc += f"; {round((1 - term_ratio) * 100):g}% lower on a 24-month term"
            desc += "; setup fees on monthly terms and location surcharges may apply"
            if sold_out:
                desc += "; currently out of stock"

            records.append({
                "provider": "contabo",
                "type": rec_type,
                "instanceType": name.lower().replace(" ", "-"),
                "family": family,
                "architecture": "x86_64",
                "vCPU": vcpu,
                "memoryGiB": ram,
                "diskSizeGB": disk_gb,
                # Contabo publishes monthly prices only; hourly = monthly / hours per month.
                "priceUSD_hourly": round(list_usd / HOURS_PER_MONTH, 6),
                "priceUSD_monthly": round(list_usd, 2),
                "regions": list(DEFAULT_REGIONS),
                "commitments": commitments,
                "source": PRICING_URL,
                "description": desc,
                "lastUpdated": fetched_at,
                "operatingSystem": "Linux",
                "tenancy": "shared",
                "raw": {
                    "section": section,
                    "listPrices": list_prices,
                    "renderedPrice24m": rendered[0] if rendered else None,
                    "renderedCurrency": rendered[1] if rendered else None,
                    "cpu": cpu_text,
                    "cpuModel": cpu_model,
                    "soldOut": sold_out,
                },
            })

    if sections_found < MIN_SECTIONS:
        raise RuntimeError(f"Contabo: only {sections_found} pricing tables found (floor {MIN_SECTIONS})")
    if len(records) < MIN_RECORDS:
        raise RuntimeError(f"Contabo: parsed only {len(records)} plans (floor {MIN_RECORDS})")
    names = [r["instanceType"] for r in records]
    if len(set(names)) != len(names):
        raise RuntimeError("Contabo: duplicate plan names")
    return records


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def fetch_contabo_data() -> List[Dict[str, Any]]:
    """Entry point for the orchestrator. Raises on any fetch/parse failure."""
    session = make_session(USER_AGENT)
    html = _get_html(session, PRICING_URL)
    fetched_at = datetime.now(timezone.utc).isoformat()
    records = parse_contabo(html, fetched_at)
    logger.info(f"Built {len(records)} Contabo plans")
    return records


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Contabo pricing-page fetcher (CloudPriceFinder v3)")
    parser.add_argument("--output", default="data/providers/contabo.raw.json",
                        help="Output JSON file path (default: data/providers/contabo.raw.json)")
    args = parser.parse_args(argv)

    try:
        records = fetch_contabo_data()
    except Exception as exc:
        logger.error(f"Contabo fetch failed: {redact(exc)}")
        return 1

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(records, f, indent=2, ensure_ascii=False)
    logger.info(f"Wrote {len(records)} instances to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

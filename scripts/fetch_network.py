#!/usr/bin/env python3
"""
Network & platform add-on prices for CloudPriceFinder -> data/network.json.

Collects, per provider and for one primary region, the prices that a VM price
list leaves out: internet egress, the managed-Kubernetes control-plane fee, the
cheapest public load balancer and a public IPv4 address. It feeds the egress
cost calculator and the "real cost of a small Kubernetes cluster" page.

Sources (all keyless, except the optional Google Cloud part):
    aws       AWS Price List offer files, us-east-1 slices
              (AWSDataTransfer, AmazonEKS, AWSELB, AmazonVPC)
    azure     Azure Retail Prices API (Bandwidth, Azure Kubernetes Service,
              Load Balancer, Virtual Network IP addresses), eastus
    gcp       Cloud Billing Catalog API (Compute Engine, Networking, Kubernetes
              Engine SKUs). Needs GCP_API_KEY; when it is not set (nightly CI)
              the previously published gcp entry is carried over unchanged.
    oci       Oracle cetools price list (B88327 egress, B96545 OKE Enhanced,
              B93030/B93031 flexible load balancer)
    linode    Linode API v4 /network-transfer/prices, /lke/types,
              /nodebalancers/types, /linode/types (per-plan transfer)
    ovh       OVHcloud public order catalog (IE subsidiary, EUR)
    scaleway  Scaleway public product catalog (EUR)
    hetzner   Hetzner Price API (LB11, Primary IPv4) + the Cloud plan page
              (included traffic and the per-TB overage price)
    vultr     Vultr /v2/plans (included bandwidth per plan) + the public pricing
              page (overage, load balancer, VKE). The pricing page sits behind a
              bot challenge; when it cannot be read, the STATIC_FACTS copies
              (verified on the date they carry) are used and marked as such.

Kamatera, Contabo, Cherry Servers and IBM are omitted: none publishes these
network prices in a form we could verify quickly.

Every number comes from a fetched source except the few entries in
STATIC_FACTS: facts documented on an official page that has no
machine-readable form. Each carries its source URL and verification date and
is echoed into the provider's ``staticFacts`` list in the output.

Output shape (all prices USD; EUR providers keep the original under
``original``; monthly = hourly x 730.44 unless the provider publishes a
monthly price/cap, which is then used):

{
  "schemaVersion": 1,
  "generatedAt": "2026-12-02T20:00:00+00:00",
  "currency": "USD",
  "hoursPerMonth": 730.44,
  "providers": {
    "<id>": {
      "lastUpdated": ISO-8601,          # when this entry was last fetched
      "stale": false,                   # true: this run failed, entry is the previous one
      "staleReason": str,               # only when stale
      "carriedOver": false,             # true: skipped by design (gcp without key)
      "region": "us-east-1", "regionLabel": "US East (N. Virginia)",
      "originalCurrency": "USD"|"EUR", "eurUsdRate": float|absent,
      "egress": {
        "tiers": [{"fromGB": 0, "toGB": 100|null, "pricePerGB": 0.0}, ...],
            # monthly internet egress of the account in this region; any
            # account-level free allowance is folded in as a $0 first tier, so a
            # calculator applies the tiers to the total monthly GB directly
        "freeGBPerMonth": 100,          # that account-level allowance (0 if none)
        "perServer": null | {           # allowance that comes with each server
          "includedTB": 20 | null,      # fixed per server (Hetzner)
          "minTB": .., "maxTB": ..,     # range when it depends on the plan
          "byPlan": bool, "pooled": bool|null
        },                              # per-server traffic is used before the tiers
        "unmetered": bool,              # true: no egress charge at all
        "notes": [str]
      },
      "kubernetesControlPlane": null | {
        "pricePerHour", "priceMonthly",  # cheapest tier (often 0)
        "freeTier": str|null,
        "tiers": [{"name", "pricePerHour", "priceMonthly", "note"?}],
        "notes": [str]
      },
      "kubernetesControlPlaneNote": str, # why it is null
      "loadBalancer": {"name", "pricePerHour", "priceMonthly",
                       "dataProcessing": null | {"price", "unit", "note"},
                       "notes": [str]},
      "ipv4": {"pricePerHour", "priceMonthly", "includedWithServer": bool,
               "additional": null | {"name", "pricePerHour", "priceMonthly"},
               "notes": [str]},
      "staticFacts": [{"key", "value", "source", "verified", "note"}],
      "sources": [url, ...]
    }
  }
}

Behaviour: ``python scripts/fetch_network.py [--output PATH]``. A provider
that fails keeps its previous entry (``stale: true``); the script exits non-zero
only when every attempted provider failed. Pure ``parse_*`` functions take the
raw payloads and are unit-tested in scripts/tests/test_fetch_network.py.
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.utils.currency_converter import convert_currency  # noqa: E402
from scripts.utils.http_client import HOURS_PER_MONTH, get_json, make_session, redact  # noqa: E402

logger = logging.getLogger("fetch_network")

SCHEMA_VERSION = 1
DEFAULT_OUTPUT = _REPO_ROOT / "data" / "network.json"
PROVIDER_ORDER = ["aws", "azure", "gcp", "oci", "linode", "ovh", "scaleway", "hetzner", "vultr"]

# ---------------------------------------------------------------------------
# Source URLs
# ---------------------------------------------------------------------------

AWS_OFFER = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/{service}/current/us-east-1/index.json"
AZURE_PRICES = "https://prices.azure.com/api/retail/prices"
GCP_BILLING = "https://cloudbilling.googleapis.com/v1"
GCP_SERVICES = {"compute": "6F81-5844-456A", "networking": "E505-1604-58F8", "gke": "CCD8-9BF1-090E"}
OCI_PRICES = "https://apexapps.oracle.com/pls/apex/cetools/api/v1/products/?currencyCode=USD"
LINODE_API = "https://api.linode.com/v4"
OVH_CATALOG = "https://eu.api.ovh.com/v1/order/catalog/public/cloud?ovhSubsidiary=IE"
SCW_CATALOG = "https://api.scaleway.com/product-catalog/v2alpha1/public-catalog/products"
HETZNER_PRICE_API = "https://website-price-api.hetzner.com/api/v1"
HETZNER_CLOUD_PAGE = "https://www.hetzner.com/cloud/regular-performance/"
VULTR_PLANS = "https://api.vultr.com/v2/plans"
VULTR_PRICING_PAGE = "https://www.vultr.com/pricing/"

# ---------------------------------------------------------------------------
# Static facts: official, but published only as prose. Keep this list short.
# ---------------------------------------------------------------------------

STATIC_FACTS: Dict[str, Dict[str, Any]] = {
    "aws.egressFreeGB": {
        "value": 100,
        "source": "https://aws.amazon.com/ec2/pricing/on-demand/",
        "verified": "2026-12-02",
        "note": "100 GB/month of internet egress free, aggregated across all AWS services and "
                "regions (except China and GovCloud).",
    },
    "gcp.gkeFreeTierCreditUSD": {
        "value": 74.40,
        "source": "https://cloud.google.com/kubernetes-engine/pricing",
        "verified": "2026-12-02",
        "note": "GKE free tier: $74.40 monthly credit per billing account, i.e. one Autopilot or "
                "zonal Standard cluster; not usable for regional clusters.",
    },
    "oci.okeBasicClusterFree": {
        "value": 0.0,
        "source": "https://www.oracle.com/cloud/price-list/#container-engine-kubernetes",
        "verified": "2026-12-02",
        "note": "OCI Kubernetes Engine Basic Cluster is listed as 'Free' (no SKU in the price list API).",
    },
    "scaleway.instanceEgressUnmetered": {
        "value": True,
        "source": "https://www.scaleway.com/en/docs/instances/faq/",
        "verified": "2026-12-02",
        "note": "Instance bills are made up of the Instance, storage and flexible IP only; "
                "public traffic is not billed.",
    },
    "linode.ipv4IncludedWithLinode": {
        "value": True,
        "source": "https://techdocs.akamai.com/cloud-computing/docs/managing-ip-addresses-on-a-compute-instance",
        "verified": "2026-12-02",
        "note": "Linodes created without a VPC get one public IPv4 address as part of the plan; "
                "additional IPv4s need technical justification and are priced per region (not published).",
    },
    # Vultr fallbacks: used only when the pricing page cannot be fetched (bot challenge).
    "vultr.bandwidthOveragePerGB": {
        "value": 0.01,
        "source": VULTR_PRICING_PAGE,
        "verified": "2026-12-02",
        "note": "'We charge $0.01 per GB for bandwidth used in excess of your quota.'",
    },
    "vultr.loadBalancer": {
        "value": {"hourly": 0.015, "monthly": 10.0},
        "source": VULTR_PRICING_PAGE,
        "verified": "2026-12-02",
        "note": "Load Balancers $10.00/mo, $0.015/hr.",
    },
    "vultr.vkeControlPlaneFree": {
        "value": 0.0,
        "source": VULTR_PRICING_PAGE,
        "verified": "2026-12-02",
        "note": "'Vultr Kubernetes Engine provides the control plane free of charge.'",
    },
}


def static_fact(key: str) -> Dict[str, Any]:
    fact = STATIC_FACTS[key]
    return {"key": key, **fact}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def r6(x: Optional[float]) -> Optional[float]:
    return None if x is None else round(float(x), 6)


def r2(x: Optional[float]) -> Optional[float]:
    return None if x is None else round(float(x), 2)


def money(hourly: float, monthly: Optional[float] = None) -> Dict[str, Optional[float]]:
    """{'pricePerHour', 'priceMonthly'}; monthly defaults to hourly x HOURS_PER_MONTH."""
    if monthly is None:
        monthly = hourly * HOURS_PER_MONTH
    return {"pricePerHour": r6(hourly), "priceMonthly": r2(monthly)}


class Fx:
    """EUR->USD conversion that records the rate used."""

    def __init__(self, eur_usd: Optional[float] = None) -> None:
        self._rate = eur_usd

    @property
    def rate(self) -> float:
        if self._rate is None:
            self._rate = float(convert_currency(1.0, "EUR", "USD"))
        return self._rate

    def usd(self, eur: Optional[float]) -> Optional[float]:
        return None if eur is None else eur * self.rate


def eur_money(fx: Fx, hourly_eur: float, monthly_eur: Optional[float] = None) -> Dict[str, Any]:
    if monthly_eur is None:
        monthly_eur = hourly_eur * HOURS_PER_MONTH
    out = money(fx.usd(hourly_eur), fx.usd(monthly_eur))
    out["original"] = {"currency": "EUR", "pricePerHour": r6(hourly_eur), "priceMonthly": r2(monthly_eur)}
    return out


def tiers_from_breaks(rows: Iterable[Tuple[float, float]]) -> List[Dict[str, Any]]:
    """[(fromGB, pricePerGB), ...] -> contiguous tiers with toGB = next fromGB."""
    rows = sorted((float(a), float(p)) for a, p in rows)
    tiers = []
    for i, (start, price) in enumerate(rows):
        end = rows[i + 1][0] if i + 1 < len(rows) else None
        tiers.append({"fromGB": _num(start), "toGB": _num(end), "pricePerGB": r6(price)})
    return tiers


def _num(x: Optional[float]) -> Optional[float]:
    if x is None:
        return None
    return int(x) if float(x).is_integer() else round(float(x), 4)


def shift_with_free(tiers: List[Dict[str, Any]], free_gb: float) -> List[Dict[str, Any]]:
    """Prepend a $0 tier of ``free_gb`` and shift the paid tiers (AWS-style free tier
    that is deducted before the paid tiers start counting)."""
    if not free_gb:
        return tiers
    out = [{"fromGB": 0, "toGB": _num(free_gb), "pricePerGB": 0.0}]
    for t in tiers:
        out.append({
            "fromGB": _num(t["fromGB"] + free_gb),
            "toGB": None if t["toGB"] is None else _num(t["toGB"] + free_gb),
            "pricePerGB": t["pricePerGB"],
        })
    return out


def free_gb_of(tiers: List[Dict[str, Any]]) -> float:
    """Size of the leading $0 tier(s)."""
    free = 0
    for t in tiers:
        if t["pricePerGB"] == 0 and t["toGB"] is not None:
            free = t["toGB"]
        else:
            break
    return free


def html_text(page: str) -> str:
    # Closing tags may carry whitespace/attributes ("</script >"), so match up to ">".
    page = re.sub(r"<script\b.*?</script\b[^>]*>", " ", page, flags=re.S | re.I)
    page = re.sub(r"<style\b.*?</style\b[^>]*>", " ", page, flags=re.S | re.I)
    page = re.sub(r"<[^>]+>", " ", page)
    return html_lib.unescape(re.sub(r"\s+", " ", page))


def get_text(session: requests.Session, url: str, max_retries: int = 3, backoff: float = 5.0) -> str:
    for attempt in range(1, max_retries + 1):
        try:
            r = session.get(url, timeout=60, headers={"Accept": "text/html"})
            r.raise_for_status()
            return r.text
        except requests.RequestException as exc:
            if attempt == max_retries:
                raise RuntimeError(f"GET {redact(url)} failed: {redact(exc)}") from None
            time.sleep(backoff * (2 ** (attempt - 1)))
    raise RuntimeError("unreachable")


# ---------------------------------------------------------------------------
# AWS
# ---------------------------------------------------------------------------

def _aws_dims(offer: Dict[str, Any], sku: str) -> List[Dict[str, Any]]:
    out = []
    for term in (offer.get("terms", {}).get("OnDemand", {}).get(sku) or {}).values():
        out.extend(term.get("priceDimensions", {}).values())
    return out


def _aws_find(offer: Dict[str, Any], **attrs: str) -> List[Dict[str, Any]]:
    """Price dimensions of every product whose attributes match ``attrs`` exactly."""
    dims = []
    for sku, prod in offer.get("products", {}).items():
        a = prod.get("attributes", {})
        if all(a.get(k) == v for k, v in attrs.items()):
            dims.extend(_aws_dims(offer, sku))
    return dims


def _aws_one(offer: Dict[str, Any], **attrs: str) -> float:
    dims = _aws_find(offer, **attrs)
    if len(dims) != 1:
        raise ValueError(f"AWS: expected one price for {attrs}, got {len(dims)}")
    return float(dims[0]["pricePerUnit"]["USD"])


def parse_aws(dt: Dict, eks: Dict, elb: Dict, vpc: Dict) -> Dict[str, Any]:
    dims = _aws_find(dt, fromLocation="US East (N. Virginia)", transferType="AWS Outbound",
                     usagetype="DataTransfer-Out-Bytes")
    if not dims:
        raise ValueError("AWS: no US East internet egress price")
    paid = tiers_from_breaks((float(d["beginRange"]), float(d["pricePerUnit"]["USD"])) for d in dims)
    free = static_fact("aws.egressFreeGB")
    tiers = shift_with_free(paid, free["value"])

    eks_std = _aws_one(eks, usagetype="USE1-AmazonEKS-Hours:perCluster", operation="CreateOperation")
    eks_ext = _aws_one(eks, usagetype="USE1-AmazonEKS-Hours:extendedSupport")

    alb = _aws_one(elb, usagetype="LoadBalancerUsage", operation="LoadBalancing:Application")
    alb_lcu = _aws_one(elb, usagetype="LCUUsage", operation="LoadBalancing:Application")
    nlb = _aws_one(elb, usagetype="LoadBalancerUsage", operation="LoadBalancing:Network")
    nlb_lcu = _aws_one(elb, usagetype="LCUUsage", operation="LoadBalancing:Network")

    ip_in_use = _aws_one(vpc, usagetype="USE1-PublicIPv4:InUseAddress")
    ip_idle = _aws_one(vpc, usagetype="USE1-PublicIPv4:IdleAddress")

    return {
        "region": "us-east-1", "regionLabel": "US East (N. Virginia)", "originalCurrency": "USD",
        "egress": {
            "tiers": tiers, "freeGBPerMonth": free["value"], "perServer": None, "unmetered": False,
            "notes": [
                "Tiers are AWS's 'first 10 TB / next 40 TB / next 100 TB / over 150 TB' rates, shifted by the "
                "100 GB account-wide free allowance (applied before the paid tiers).",
                "Above 500 TB/month AWS asks you to contact sales.",
            ],
        },
        "kubernetesControlPlane": {
            **money(eks_std), "freeTier": None,
            "tiers": [
                {"name": "EKS standard support", **money(eks_std)},
                {"name": "EKS extended support", **money(eks_std + eks_ext),
                 "note": f"cluster fee ${eks_std}/h + extended-support fee ${eks_ext}/h"},
            ],
            "notes": ["EKS Auto Mode and Fargate add per-node/per-pod charges on top of the cluster fee."],
        },
        "loadBalancer": {
            "name": "Application Load Balancer", **money(alb),
            "dataProcessing": {"price": r6(alb_lcu), "unit": "LCU-hour",
                               "note": "Plus Load Balancer Capacity Units (an LCU is the highest of new "
                                       "connections, active connections, GB processed (1 GB/h) or rule evaluations)."},
            "alternatives": [{"name": "Network Load Balancer", **money(nlb),
                              "dataProcessing": {"price": r6(nlb_lcu), "unit": "NLCU-hour"}}],
            "notes": [],
        },
        "ipv4": {
            **money(ip_in_use), "includedWithServer": False, "additional": None,
            "notes": [f"AWS charges every public IPv4 address, in use (${ip_in_use}/h) or idle (${ip_idle}/h), "
                      "including EC2 auto-assigned addresses and those on load balancers and NAT gateways."],
        },
        "staticFacts": [free],
        "sources": [AWS_OFFER.format(service=s) for s in ("AWSDataTransfer", "AmazonEKS", "AWSELB", "AmazonVPC")],
    }


def fetch_aws(session: requests.Session) -> Dict[str, Any]:
    offers = {s: get_json(session, AWS_OFFER.format(service=s), timeout=180)
              for s in ("AWSDataTransfer", "AmazonEKS", "AWSELB", "AmazonVPC")}
    return parse_aws(offers["AWSDataTransfer"], offers["AmazonEKS"], offers["AWSELB"], offers["AmazonVPC"])


# ---------------------------------------------------------------------------
# Azure
# ---------------------------------------------------------------------------

AZURE_FILTERS = {
    "bandwidth": "serviceName eq 'Bandwidth' and armRegionName eq 'eastus' and type eq 'Consumption'",
    "aks": "serviceName eq 'Azure Kubernetes Service' and armRegionName eq 'eastus' and type eq 'Consumption'",
    # Standard Load Balancer is priced once, under the pseudo-region 'Global'.
    "lb": "serviceName eq 'Load Balancer' and armRegionName eq 'Global' and type eq 'Consumption'",
    "vnet": "serviceName eq 'Virtual Network' and armRegionName eq 'eastus' and type eq 'Consumption'",
}


def _az_pick(items: List[Dict], **match: str) -> List[Dict]:
    return [i for i in items if all(i.get(k) == v for k, v in match.items())]


def _az_price(items: List[Dict], **match: str) -> float:
    rows = _az_pick(items, **match)
    prices = {float(r["retailPrice"]) for r in rows}
    if len(prices) != 1:
        raise ValueError(f"Azure: expected one price for {match}, got {sorted(prices)}")
    return prices.pop()


def parse_azure(bandwidth: List[Dict], aks: List[Dict], lb: List[Dict], vnet: List[Dict]) -> Dict[str, Any]:
    # Routing preference "Microsoft Global Network" is the default for public IPs.
    eg = _az_pick(bandwidth, productName="Rtn Preference: MGN", meterName="Standard Data Transfer Out")
    if not eg:
        raise ValueError("Azure: no 'Standard Data Transfer Out' rows")
    tiers = tiers_from_breaks((r["tierMinimumUnits"], r["retailPrice"]) for r in eg)
    # Azure lists the last break twice at the same price; merge equal neighbours.
    merged: List[Dict[str, Any]] = []
    for t in tiers:
        if merged and merged[-1]["pricePerGB"] == t["pricePerGB"]:
            merged[-1]["toGB"] = t["toGB"]
        else:
            merged.append(dict(t))
    tiers = merged
    internet = _az_pick(bandwidth, productName="Bandwidth - Routing Preference: Internet",
                        meterName="Standard Data Transfer Out")
    internet_first = sorted((r["tierMinimumUnits"], r["retailPrice"]) for r in internet if r["retailPrice"] > 0)

    std = _az_price(aks, productName="Azure Kubernetes Service", skuName="Standard", meterName="Standard Uptime SLA")
    lts = _az_price(aks, productName="Azure Kubernetes Service", skuName="Standard",
                    meterName="Standard Long Term Support")

    lb_base = _az_price(lb, skuName="Standard", meterName="Standard Included LB Rules and Outbound Rules")
    lb_rule = _az_price(lb, skuName="Standard", meterName="Standard Overage LB Rules and Outbound Rules")
    lb_gb = _az_price(lb, skuName="Standard", meterName="Standard Data Processed")

    ip_static = _az_price(vnet, productName="IP Addresses", meterName="Standard IPv4 Static Public IP")

    notes = ["Microsoft Global Network routing (the default). Tier breaks are Azure's own GB figures."]
    if internet_first:
        notes.append(f"'Routing preference: Internet' egress is cheaper: ${internet_first[0][1]}/GB for the first paid tier.")
    return {
        "region": "eastus", "regionLabel": "East US", "originalCurrency": "USD",
        "egress": {"tiers": tiers, "freeGBPerMonth": _num(free_gb_of(tiers)), "perServer": None,
                   "unmetered": False, "notes": notes},
        "kubernetesControlPlane": {
            **money(0.0), "freeTier": "AKS Free tier: no control-plane fee, no financially backed SLA.",
            "tiers": [
                {"name": "Free", **money(0.0), "note": "no meter; only nodes and other resources are billed"},
                {"name": "Standard", **money(std), "note": "Uptime SLA"},
                {"name": "Premium", **money(lts), "note": "Uptime SLA + Long Term Support "
                                                          "(billed on the 'Standard Long Term Support' meter)"},
            ],
            "notes": ["AKS Automatic clusters are billed differently (hosted control plane + per-vCPU fees)."],
        },
        "loadBalancer": {
            "name": "Standard Load Balancer", **money(lb_base),
            "dataProcessing": {"price": r6(lb_gb), "unit": "GB", "note": "data processed (in + out)"},
            "notes": [f"Base price covers the first 5 load-balancing/outbound rules; ${lb_rule}/h per extra rule. "
                      "Basic Load Balancer was retired in September 2025."],
        },
        "ipv4": {
            **money(ip_static), "includedWithServer": False, "additional": None,
            "notes": ["Standard SKU static public IPv4 (Basic SKU public IPs were retired in September 2025)."],
        },
        "staticFacts": [],
        "sources": [AZURE_PRICES + "?$filter=" + f for f in AZURE_FILTERS.values()],
    }


def _azure_query(session: requests.Session, flt: str) -> List[Dict]:
    items: List[Dict] = []
    url: Optional[str] = AZURE_PRICES
    params: Optional[Dict] = {"$filter": flt}
    for _ in range(50):
        data = get_json(session, url, params=params)
        items.extend(data.get("Items") or [])
        url, params = data.get("NextPageLink"), None
        if not url:
            break
    if not items:
        raise ValueError(f"Azure: no rows for {flt}")
    return items


def fetch_azure(session: requests.Session) -> Dict[str, Any]:
    return parse_azure(*(_azure_query(session, AZURE_FILTERS[k]) for k in ("bandwidth", "aks", "lb", "vnet")))


# ---------------------------------------------------------------------------
# Google Cloud (optional, needs GCP_API_KEY)
# ---------------------------------------------------------------------------

def _gcp_rates(sku: Dict) -> Tuple[str, List[Tuple[float, float]]]:
    pe = sku["pricingInfo"][0]["pricingExpression"]
    rates = []
    for t in pe.get("tieredRates", []):
        u = t.get("unitPrice", {})
        rates.append((float(t.get("startUsageAmount", 0)), int(u.get("units") or 0) + u.get("nanos", 0) / 1e9))
    return pe.get("usageUnit", ""), rates


def _gcp_sku(skus: List[Dict], description: str, region: Optional[str] = None) -> Dict:
    hits = [s for s in skus if s.get("description") == description
            and (region is None or region in s.get("serviceRegions", []))]
    if len(hits) != 1:
        raise ValueError(f"GCP: expected one SKU {description!r} ({region}), got {len(hits)}")
    return hits[0]


def _gcp_flat(sku: Dict) -> float:
    """Price of the last (paid) tier of a SKU."""
    _, rates = _gcp_rates(sku)
    if not rates:
        raise ValueError(f"GCP: SKU {sku.get('skuId')} has no rates")
    return rates[-1][1]


def parse_gcp(compute: List[Dict], networking: List[Dict], gke: List[Dict], region: str = "us-east1") -> Dict[str, Any]:
    eg_sku = _gcp_sku(compute, "Network Internet Data Transfer Out from Americas to Americas", region)
    unit, rates = _gcp_rates(eg_sku)
    if unit != "GiBy" or not rates:
        raise ValueError(f"GCP: unexpected egress unit {unit!r}")
    tiers = tiers_from_breaks(rates)

    zonal = _gcp_flat(_gcp_sku(gke, "Zonal Kubernetes Clusters"))
    regional = _gcp_flat(_gcp_sku(gke, "Regional Kubernetes Clusters"))
    autopilot = _gcp_flat(_gcp_sku(gke, "Autopilot Kubernetes Clusters"))
    extended = _gcp_flat(_gcp_sku(gke, "Extended Period Kubernetes Clusters"))
    credit = static_fact("gcp.gkeFreeTierCreditUSD")

    fr_desc = "Regional External Application Load Balancer Forwarding Rule Minimum for South Carolina (us-east1)"
    fr = _gcp_flat(_gcp_sku(networking, fr_desc, region))
    fr_extra = _gcp_flat(_gcp_sku(
        networking, "Regional External Application Load Balancer Forwarding Rule Additional for South Carolina (us-east1)",
        region))
    dp_out = _gcp_flat(_gcp_sku(
        networking, "Regional External Application Load Balancer Outbound Data Processing for South Carolina (us-east1)",
        region))
    dp_in = _gcp_flat(_gcp_sku(
        networking, "Regional External Application Load Balancer Inbound Data Processing for South Carolina (us-east1)",
        region))

    ip_sku = _gcp_sku(compute, "External IP Charge on a Standard VM")
    _, ip_rates = _gcp_rates(ip_sku)
    ip = ip_rates[-1][1]
    static_ip = _gcp_flat(_gcp_sku(compute, "Static Ip Charge", region))
    ip_notes = ["In-use external IPv4 on a standard VM."]
    if len(ip_rates) > 1 and ip_rates[0][1] == 0:
        ip_notes.append(f"The SKU's first {_num(ip_rates[1][0])} IP-hours per month are free.")
    ip_notes.append(f"Reserved static IPs that are not in use cost ${static_ip}/h.")

    return {
        "region": region, "regionLabel": "South Carolina (us-east1)", "originalCurrency": "USD",
        "egress": {
            "tiers": tiers, "freeGBPerMonth": _num(free_gb_of(tiers)), "perServer": None, "unmetered": False,
            "notes": ["Premium Tier internet egress from the Americas to destinations in the Americas "
                      "(GiB; other destinations cost more, Standard Tier less)."],
        },
        "kubernetesControlPlane": {
            **money(zonal), "freeTier": credit["note"],
            "tiers": [
                {"name": "Zonal Standard cluster", **money(zonal), "note": "covered by the free-tier credit for one cluster"},
                {"name": "Regional Standard cluster", **money(regional)},
                {"name": "Autopilot cluster", **money(autopilot), "note": "plus per-pod resource charges"},
                {"name": "Extended support period", **money(zonal + extended),
                 "note": f"cluster fee ${zonal}/h + extended-period fee ${extended}/h"},
            ],
            "freeTierCreditMonthly": credit["value"],
            "notes": [],
        },
        "loadBalancer": {
            "name": "Regional external Application Load Balancer", **money(fr),
            "dataProcessing": {"price": r6(dp_out), "unit": "GiB",
                               "note": f"outbound data processed; inbound is also ${dp_in}/GiB"},
            "notes": [f"Base price covers the first 5 forwarding rules; ${fr_extra}/h per extra rule."],
        },
        "ipv4": {**money(ip), "includedWithServer": False, "additional": None, "notes": ip_notes},
        "staticFacts": [credit],
        "sources": [f"{GCP_BILLING}/services/{sid}/skus" for sid in GCP_SERVICES.values()]
                   + ["https://cloud.google.com/kubernetes-engine/pricing"],
    }


def _gcp_paginate(session: requests.Session, service_id: str, api_key: str) -> List[Dict]:
    url = f"{GCP_BILLING}/services/{service_id}/skus"
    skus: List[Dict] = []
    token = None
    session.headers["X-Goog-Api-Key"] = api_key  # header, never in URLs/logs
    for _ in range(100):
        params = {"pageSize": 5000, "currencyCode": "USD"}
        if token:
            params["pageToken"] = token
        try:
            r = session.get(url, params=params, timeout=120)
            r.raise_for_status()
        except requests.RequestException as exc:
            raise RuntimeError(f"GCP billing request failed: {redact(exc)}") from None
        data = r.json()
        skus.extend(data.get("skus") or [])
        token = data.get("nextPageToken")
        if not token:
            break
    if not skus:
        raise RuntimeError(f"GCP: no SKUs for service {service_id}")
    return skus


def fetch_gcp(session: requests.Session, api_key: str) -> Dict[str, Any]:
    return parse_gcp(*(_gcp_paginate(session, GCP_SERVICES[k], api_key) for k in ("compute", "networking", "gke")))


# ---------------------------------------------------------------------------
# OCI
# ---------------------------------------------------------------------------

def _oci_item(items: List[Dict], part: str) -> List[Dict]:
    for it in items:
        if it.get("partNumber") == part:
            for loc in it.get("currencyCodeLocalizations", []):
                if loc.get("currencyCode") == "USD":
                    return [p for p in loc.get("prices", []) if p.get("model") == "PAY_AS_YOU_GO"]
    raise ValueError(f"OCI: part {part} not in price list")


def parse_oci(items: List[Dict]) -> Dict[str, Any]:
    eg = _oci_item(items, "B88327")  # Outbound Data Transfer - North America, Europe, UK
    tiers = tiers_from_breaks((p.get("rangeMin", 0), p["value"]) for p in eg)
    oke = _oci_item(items, "B96545")[-1]["value"]
    lb_base = _oci_item(items, "B93030")
    lb_bw = _oci_item(items, "B93031")
    lb_hour = lb_base[-1]["value"]
    lb_free_hours = lb_base[0].get("rangeMax") if len(lb_base) > 1 and lb_base[0]["value"] == 0 else None
    bw_price = lb_bw[-1]["value"]
    basic = static_fact("oci.okeBasicClusterFree")
    ip_parts = [it for it in items if re.search(r"\bIP(v4)? address|Public IP", it.get("displayName", ""), re.I)]
    if ip_parts:
        raise ValueError("OCI: price list now has a public IP SKU; update parse_oci")
    lb_notes = [f"Flexible LB: base ${lb_hour}/h plus ${bw_price} per Mbps-hour of configured bandwidth "
                "(minimum shape 10 Mbps)."]
    if lb_free_hours:
        lb_notes.append(f"The first {int(lb_free_hours)} LB-hours per month are free (one Always Free load balancer).")
    return {
        "region": "us-ashburn-1", "regionLabel": "US East (Ashburn)", "originalCurrency": "USD",
        "egress": {
            "tiers": tiers, "freeGBPerMonth": _num(free_gb_of(tiers)), "perServer": None, "unmetered": False,
            "notes": ["Rate for traffic originating in North America, Europe and the UK; the first 10 TB per "
                      "month are free."],
        },
        "kubernetesControlPlane": {
            **money(0.0), "freeTier": "Basic clusters have no control-plane fee.",
            "tiers": [
                {"name": "Basic cluster", **money(0.0), "note": basic["note"]},
                {"name": "Enhanced cluster", **money(oke), "note": "SLA-backed, virtual nodes, add-ons"},
            ],
            "notes": [],
        },
        "loadBalancer": {
            "name": "Flexible Load Balancer", **money(lb_hour),
            "dataProcessing": {"price": r6(bw_price), "unit": "Mbps-hour",
                               "note": "configured bandwidth, not data processed"},
            "notes": lb_notes,
        },
        "ipv4": {
            **money(0.0), "includedWithServer": True, "additional": None,
            "notes": ["The OCI price list has no public IP SKU: ephemeral and reserved public IPv4 addresses "
                      "are not charged (up to 50 reserved per region)."],
        },
        "staticFacts": [basic],
        "sources": [OCI_PRICES, "https://www.oracle.com/cloud/price-list/"],
    }


def fetch_oci(session: requests.Session) -> Dict[str, Any]:
    data = get_json(session, OCI_PRICES, timeout=120)
    return parse_oci(data.get("items") or [])


# ---------------------------------------------------------------------------
# Linode (Akamai)
# ---------------------------------------------------------------------------

def _lin(rows: List[Dict], type_id: str) -> Dict:
    for r in rows:
        if r.get("id") == type_id:
            return r
    raise ValueError(f"Linode: type {type_id} not found")


def parse_linode(transfer: List[Dict], lke: List[Dict], nodebalancers: List[Dict], types: List[Dict]) -> Dict[str, Any]:
    nt = _lin(transfer, "network_transfer")["price"]["hourly"]  # $/GB despite the field name
    sa_row, ha_row = _lin(lke, "lke-sa"), _lin(lke, "lke-ha")
    lke_sa, lke_ha = sa_row["price"], ha_row["price"]
    lke_e = next((r for r in lke if r.get("id") == "lke-e"), None)
    nb = _lin(nodebalancers, "nodebalancer")["price"]
    allowances = [t.get("transfer") or 0 for t in types]
    paid = [a for a in allowances if a > 0]
    if not paid:
        raise ValueError("Linode: no plan publishes a transfer allowance")
    no_transfer = sum(1 for a in allowances if not a)
    smallest = min(types, key=lambda t: (t.get("price") or {}).get("monthly") or 1e9)
    tiers = [{"fromGB": 0, "toGB": None, "pricePerGB": r6(nt)}]
    k8s_tiers = [
        {"name": sa_row.get("label") or "LKE Standard Availability", **money(lke_sa["hourly"], lke_sa.get("monthly"))},
        {"name": ha_row.get("label") or "LKE High Availability", **money(lke_ha["hourly"], lke_ha.get("monthly")),
         "note": "HA control plane"},
    ]
    if lke_e:
        k8s_tiers.append({"name": lke_e.get("label") or "LKE Enterprise",
                          **money(lke_e["price"]["hourly"], lke_e["price"].get("monthly"))})
    return {
        "region": "us-east", "regionLabel": "Newark, NJ (default price; Jakarta and Sao Paulo cost more)",
        "originalCurrency": "USD",
        "egress": {
            "tiers": tiers, "freeGBPerMonth": 0,
            "perServer": {"includedTB": None, "minTB": _num(min(paid) / 1000), "maxTB": _num(max(paid) / 1000),
                          "byPlan": True, "pooled": True},
            "unmetered": False,
            "notes": [
                "Each Linode adds its plan's transfer allowance to an account-wide pool; only usage beyond the "
                f"pool is billed at ${nt}/GB. Inbound traffic is free.",
                f"Smallest plan {smallest.get('id')}: {smallest.get('transfer')} GB/month included.",
                f"{no_transfer} plans (some GPU, Accelerated and G8 Dedicated) include no transfer; all their "
                "egress is billed. NodeBalancers add no allowance.",
            ],
        },
        "kubernetesControlPlane": {
            **money(lke_sa["hourly"], lke_sa.get("monthly")), "freeTier": "Standard LKE control plane is free.",
            "tiers": k8s_tiers, "notes": [],
        },
        "loadBalancer": {"name": "NodeBalancer", **money(nb["hourly"], nb.get("monthly")),
                         "dataProcessing": None,
                         "notes": ["Traffic through a NodeBalancer counts against the transfer pool."]},
        "ipv4": {**money(0.0), "includedWithServer": True, "additional": None,
                 "notes": [STATIC_FACTS["linode.ipv4IncludedWithLinode"]["note"]]},
        "staticFacts": [static_fact("linode.ipv4IncludedWithLinode")],
        "sources": [f"{LINODE_API}/network-transfer/prices", f"{LINODE_API}/lke/types",
                    f"{LINODE_API}/nodebalancers/types", f"{LINODE_API}/linode/types"],
    }


def _linode_all(session: requests.Session, path: str) -> List[Dict]:
    data = get_json(session, f"{LINODE_API}/{path}", params={"page_size": 500})
    rows = data.get("data") or []
    if not rows:
        raise ValueError(f"Linode: empty {path}")
    return rows


def fetch_linode(session: requests.Session) -> Dict[str, Any]:
    return parse_linode(*(_linode_all(session, p) for p in
                          ("network-transfer/prices", "lke/types", "nodebalancers/types", "linode/types")))


# ---------------------------------------------------------------------------
# OVHcloud
# ---------------------------------------------------------------------------

OVH_PRICE_FACTOR = 1e8  # catalog prices are integers in 1/100,000,000 of the currency


def _ovh_addon(catalog: Dict, plan_code: str) -> Dict:
    for a in catalog.get("addons", []):
        if a.get("planCode") == plan_code:
            return a
    raise ValueError(f"OVH: addon {plan_code} not in catalog")


def _ovh_price(addon: Dict) -> float:
    pr = addon.get("pricings") or []
    if not pr:
        raise ValueError(f"OVH: {addon.get('planCode')} has no pricing")
    return pr[-1]["price"] / OVH_PRICE_FACTOR


def _ovh_display(addon: Dict) -> Optional[str]:
    return (((addon.get("blobs") or {}).get("commercial") or {}).get("price") or {}).get("display", {}).get("value")


def parse_ovh(catalog: Dict, fx: Fx) -> Dict[str, Any]:
    cur = (catalog.get("locale") or {}).get("currencyCode")
    if cur != "EUR":
        raise ValueError(f"OVH: expected EUR catalog, got {cur}")
    bw = _ovh_addon(catalog, "bandwidth_instance_out.consumption")
    regions = next((c.get("values") for c in bw.get("configurations", []) if c.get("name") == "region"), []) or []
    if _ovh_price(bw) != 0:
        raise ValueError("OVH: standard-region instance egress is no longer free")
    sgp = _ovh_addon(catalog, "bandwidth_instance_out.consumption.SGP1")
    sgp_pr = sgp["pricings"]
    sgp_free = sgp_pr[0]["quantity"]["max"] if sgp_pr[0]["price"] == 0 else 0
    sgp_price_eur = sgp_pr[-1]["price"] / OVH_PRICE_FACTOR

    mks_free = _ovh_price(_ovh_addon(catalog, "mks.free.hour.consumption"))
    mks_std = _ovh_price(_ovh_addon(catalog, "mks.standard.hour.consumption"))
    lb_h = _ovh_price(_ovh_addon(catalog, "octavia-loadbalancer.loadbalancer-s.hour.consumption"))
    lb_m = _ovh_price(_ovh_addon(catalog, "octavia-loadbalancer.loadbalancer-s.month.consumption"))
    lb_tech = (_ovh_addon(catalog, "octavia-loadbalancer.loadbalancer-s.hour.consumption").get("blobs") or {}).get(
        "technical") or {}
    pub = _ovh_addon(catalog, "publicip.ip.hour.consumption")
    fip_h = _ovh_price(_ovh_addon(catalog, "floatingip.floatingip.hour.consumption"))
    fip_m = _ovh_price(_ovh_addon(catalog, "floatingip.floatingip.month.consumption"))
    included_ip = _ovh_display(pub) == "included"

    return {
        "region": "GRA", "regionLabel": "Gravelines, France", "originalCurrency": "EUR", "eurUsdRate": r6(fx.rate),
        "egress": {
            "tiers": [{"fromGB": 0, "toGB": None, "pricePerGB": 0.0}], "freeGBPerMonth": 0, "perServer": None,
            "unmetered": True,
            "notes": [
                f"Public Cloud instance egress is included (not metered) in {', '.join(regions)}.",
                f"Exceptions: Singapore/Sydney include {sgp_free} GiB per month, then "
                f"EUR {sgp_price_eur}/GiB (~${r6(fx.usd(sgp_price_eur))}).",
            ],
        },
        "kubernetesControlPlane": {
            **eur_money(fx, mks_free), "freeTier": "MKS Free plan: no control-plane fee (99.5% SLO, up to 100 nodes).",
            "tiers": [
                {"name": "MKS Free", **eur_money(fx, mks_free)},
                {"name": "MKS Standard", **eur_money(fx, mks_std), "note": "99.99% SLA, larger etcd"},
            ],
            "notes": [],
        },
        "loadBalancer": {
            "name": "Public Cloud Load Balancer S (Octavia)", **eur_money(fx, lb_h, lb_m), "dataProcessing": None,
            "notes": [f"Size S: {(lb_tech.get('bandwidth') or {}).get('level', '?')} Mbit/s; monthly price is "
                      "OVHcloud's own monthly plan. Egress through it is free like instance egress."],
        },
        "ipv4": {
            **eur_money(fx, 0.0), "includedWithServer": included_ip,
            "additional": {"name": "Floating IP", **eur_money(fx, fip_h, fip_m)},
            "notes": ["Each instance's public IPv4 is included in the instance price." if included_ip
                      else "The catalog no longer marks the instance public IPv4 as included."],
        },
        "staticFacts": [],
        "sources": [OVH_CATALOG],
    }


def fetch_ovh(session: requests.Session, fx: Fx) -> Dict[str, Any]:
    return parse_ovh(get_json(session, OVH_CATALOG, timeout=180), fx)


# ---------------------------------------------------------------------------
# Scaleway
# ---------------------------------------------------------------------------

def _scw_eur(p: Dict) -> float:
    rp = (p.get("price") or {}).get("retail_price") or {}
    if rp.get("currency_code") not in (None, "EUR"):
        raise ValueError(f"Scaleway: unexpected currency {rp.get('currency_code')}")
    size = (p.get("unit_of_measure") or {}).get("size") or 1
    return (float(rp.get("units") or 0) + float(rp.get("nanos") or 0) / 1e9) / float(size)


def _scw(products: List[Dict], sku: str) -> Dict:
    for p in products:
        if p.get("sku") == sku:
            return p
    raise ValueError(f"Scaleway: SKU {sku} not in catalog")


def parse_scaleway(zone_products: List[Dict], k8s_products: List[Dict], fx: Fx,
                   region: str = "fr-par", zone: str = "fr-par-1") -> Dict[str, Any]:
    zshort = zone.replace("fr-", "").replace("-", "")  # fr-par-1 -> par1
    kap = _scw_eur(_scw(k8s_products, f"/k8s/control-plane/{region}"))
    k8s_tiers = [{"name": "Kapsule mutualized", **eur_money(fx, kap)}]
    for n in (4, 8, 16):
        try:
            k8s_tiers.append({"name": f"Kapsule Dedicated-{n}",
                              **eur_money(fx, _scw_eur(_scw(k8s_products, f"/k8s/control-plane/kapsule-dedicated-{n}/{region}")))})
        except ValueError:
            pass
    try:
        kosmos = _scw_eur(_scw(k8s_products, f"/k8s/multicloud/control-plane/{region}"))
        k8s_tiers.append({"name": "Kosmos mutualized (multi-cloud)", **eur_money(fx, kosmos)})
    except ValueError:
        pass

    lbs = [p for p in zone_products if p.get("product_category") == "Loadbalancer"
           and ((p.get("properties") or {}).get("load_balancer") or {}).get("node")
           and p.get("status") == "general_availability"]
    if not lbs:
        raise ValueError("Scaleway: no load balancer offers")
    cheapest = min(lbs, key=_scw_eur)
    lb_ip = _scw_eur(_scw(zone_products, f"/network/loadbalancer/ip/{zshort}"))
    bw = cheapest["properties"]["load_balancer"]["node"].get("bandwidth")
    ip = _scw_eur(_scw(zone_products, f"/network/ipam/ipv4/{zone}"))
    unmetered = static_fact("scaleway.instanceEgressUnmetered")
    return {
        "region": zone, "regionLabel": "Paris 1, France", "originalCurrency": "EUR", "eurUsdRate": r6(fx.rate),
        "egress": {
            "tiers": [{"fromGB": 0, "toGB": None, "pricePerGB": 0.0}], "freeGBPerMonth": 0, "perServer": None,
            "unmetered": True,
            "notes": [unmetered["note"] + " Bandwidth is capped per Instance type instead."],
        },
        "kubernetesControlPlane": {
            **eur_money(fx, kap), "freeTier": "Kapsule with the mutualized control plane has no fee.",
            "tiers": k8s_tiers, "notes": [],
        },
        "loadBalancer": {
            "name": f"Load Balancer {cheapest.get('product')}", **eur_money(fx, _scw_eur(cheapest)),
            "dataProcessing": None,
            "notes": [f"{cheapest.get('product')}: {int(bw / 1e6) if bw else '?'} Mbit/s. Its public IP is "
                      f"billed separately at EUR {lb_ip}/h. Catalog prices are per hour of existence."],
        },
        "ipv4": {
            **eur_money(fx, ip), "includedWithServer": False, "additional": None,
            "notes": ["Instances need a (zonal) flexible IPv4 for a public IPv4; IPv6 is free."],
        },
        "staticFacts": [unmetered],
        "sources": [f"{SCW_CATALOG}?zone={zone}", f"{SCW_CATALOG}?product_types=kubernetes"],
    }


def _scw_fetch(session: requests.Session, params: Dict[str, str]) -> List[Dict]:
    out: List[Dict] = []
    for page in range(1, 30):
        data = get_json(session, SCW_CATALOG, params={**params, "page_size": "500", "page": str(page)})
        batch = data.get("products") or []
        out.extend(batch)
        total = data.get("total_count")
        if not batch or len(batch) < 500 or (total is not None and len(out) >= int(total)):
            break
    if not out:
        raise ValueError(f"Scaleway: empty catalog for {params}")
    return out


def fetch_scaleway(session: requests.Session, fx: Fx) -> Dict[str, Any]:
    return parse_scaleway(_scw_fetch(session, {"zone": "fr-par-1"}),
                          _scw_fetch(session, {"product_types": "kubernetes"}), fx)


# ---------------------------------------------------------------------------
# Hetzner
# ---------------------------------------------------------------------------

HETZNER_LB11 = "CLOUD_25"
HETZNER_PRIMARY_IPV4 = "CLOUD_21"

_HZ_TRAFFIC_RE = re.compile(
    r"Cloud servers (?:located in the|at) (?P<area>EU|U\.S\.|AP) (?:locations )?include at least "
    r"(?P<tb>[\d.]+) TB of included traffic\. For each additional TB at [\w.\- ]+? locations we charge "
    r"€ ?(?P<eur>[\d.,]+)")


def parse_hetzner_traffic(page_html: str) -> Dict[str, Dict[str, float]]:
    """{'EU': {'includedTB': 20, 'eurPerTB': 1.0}, 'U.S.': ..., 'AP': ...} from a Cloud plan page."""
    text = html_text(page_html)
    out: Dict[str, Dict[str, float]] = {}
    for m in _HZ_TRAFFIC_RE.finditer(text):
        out.setdefault(m.group("area"), {"includedTB": float(m.group("tb")),
                                         "eurPerTB": float(m.group("eur").replace(",", "."))})
    if "EU" not in out:
        raise ValueError("Hetzner: EU traffic terms not found on the cloud page")
    return out


def _hz_location(product: Dict, datacenter: str) -> Dict:
    locs = product.get("locations") or []
    for loc in locs:
        if loc.get("datacenter") in (datacenter, "ALL") and loc.get("active", True):
            return loc["prices"]
    raise ValueError(f"Hetzner: {product.get('productId')} has no price for {datacenter}")


def _f(x: Any) -> Optional[float]:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _usd_list(prices: Dict) -> Optional[Dict[str, Optional[float]]]:
    h, m = _f((prices.get("hourly") or {}).get("USD")), _f((prices.get("monthly") or {}).get("USD"))
    return {"pricePerHour": r6(h), "priceMonthly": r2(m)} if h is not None else None


def parse_hetzner(lb_product: Dict, ip_product: Dict, cloud_page_html: str, fx: Fx,
                  datacenter: str = "FSN1") -> Dict[str, Any]:
    traffic = parse_hetzner_traffic(cloud_page_html)
    eu = traffic["EU"]
    lb = _hz_location(lb_product, datacenter)
    ip = _hz_location(ip_product, datacenter)
    lb_h, lb_m = _f(lb["hourly"]["EUR"]), _f(lb["monthly"]["EUR"])
    ip_h, ip_m = _f(ip["hourly"]["EUR"]), _f(ip["monthly"]["EUR"])
    if not (lb_h and lb_m and ip_h and ip_m):
        raise ValueError("Hetzner: missing EUR prices")
    per_gb_eur = eu["eurPerTB"] / 1000.0  # Hetzner bills traffic in decimal TB (100 MB blocks)
    other = "; ".join(f"{k}: {_num(v['includedTB'])} TB included, EUR {v['eurPerTB']}/TB"
                      for k, v in traffic.items() if k != "EU")
    return {
        "region": "fsn1", "regionLabel": "Falkenstein, Germany", "originalCurrency": "EUR", "eurUsdRate": r6(fx.rate),
        "egress": {
            "tiers": [{"fromGB": 0, "toGB": None, "pricePerGB": r6(fx.usd(per_gb_eur))}],
            "original": {"currency": "EUR", "pricePerTB": eu["eurPerTB"]},
            "freeGBPerMonth": 0,
            "perServer": {"includedTB": _num(eu["includedTB"]), "minTB": None, "maxTB": None,
                          "byPlan": False, "pooled": False},
            "unmetered": False,
            "notes": [f"Each EU cloud server includes {_num(eu['includedTB'])} TB/month; overage EUR "
                      f"{eu['eurPerTB']} per TB, billed in 100 MB blocks. Only outgoing traffic counts."]
                     + ([f"Other locations — {other}."] if other else []),
        },
        "kubernetesControlPlane": None,
        "kubernetesControlPlaneNote": "Hetzner has no managed Kubernetes service; clusters are self-managed "
                                      "(e.g. k3s, with the official hcloud cloud-controller-manager).",
        "loadBalancer": {"name": "Load Balancer LB11", **eur_money(fx, lb_h, lb_m), "dataProcessing": None,
                         "usdListPrice": _usd_list(lb),
                         "notes": ["Monthly figure is Hetzner's monthly cap. usdListPrice is Hetzner's own USD "
                                   "price list (what US customers are billed)."]},
        "ipv4": {
            **eur_money(fx, ip_h, ip_m), "includedWithServer": False, "additional": None,
            "usdListPrice": _usd_list(ip),
            "notes": ["Primary IPv4 is billed separately from the server (servers can run IPv6-only); "
                      "monthly figure is Hetzner's cap."],
        },
        "staticFacts": [],
        "sources": [f"{HETZNER_PRICE_API}/products/{HETZNER_LB11}", f"{HETZNER_PRICE_API}/products/{HETZNER_PRIMARY_IPV4}",
                    HETZNER_CLOUD_PAGE],
    }


def fetch_hetzner(session: requests.Session, fx: Fx) -> Dict[str, Any]:
    lb = get_json(session, f"{HETZNER_PRICE_API}/products/{HETZNER_LB11}")
    ip = get_json(session, f"{HETZNER_PRICE_API}/products/{HETZNER_PRIMARY_IPV4}")
    page = get_text(session, HETZNER_CLOUD_PAGE)
    return parse_hetzner(lb, ip, page, fx)


# ---------------------------------------------------------------------------
# Vultr
# ---------------------------------------------------------------------------

def parse_vultr_pricing_page(page_html: str) -> Dict[str, Any]:
    """Overage $/GB, load balancer price and VKE control-plane fee from vultr.com/pricing."""
    text = html_text(page_html)
    over = re.search(r"We charge \$([\d.]+) per GB for bandwidth used in excess", text)
    lb = re.search(r"Load Balancers \$([\d.]+) /mo \$([\d.]+)/hr", text)
    vke_free = "Kubernetes Engine provides the control plane free of charge" in text
    if not (over and lb and vke_free):
        raise ValueError("Vultr: pricing page layout changed")
    return {"overagePerGB": float(over.group(1)), "lbMonthly": float(lb.group(1)), "lbHourly": float(lb.group(2)),
            "vkeHourly": 0.0}


def parse_vultr(plans: List[Dict], page: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    paid = [p for p in plans if (p.get("monthly_cost") or 0) > 0 and (p.get("bandwidth") or 0) > 0]
    if not paid:
        raise ValueError("Vultr: no plans with bandwidth")
    bws = [p["bandwidth"] for p in paid]
    by_id = {p["id"]: p for p in plans}
    ipv4_premiums = sorted({round(p["monthly_cost"] - by_id[p["id"] + "-v6"]["monthly_cost"], 2)
                            for p in paid if p["id"] + "-v6" in by_id})
    facts: List[Dict[str, Any]] = []
    sources = [VULTR_PLANS, VULTR_PRICING_PAGE]
    if page is None:
        facts = [static_fact("vultr.bandwidthOveragePerGB"), static_fact("vultr.loadBalancer"),
                 static_fact("vultr.vkeControlPlaneFree")]
        page = {"overagePerGB": facts[0]["value"], "lbMonthly": facts[1]["value"]["monthly"],
                "lbHourly": facts[1]["value"]["hourly"], "vkeHourly": facts[2]["value"]}
    ip_notes = ["One public IPv4 is included in each instance's price."]
    if ipv4_premiums:
        ip_notes.append("IPv6-only variants of the same plan are "
                        + "/".join(f"${x:.2f}" for x in ipv4_premiums) + "/month cheaper.")
    smallest = min(paid, key=lambda p: p["monthly_cost"])
    return {
        "region": "ewr", "regionLabel": "New Jersey (same price in most locations)", "originalCurrency": "USD",
        "egress": {
            "tiers": [{"fromGB": 0, "toGB": None, "pricePerGB": r6(page["overagePerGB"])}], "freeGBPerMonth": 0,
            # Vultr's "TB" is 1024 GB (512 GB plans are sold as "0.50 TB").
            "perServer": {"includedTB": None, "minTB": _num(min(bws) / 1024), "maxTB": _num(max(bws) / 1024),
                          "byPlan": True, "pooled": None},
            "unmetered": False,
            "notes": [f"Each plan includes a monthly bandwidth quota (smallest paid plan {smallest['id']}: "
                      f"{smallest['bandwidth']} GB); usage above the quota costs ${page['overagePerGB']}/GB."],
        },
        "kubernetesControlPlane": {
            **money(page["vkeHourly"]), "freeTier": "VKE control plane is free.",
            "tiers": [{"name": "Vultr Kubernetes Engine", **money(page["vkeHourly"])}], "notes": [],
        },
        "loadBalancer": {"name": "Load Balancer", **money(page["lbHourly"], page["lbMonthly"]), "dataProcessing": None,
                         "notes": []},
        "ipv4": {**money(0.0), "includedWithServer": True, "additional": None, "notes": ip_notes},
        "staticFacts": facts,
        "sources": sources,
    }


def fetch_vultr(session: requests.Session) -> Dict[str, Any]:
    plans = get_json(session, VULTR_PLANS, params={"per_page": 500}).get("plans") or []
    page = None
    try:
        r = session.get(VULTR_PRICING_PAGE, timeout=30, headers={"Accept": "text/html"})
        r.raise_for_status()
        page = parse_vultr_pricing_page(r.text)
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Vultr pricing page unavailable (%s); using verified static facts", redact(exc))
    return parse_vultr(plans, page)


# ---------------------------------------------------------------------------
# Validation and orchestration
# ---------------------------------------------------------------------------

def validate_entry(provider: str, e: Dict[str, Any]) -> None:
    eg = e.get("egress") or {}
    tiers = eg.get("tiers") or []
    if not tiers:
        raise ValueError(f"{provider}: no egress tiers")
    prev_to: Optional[float] = 0
    for i, t in enumerate(tiers):
        if t["fromGB"] != prev_to:
            raise ValueError(f"{provider}: egress tiers not contiguous at {t}")
        if t["pricePerGB"] is None or not 0 <= t["pricePerGB"] < 1:
            raise ValueError(f"{provider}: implausible egress price {t}")
        if t["toGB"] is None and i != len(tiers) - 1:
            raise ValueError(f"{provider}: open-ended tier before the last")
        prev_to = t["toGB"]
    if tiers[-1]["toGB"] is not None:
        raise ValueError(f"{provider}: last egress tier must be open-ended")
    k8s = e.get("kubernetesControlPlane")
    if k8s is None and not e.get("kubernetesControlPlaneNote"):
        raise ValueError(f"{provider}: null kubernetesControlPlane needs a note")
    if k8s is not None and not (0 <= k8s["pricePerHour"] < 5 and k8s.get("tiers")):
        raise ValueError(f"{provider}: implausible kubernetes control plane {k8s}")
    lb = e.get("loadBalancer") or {}
    if not (lb.get("pricePerHour") and 0 < lb["pricePerHour"] < 1):
        raise ValueError(f"{provider}: implausible load balancer {lb}")
    ip = e.get("ipv4") or {}
    if ip.get("pricePerHour") is None or not 0 <= ip["pricePerHour"] < 0.1:
        raise ValueError(f"{provider}: implausible ipv4 {ip}")


def load_previous(path: Path) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data.get("providers") or {}
    except (OSError, ValueError):
        return {}


def build(previous: Dict[str, Any], fetchers: Dict[str, Callable[[], Optional[Dict[str, Any]]]],
          now: Optional[str] = None) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """Run fetchers; returns (document, succeeded, failed).

    A fetcher returning None means "skipped by design" (gcp without key): the
    previous entry is carried over untouched apart from ``carriedOver``.
    """
    now = now or _now()
    providers: Dict[str, Any] = {}
    ok: List[str] = []
    failed: List[str] = []
    for pid in [p for p in PROVIDER_ORDER if p in fetchers] + [p for p in fetchers if p not in PROVIDER_ORDER]:
        try:
            entry = fetchers[pid]()
            if entry is None:
                if pid in previous:
                    providers[pid] = {**previous[pid], "carriedOver": True}
                    logger.info("%s: skipped, previous entry (lastUpdated %s) carried over",
                                pid, previous[pid].get("lastUpdated"))
                else:
                    logger.info("%s: skipped, no previous entry", pid)
                continue
            validate_entry(pid, entry)
            providers[pid] = {"lastUpdated": now, "stale": False, "carriedOver": False, **entry}
            ok.append(pid)
            logger.info("%s: ok", pid)
        except Exception as exc:  # noqa: BLE001 - one provider must not sink the others
            failed.append(pid)
            reason = redact(f"{type(exc).__name__}: {exc}")[:300]
            logger.error("%s: failed: %s", pid, reason)
            if pid in previous:
                providers[pid] = {**previous[pid], "stale": True, "staleReason": reason}
    doc = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": now,
        "currency": "USD",
        "hoursPerMonth": HOURS_PER_MONTH,
        "providers": providers,
    }
    return doc, ok, failed


def default_fetchers(session: requests.Session, fx: Fx) -> Dict[str, Callable[[], Optional[Dict[str, Any]]]]:
    gcp_key = os.environ.get("GCP_API_KEY", "").strip()
    return {
        "aws": lambda: fetch_aws(session),
        "azure": lambda: fetch_azure(session),
        "gcp": (lambda: fetch_gcp(session, gcp_key)) if gcp_key else (lambda: None),
        "oci": lambda: fetch_oci(session),
        "linode": lambda: fetch_linode(session),
        "ovh": lambda: fetch_ovh(session, fx),
        "scaleway": lambda: fetch_scaleway(session, fx),
        "hetzner": lambda: fetch_hetzner(session, fx),
        "vultr": lambda: fetch_vultr(session),
    }


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    ap.add_argument("--only", nargs="*", help="fetch only these providers (others keep their previous entry)")
    args = ap.parse_args(argv)

    previous = load_previous(args.output)
    session = make_session()
    fetchers = default_fetchers(session, Fx())
    if args.only:
        keep = set(args.only)
        fetchers = {p: (f if p in keep else (lambda: None)) for p, f in fetchers.items()}
    doc, ok, failed = build(previous, fetchers)
    if args.only:  # providers not asked for keep their previous entry verbatim
        doc["providers"] = {p: (e if p in keep else previous.get(p, e)) for p, e in doc["providers"].items()}
    if not ok:
        logger.error("every provider failed; %s left untouched", args.output)
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.output.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, args.output)
    logger.info("wrote %s: %d ok, %d failed (%s)", args.output, len(ok), len(failed), ", ".join(failed) or "-")
    return 0


if __name__ == "__main__":
    sys.exit(main())

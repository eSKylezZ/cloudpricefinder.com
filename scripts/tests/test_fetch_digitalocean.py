"""Tests for scripts/fetch_digitalocean.py (no network).

Fixtures follow the documented `all_sizes` response example and the `size` /
`gpu_info` schemas in DigitalOcean's official OpenAPI spec:
https://docs.digitalocean.com/reference/api/digitalocean/#tag/Sizes
(https://api-engineering.nyc3.cdn.digitaloceanspaces.com/spec-ci/DigitalOcean-public.v2.yaml)
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import scripts.fetch_digitalocean as do  # noqa: E402

TS = "2026-12-02T00:00:00+00:00"

# Verbatim from the documented example (GET /v2/sizes)
DOC_SIZE = {
    "slug": "s-1vcpu-1gb", "memory": 1024, "vcpus": 1, "disk": 25, "transfer": 1,
    "price_monthly": 5, "price_hourly": 0.00743999984115362,
    "regions": ["ams2", "ams3", "blr1", "fra1", "lon1", "nyc1", "nyc2", "nyc3", "sfo1", "sfo2", "sfo3",
                "sgp1", "tor1"],
    "available": True, "description": "Basic",
    "disk_info": [{"type": "local", "size": {"amount": 25, "unit": "gib"}}],
}

GPU_SIZE = {
    "slug": "gpu-h100x8-640gb", "memory": 1966080, "vcpus": 160, "disk": 2046, "transfer": 60,
    "price_monthly": 16089.6, "price_hourly": 23.92, "regions": ["nyc2", "tor1"], "available": True,
    "description": "H100 GPU - 8X",
    # gpu_info shape from the documented schema (count, fabric, model, vram{amount, unit})
    "gpu_info": {"count": 8, "fabric": True, "model": "nvidia_h100", "vram": {"amount": 640, "unit": "gib"}},
}


def _page(sizes, next_url=None, total=3):
    links = {"pages": {"last": "https://api.digitalocean.com/v2/sizes?page=2&per_page=200"}}
    if next_url:
        links["pages"]["next"] = next_url
    return {"sizes": sizes, "links": links, "meta": {"total": total}}


@pytest.fixture
def fake_api(monkeypatch):
    calls = []
    pages = {
        1: _page([DOC_SIZE, dict(DOC_SIZE, slug="s-2vcpu-4gb-amd", memory=4096, vcpus=2, price_monthly=28,
                                 price_hourly=0.04167)], "https://api.digitalocean.com/v2/sizes?page=2&per_page=200"),
        2: _page([GPU_SIZE, dict(DOC_SIZE, slug="c-2", description="CPU-Optimized", available=False)]),
    }

    def fake_get_json(session, url, params=None, **kw):
        calls.append((dict(params), session.headers.get("Authorization")))
        return pages[params["page"]]

    monkeypatch.setattr(do, "get_json", fake_get_json)
    monkeypatch.setattr(do, "MIN_PLANS", 1)
    monkeypatch.setenv("DIGITALOCEAN_TOKEN", "test-token")
    return calls


def test_missing_token_raises(monkeypatch):
    monkeypatch.delenv("DIGITALOCEAN_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match=r"DigitalOcean token not set \(DIGITALOCEAN_TOKEN\)"):
        do.fetch_digitalocean_data()


def test_paginates_with_per_page_200(fake_api):
    recs = do.fetch_digitalocean_data()
    assert [p["page"] for p, _ in fake_api] == [1, 2]
    assert all(p["per_page"] == 200 and auth == "Bearer test-token" for p, auth in fake_api)
    # unavailable c-2 skipped
    assert sorted(r["instanceType"] for r in recs) == ["gpu-h100x8-640gb", "s-1vcpu-1gb", "s-2vcpu-4gb-amd"]


def test_doc_example_record():
    rec = do.build_record(DOC_SIZE, TS)
    assert rec["priceUSD_hourly"] == pytest.approx(0.00744)
    assert rec["priceUSD_monthly"] == 5
    assert rec["memoryGiB"] == 1.0 and rec["vCPU"] == 1 and rec["diskSizeGB"] == 25
    assert rec["family"] == "basic" and rec["tenancy"] == "shared"
    assert "regionPricing" not in rec  # same price in every region
    assert len(rec["regions"]) == 13
    assert rec["locationDetails"][0] == {"code": "ams2", "city": "Amsterdam", "country": "Netherlands",
                                         "countryCode": "NL", "region": "eu-west"}
    assert rec["lastUpdated"] == TS and rec["dataSource"] == "api"


def test_premium_basic_family():
    rec = do.build_record(dict(DOC_SIZE, slug="s-2vcpu-4gb-amd"), TS)
    assert rec["family"] == "basic-premium-amd"


def test_gpu_parsing_total_vram():
    rec = do.build_record(GPU_SIZE, TS)
    assert rec["gpu"] == {"count": 8, "type": "NVIDIA H100", "memoryGiB": 640.0}
    assert rec["family"] == "gpu" and rec["tenancy"] == "dedicated"


def test_gpu_parsing_per_gpu_vram():
    size = dict(GPU_SIZE, gpu_info={"count": 8, "model": "nvidia_h100", "vram": {"amount": 80, "unit": "gib"}})
    assert do.build_record(size, TS)["gpu"]["memoryGiB"] == 640.0


def test_too_few_plans_raises(fake_api, monkeypatch):
    monkeypatch.setattr(do, "MIN_PLANS", 40)
    with pytest.raises(RuntimeError, match="too few"):
        do.fetch_digitalocean_data()


def test_http_error_is_runtime_error(monkeypatch):
    import requests

    def boom(*a, **k):
        raise requests.HTTPError("401 Client Error: Unauthorized")

    monkeypatch.setattr(do, "get_json", boom)
    monkeypatch.setenv("DIGITALOCEAN_TOKEN", "secret-value")
    with pytest.raises(RuntimeError) as ei:
        do.fetch_digitalocean_data()
    assert "secret-value" not in str(ei.value)

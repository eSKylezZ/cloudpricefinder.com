"""Tests for scripts/fetch_hetzner_cloud.py (no network).

Fixtures (scripts/tests/fixtures/hetzner/, all fetched 2026-12-02):
  cost-optimized.html / regular-performance.html / general-purpose.html
      trimmed plan rows of https://www.hetzner.com/cloud/<plan>/
  matrix-ax.html / matrix-sx.html / matrix-gpu.html
      trimmed https://www.hetzner.com/dedicated-rootserver/matrix-<x>/
  api/<productId>.json
      unmodified https://website-price-api.hetzner.com/api/v1/products/<productId>
  live_data_sb.json
      5 servers from https://www.hetzner.com/_resources/app/data/app/live_data_sb.json
"""

import copy
import json
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import scripts.fetch_hetzner_cloud as hz  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "hetzner"
TS = "2026-12-02T00:00:00+00:00"

PAGE_FIXTURES = {
    hz.CLOUD_PAGES["cost-optimized"]: "cost-optimized.html",
    hz.CLOUD_PAGES["regular-performance"]: "regular-performance.html",
    hz.CLOUD_PAGES["general-purpose"]: "general-purpose.html",
    hz.DEDICATED_PAGES["ax"]: "matrix-ax.html",
    hz.DEDICATED_PAGES["sx"]: "matrix-sx.html",
    hz.GPU_PAGE: "matrix-gpu.html",
}


def _html(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def _product(pid):
    path = FIXTURES / "api" / f"{pid}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _auction():
    return json.loads((FIXTURES / "live_data_sb.json").read_text(encoding="utf-8"))


class FakeApi(hz.PriceApi):
    def __init__(self):
        super().__init__(session=None)

    def product(self, product_id):
        return _product(product_id)


@pytest.fixture(autouse=True)
def no_rate(monkeypatch):
    # Every fixture product carries a native USD price; any conversion is a bug.
    def boom(*a, **k):
        raise AssertionError("EUR->USD conversion must not be needed")

    monkeypatch.setattr(hz, "convert_currency", boom)
    monkeypatch.setattr(hz, "REQUEST_PAUSE", 0)


@pytest.fixture
def fake_net(monkeypatch):
    """Serve pages and API responses from fixtures; record every URL requested."""
    calls = []

    def fake_get_text(session, url, **kw):
        calls.append(url)
        return _html(PAGE_FIXTURES[url])

    def fake_get_json(session, url, params=None, **kw):
        calls.append(url)
        assert "Authorization" not in session.headers  # keyless
        if url == hz.AUCTION_URL:
            return _auction()
        pid = url.rsplit("/", 1)[-1]
        data = _product(pid)
        if data is None:
            resp = requests.Response()
            resp.status_code = 404
            raise requests.HTTPError("404 Not Found", response=resp)
        return data

    monkeypatch.setattr(hz, "_get_text", fake_get_text)
    monkeypatch.setattr(hz, "get_json", fake_get_json)
    monkeypatch.setattr(hz, "DEDICATED_PAGES", {k: hz.DEDICATED_PAGES[k] for k in ("ax", "sx")})
    monkeypatch.setattr(hz, "MIN_CLOUD_PLANS", 1)
    monkeypatch.setattr(hz, "MIN_DEDICATED", 1)
    monkeypatch.setattr(hz, "MIN_AUCTION", 1)
    return calls


# --- Price API helpers -------------------------------------------------------

def test_product_prices_native_usd_per_datacenter():
    p = hz.product_prices(_product("CLOUD_140"))
    assert sorted(p) == ["ash", "fsn1", "hel1", "hil", "nbg1", "sin"]
    assert p["hel1"]["hourly"] == 0.0096 and p["hel1"]["monthly"] == 5.99
    assert p["hel1"]["hourlyEUR"] == 0.008 and p["hel1"]["monthlyEUR"] == 4.99
    assert p["sin"]["monthly"] == 8.99 and p["fsn1"]["monthly"] == 7.49
    assert all(v["usdNative"] for v in p.values())
    setup = hz.product_prices(_product("ROBOT_1719"))["fsn1"]
    assert setup["setup"] == 59.0 and setup["setupEUR"] == 49.0


def test_product_prices_eur_fallback_and_inactive():
    prod = copy.deepcopy(_product("CLOUD_132"))
    del prod["locations"][0]["prices"]["hourly"]["USD"]
    prod["locations"][1]["active"] = False
    p = hz.product_prices(prod, rate=1.2)
    assert p["hel1"]["hourly"] == pytest.approx(0.0088 * 1.2) and p["hel1"]["usdNative"] is False
    assert "fsn1" not in p  # inactive datacenter dropped


# --- Cloud servers: HTML specs joined with API prices --------------------------

def _cloud_records():
    rows = []
    for key in hz.CLOUD_PAGES:
        rows.extend(hz.parse_cloud_page(_html(PAGE_FIXTURES[hz.CLOUD_PAGES[key]]), key))
    return {r["instanceType"]: r for r in hz.build_cloud_records(rows, FakeApi(), TS)}


def test_cloud_page_rows_carry_product_keys_and_locations():
    rows = {r["name"]: r for r in hz.parse_cloud_page(_html("regular-performance.html"), "regular-performance")}
    assert rows["cpx02"]["productId"] == "CLOUD_140" and rows["cpx02"]["addonIds"] == ["CLOUD_21"]
    assert rows["cpx02"]["locations"] == ["fsn1", "hel1", "nbg1", "sin"]
    assert rows["cpx11"]["locations"] == ["ash", "hil"]
    co = {r["name"]: r for r in hz.parse_cloud_page(_html("cost-optimized.html"), "cost-optimized")}
    assert co["cx23"]["notAvailable"] is True and co["cax11"]["arm"] is True


def test_cloud_join_per_datacenter_usd():
    recs = _cloud_records()
    assert set(recs) == {"cx23", "cax11", "cpx02", "cpx11", "ccx13"}
    cpx = recs["cpx02"]
    # API quotes ASH/HIL too, but the page sells CPX02 only in FSN1/NBG1/HEL1/SIN
    assert cpx["regions"] == ["fsn1", "hel1", "nbg1", "sin"]
    assert cpx["regionPricing"] == {"fsn1": 0.012, "hel1": 0.0096, "nbg1": 0.012, "sin": 0.0144}
    assert (cpx["priceUSD_hourly"], cpx["priceUSD_monthly"]) == (0.0096, 5.99)  # headline = cheapest (HEL1)
    assert cpx["originalPrice"] == {"hourly": 0.008, "monthly": 4.99, "currency": "EUR"}
    assert cpx["locationDetails"][0] == {"code": "fsn1", "city": "Falkenstein", "country": "Germany",
                                         "countryCode": "DE", "region": "eu-central"}
    # Server price only; the €0.50 / $0.60 primary IPv4 is stated, not included
    assert cpx["raw"]["priceIncludesIPv4"] is False and cpx["raw"]["ipv4MonthlyUSD"] == 0.6
    assert "excl. primary IPv4 (+$0.60/mo)" in cpx["description"]
    assert cpx["dataSource"] == "price-api" and cpx["source"] == hz.CLOUD_PAGES["regular-performance"]
    assert (cpx["vCPU"], cpx["memoryGiB"], cpx["diskSizeGB"]) == (1, 1.0, 20.0)
    assert recs["cpx11"]["regions"] == ["ash", "hil"] and recs["cpx11"]["priceUSD_monthly"] == 20.49


def test_cloud_record_shape_and_flags():
    recs = _cloud_records()
    cx = recs["cx23"]
    assert cx["regions"] == ["hel1", "nbg1"]  # API also prices FSN1; page lists NBG1,HEL1
    assert cx["raw"]["notAvailable"] is True and "not available" in cx["description"]
    assert cx["family"] == "cx-shared" and cx["tenancy"] == "shared" and cx["architecture"] == "x86_64"
    assert recs["cax11"]["architecture"] == "arm64" and recs["cax11"]["family"] == "cax-shared"
    ccx = recs["ccx13"]
    assert ccx["family"] == "ccx-dedicated" and ccx["tenancy"] == "dedicated"
    assert ccx["regions"] == ["ash", "hel1", "hil", "nbg1", "sin"]
    assert set(cx) >= {"provider", "type", "instanceType", "family", "architecture", "vCPU", "memoryGiB",
                       "diskSizeGB", "priceUSD_hourly", "priceUSD_monthly", "originalPrice", "regions",
                       "regionPricing", "locationDetails", "commitments", "source", "description",
                       "lastUpdated", "operatingSystem", "tenancy"}


def test_cloud_layout_changed_raises():
    with pytest.raises(RuntimeError, match="layout changed"):
        hz.parse_cloud_page("<html><body><table><tr><td>CX23</td></tr></table></body></html>", "cost-optimized")


def test_cloud_implausible_price_raises():
    class Bad(FakeApi):
        def product(self, pid):
            p = copy.deepcopy(_product(pid))
            if p and pid == "CLOUD_140":
                for loc in p["locations"]:
                    loc["prices"]["hourly"]["USD"] = "5.0"
            return p

    rows = hz.parse_cloud_page(_html("regular-performance.html"), "regular-performance")
    with pytest.raises(RuntimeError, match="implausible"):
        hz.build_cloud_records(rows, Bad(), TS)


# --- Dedicated servers -------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("Octa-Core Phoenix 1 (Zen4) Simultaneous Multithreading Virtualization (AMD-V)", (8, 16)),
    ("48-Core Genoa (Zen4) Simultaneous Multithreading Virtualization (AMD-V)", (48, 96)),
    ("8-Performance-Cores + 12-Efficient-Cores Arrow Lake Virtualization (Intel-VT)", (20, 20)),
    ("6-Performance-Cores + 8-Efficient-Cores Raptor Lake Hyper-Threading", (14, 20)),
    ("32-Cores Granite Rapids Hyper-Threading Technology Virtualization (Intel-VT)", (32, 64)),
    ("no cores here", (None, None)),
])
def test_parse_cores_threads(text, expected):
    assert hz.parse_cores_threads(text) == expected


def test_parse_storage_gb():
    assert hz.parse_storage_gb("2x 512 GB NVMe") == 1024
    assert hz.parse_storage_gb("2x 1.92 TB up to 2x 7.68 TB Gen4 NVMe DC-Edition") == 3840
    assert hz.parse_storage_gb("up to 4x 3.84 TB") is None


def test_matrix_page_specs():
    rows = {r["name"]: r for r in hz.parse_matrix_page(_html("matrix-ax.html"), "ax")}
    assert list(rows) == ["ax42", "ax102", "ax162"]
    ax = rows["ax42"]
    assert ax["productId"] == "ROBOT_1719" and ax["addonIds"] == ["ROBOT_1266"]
    assert (ax["cores"], ax["threads"], ax["memory_gb"], ax["disk_gb"]) == (8, 16, 64.0, 1024.0)
    assert ax["cpu"] == "AMD Ryzen 7 PRO 8700GE" and ax["locations"] == ["hel1", "fsn1"]
    assert rows["ax162"]["threads"] == 96
    sx = {r["name"]: r for r in hz.parse_matrix_page(_html("matrix-sx.html"), "sx")}
    # HDD + NVMe rows summed; RAM row uses colspan across two servers
    assert sx["sx65"]["disk_gb"] == 4 * 22000 + 2 * 1000
    assert sx["sx65"]["storage"] == "4x 22 TB SATA + 2x 1 TB NVMe"
    assert sx["sx135"]["memory_gb"] == 128.0 and sx["sx295"]["memory_gb"] == 256.0


def test_gpu_page_specs():
    rows = {r["name"]: r for r in hz.parse_gpu_page(_html("matrix-gpu.html"))}
    assert list(rows) == ["gex45", "gex63", "gex131", "gex430"]
    g = rows["gex45"]
    assert (g["cores"], g["threads"], g["memory_gb"], g["disk_gb"]) == (14, 20, 64.0, 1024.0)
    assert g["gpu"] == {"count": 1, "type": "NVIDIA RTX PRO 4000 Blackwell SFF Edition", "memoryGiB": 24.0}
    assert g["locations"] == ["hel1"]
    assert rows["gex430"]["gpu"] == {"count": 4, "type": "NVIDIA RTX PRO 6000 Blackwell Max-Q", "memoryGiB": 384.0}
    assert rows["gex131"]["memory_gb"] == 256.0 and rows["gex131"]["disk_gb"] is None  # 'up to' only
    assert rows["gex131"]["locations"] == ["hel1", "fsn1"]


def test_dedicated_records():
    rows = hz.parse_matrix_page(_html("matrix-ax.html"), "ax") + hz.parse_gpu_page(_html("matrix-gpu.html"))
    sources = {"ax": hz.DEDICATED_PAGES["ax"], "gex": hz.GPU_PAGE}
    recs = {r["instanceType"]: r for r in hz.build_dedicated_records(rows, FakeApi(), TS, sources)}
    ax = recs["ax42"]
    assert ax["type"] == "dedicated-server" and ax["family"] == "ax" and ax["tenancy"] == "dedicated"
    assert ax["vCPU"] == 16 and ax["memoryGiB"] == 64.0 and ax["diskSizeGB"] == 1024.0
    assert ax["regions"] == ["fsn1", "hel1"]  # page flags; API also quotes NBG1
    assert (ax["priceUSD_monthly"], ax["priceUSD_hourly"]) == (117.1, 0.1877)
    assert ax["originalPrice"] == {"hourly": 0.1559, "monthly": 97.3, "currency": "EUR"}
    assert ax["raw"]["setupFeeUSD"] == 59.0 and ax["raw"]["setupFeeEUR"] == 49.0
    assert ax["raw"]["ipv4MonthlyUSD"] == 1.9 and ax["raw"]["priceIncludesIPv4"] is False
    assert "gpu" not in ax
    gex = recs["gex45"]
    assert gex["family"] == "gex" and gex["regions"] == ["hel1"] and gex["vCPU"] == 20
    assert gex["gpu"] == {"count": 1, "type": "NVIDIA RTX PRO 4000 Blackwell SFF Edition", "memoryGiB": 24.0}
    assert gex["priceUSD_monthly"] == 247.1 and gex["raw"]["setupFeeUSD"] == 249.0
    assert recs["gex430"]["gpu"]["memoryGiB"] == 384.0 and recs["gex430"]["vCPU"] == 48
    assert "diskSizeGB" not in recs["gex131"]


def test_matrix_layout_changed_raises():
    with pytest.raises(RuntimeError, match="layout changed"):
        hz.parse_matrix_page("<html><body><p>AX42</p></body></html>", "ax")
    with pytest.raises(RuntimeError, match="layout changed"):
        hz.parse_gpu_page("<html><body></body></html>")


# --- Server Auction ------------------------------------------------------------

def test_auction_records():
    recs = {r["instanceType"]: r for r in hz.build_auction_records(_auction(), TS)}
    assert len(recs) == 5
    a = recs["auction-3122508"]
    assert a["type"] == "dedicated-server" and a["family"] == "server-auction"
    assert (a["vCPU"], a["memoryGiB"], a["diskSizeGB"]) == (8, 32.0, 1000.0)  # i7-6700 = 4C/8T
    assert (a["priceUSD_monthly"], a["priceUSD_hourly"]) == (94.0, 0.1506)
    assert a["originalPrice"] == {"hourly": 0.1346, "monthly": 84.0, "currency": "EUR"}
    assert a["regions"] == ["fsn1"] and a["regionPricing"] == {"fsn1": 0.1506}
    assert a["raw"]["datacenter"] == "FSN1-DC1" and a["raw"]["ipv4MonthlyUSD"] == 1.9
    assert "#3122508" in a["description"] and "2x 500 GB SSD" in a["description"]
    gpu = recs["auction-3122527"]
    assert gpu["gpu"] == {"count": 1, "type": "GeForce GTX 1080", "memoryGiB": 8.0}
    assert gpu["regions"] == ["hel1"]


def test_auction_unknown_cpu_skipped():
    data = _auction()
    data["server"][0]["Hardware"]["CPU"]["Name"] = "Intel Xeon Mystery 9999"
    data["server"][1]["Details"]["Datacenter"]["Name"] = "XYZ1-DC1"
    recs = hz.build_auction_records(data, TS)
    assert len(recs) == 3


def test_auction_bad_json_raises():
    with pytest.raises(RuntimeError, match="no 'server' list"):
        hz.build_auction_records({"foo": []}, TS)


# --- Entry point ---------------------------------------------------------------

def test_full_fetch_is_keyless_and_combines(fake_net, monkeypatch):
    monkeypatch.setenv("HCLOUD_TOKEN", "should-be-ignored")
    recs = hz.fetch_hetzner_cloud_data()
    kinds = {}
    for r in recs:
        kinds.setdefault((r["type"], r["family"]), 0)
        kinds[(r["type"], r["family"])] += 1
    assert kinds[("dedicated-server", "server-auction")] == 5
    assert kinds[("dedicated-server", "gex")] == 4
    assert kinds[("dedicated-server", "ax")] == 3 and kinds[("dedicated-server", "sx")] == 3
    assert sum(v for (t, _), v in kinds.items() if t == "cloud-server") == 5
    assert not any("api.hetzner.cloud" in u for u in fake_net)
    # The IPv4 add-on is fetched once per add-on id, not once per plan
    assert fake_net.count(f"{hz.PRICE_API}/products/CLOUD_21") == 1
    assert fake_net.count(f"{hz.PRICE_API}/products/ROBOT_1266") == 1


def test_auction_failure_keeps_other_records(fake_net, monkeypatch):
    real = hz.get_json

    def flaky(session, url, params=None, **kw):
        if url == hz.AUCTION_URL:
            raise requests.ConnectionError("down")
        return real(session, url, params, **kw)

    monkeypatch.setattr(hz, "get_json", flaky)
    recs = hz.fetch_hetzner_cloud_data()
    assert recs and not any(r["family"] == "server-auction" for r in recs)


def test_cloud_floor_raises(fake_net, monkeypatch):
    monkeypatch.setattr(hz, "MIN_CLOUD_PLANS", 50)
    with pytest.raises(RuntimeError, match="too few"):
        hz.fetch_hetzner_cloud_data()


def test_missing_product_skips_plan(fake_net, monkeypatch):
    real = hz._get_text

    def renamed(session, url, **kw):
        html = real(session, url, **kw)
        return html.replace("CLOUD_147+", "CLOUD_99999+")  # CCX13 product unknown to the API

    monkeypatch.setattr(hz, "_get_text", renamed)
    names = {r["instanceType"] for r in hz.fetch_hetzner_cloud_data()}
    assert "ccx13" not in names and "cpx02" in names

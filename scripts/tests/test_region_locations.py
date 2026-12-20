"""Checks for the curated region -> location (metro area) mapping in scripts/data/region_locations.json."""
import json
import re
import warnings
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MAPPING_PATH = REPO / "scripts" / "data" / "region_locations.json"
INDEX_PATH = REPO / "data" / "index.json"

CONTINENTS = {"Africa", "Asia", "Europe", "Middle East", "North America", "Oceania", "South America"}
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


@pytest.fixture(scope="module")
def mapping():
    return json.loads(MAPPING_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def index():
    if not INDEX_PATH.exists():
        pytest.skip("data/index.json not generated")
    return json.loads(INDEX_PATH.read_text(encoding="utf-8"))


def test_index_regions_are_mapped(mapping, index):
    # data/ changes on main every night, so a region a provider launched last
    # night must not fail every open PR. It warns here, and the nightly report
    # (check_data.py) lists it as a job to do.
    missing = [
        (p["id"], r)
        for p in index["providers"]
        for r in p.get("regions", [])
        if r not in mapping["regions"].get(p["id"], {})
    ]
    if missing:
        warnings.warn(f"regions missing from region_locations.json: {missing}", stacklevel=1)


def test_index_is_mostly_mapped(mapping, index):
    """Catches a broken or truncated map, which a warning alone would let through."""
    for p in index["providers"]:
        regions = p.get("regions", [])
        if p["id"] == "vast" or not regions:  # Vast: wherever its hosts are that day
            continue
        mapped = sum(r in mapping["regions"].get(p["id"], {}) for r in regions)
        assert mapped >= 0.8 * len(regions), f"{p['id']}: only {mapped}/{len(regions)} regions mapped"


def test_values_reference_known_locations(mapping):
    locs = mapping["locations"]
    bad = [
        (prov, region, slug)
        for prov, regions in mapping["regions"].items()
        for region, slug in regions.items()
        if slug is not None and slug not in locs
    ]
    assert not bad, f"unknown location slugs: {bad}"


def test_locations_are_well_formed(mapping):
    for slug, loc in mapping["locations"].items():
        assert SLUG_RE.match(slug), slug
        assert loc.get("name"), slug
        assert loc.get("country"), slug
        assert re.fullmatch(r"[A-Z]{2}", loc.get("countryCode", "")), slug
        assert loc.get("continent") in CONTINENTS, slug


def test_every_location_is_used(mapping):
    used = {s for regions in mapping["regions"].values() for s in regions.values() if s}
    assert set(mapping["locations"]) == used


def test_file_is_canonical(mapping):
    # Line endings are left to git (core.autocrlf may check it out as CRLF on Windows).
    text = MAPPING_PATH.read_bytes().decode("utf-8").replace("\r\n", "\n")
    assert text ==json.dumps(mapping, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


@pytest.mark.parametrize(
    "slug, members",
    [
        ("london", {"aws": "eu-west-2", "azure": "uksouth", "gcp": "europe-west2", "oci": "eu-london-1",
                    "linode": "gb-lon", "vultr": "lhr", "ovh": "UK1", "ibm": "eu-gb"}),
        ("frankfurt", {"aws": "eu-central-1", "azure": "germanywestcentral", "gcp": "europe-west3",
                       "oci": "eu-frankfurt-1", "linode": "de-fra-2", "vultr": "fra", "ovh": "DE1"}),
        ("virginia-us", {"aws": "us-east-1", "azure": "eastus", "gcp": "us-east4", "oci": "us-ashburn-1",
                         "ovh": "US-EAST-VA", "hetzner": "ash", "linode": "us-iad"}),
        ("tokyo", {"aws": "ap-northeast-1", "azure": "japaneast", "gcp": "asia-northeast1", "oci": "ap-tokyo-1",
                   "vultr": "nrt"}),
        ("new-york", {"vultr": "ewr", "linode": "us-east"}),
    ],
)
def test_cross_provider_groupings(mapping, slug, members):
    for prov, region in members.items():
        assert mapping["regions"][prov][region] == slug, (prov, region)


def test_distinct_metros_stay_apart(mapping):
    r = mapping["regions"]
    assert r["aws"]["us-east-1"] != r["aws"]["us-east-2"]
    assert r["aws"]["eu-west-2"] != r["aws"]["eu-west-1"]
    assert r["vultr"]["ewr"] != r["aws"]["us-east-1"]

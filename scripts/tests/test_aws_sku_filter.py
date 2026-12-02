"""fetch_aws._is_standard_ondemand_sku against real p5.4xlarge SKU attributes
(us-east-1, AWS publication 20261201195509)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.fetch_aws import _is_standard_ondemand_sku as ok  # noqa: E402


def sku(os_name, market="OnDemand", cap="Used", sw="NA", lic="No License required", op="RunInstances"):
    return {"operatingSystem": os_name, "marketoption": market, "capacitystatus": cap,
            "preInstalledSw": sw, "licenseModel": lic, "operation": op}


def test_keeps_the_real_ondemand_skus():
    assert ok(sku("Linux"))                                   # $6.88
    assert ok(sku("RHEL", op="RunInstances:0010"))             # $7.0528
    assert ok(sku("Windows", op="RunInstances:0002"))          # $7.616


def test_rejects_capacity_block_licence_surcharges():
    assert not ok(sku("Windows", market="CapacityBlock", op="RunInstances:0002:CB"))  # $0.736
    assert not ok(sku("RHEL", market="CapacityBlock", op="RunInstances:0010:CB"))     # $0.1728


def test_rejects_infrastructure_only_and_byol_windows():
    assert not ok(sku("Windows", lic="License Included - Infrastructure", op="RunInstances:0002:box"))  # $6.88
    assert not ok(sku("Windows", lic="Bring your own license", op="RunInstances:0800"))               # $6.88


def test_rejects_sql_and_capacity_reservation_variants():
    assert not ok(sku("Windows", sw="SQL Std", op="RunInstances:0006"))
    assert not ok(sku("Linux", cap="UnusedCapacityReservation"))
    assert not ok(sku("Linux", cap="AllocatedCapacityReservation"))


def test_missing_attributes_default_to_standard():
    assert ok({"operatingSystem": "Linux"})

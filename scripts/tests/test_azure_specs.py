"""Tests for scripts/azure_specs_from_docs.py and the docs lookup in fetch_azure.py.

Fixtures under fixtures/azure_docs/ are trimmed copies of Microsoft's VM size
pages (MicrosoftDocs/azure-compute-docs) covering the table layouts the
generator has to handle. No network access.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts import azure_specs_from_docs as gen  # noqa: E402
from scripts import fetch_azure  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "azure_docs"


@pytest.fixture(scope="module")
def specs():
    docs = gen.read_docs(FIXTURES)
    result, _conflicts = gen.build_specs(gen.collect_entries(docs))
    return result


# --- generator: table formats -------------------------------------------------

def test_current_size_table_with_footnotes_and_bold(specs):
    assert specs["Standard_B2pts_v2"] == {"vCPU": 2, "memoryGiB": 1, "gpu": None}
    assert specs["Standard_B2pls_v2"]["memoryGiB"] == 4
    assert specs["Standard_B4ps_v2"]["vCPU"] == 4


def test_old_size_table_layout(specs):
    assert specs["Standard_E64i_v3"] == {"vCPU": 64, "memoryGiB": 432, "gpu": None}
    assert specs["Standard_E4s_v3"]["memoryGiB"] == 32


def test_size_pages_win_over_benchmark_tables(specs):
    assert specs["Standard_E2_v3"]["memoryGiB"] == 16          # benchmark says 15.6
    assert specs["Standard_F2s_v2"] == {"vCPU": 2, "memoryGiB": 4, "gpu": None}  # benchmark-only size


def test_modernization_guides_are_ignored(specs):
    # The guide row would give NV6 12 vCPU / 112 GiB (its replacement's specs).
    assert specs["Standard_NV6"]["vCPU"] == 6
    assert specs["Standard_NV6"]["memoryGiB"] == 56


def test_archived_basic_tier_and_mb_memory(specs):
    assert specs["Basic_A0"] == {"vCPU": 1, "memoryGiB": 0.75, "gpu": None}
    assert specs["Basic_A1"]["memoryGiB"] == 1.75


def test_constrained_core_sizes_use_name_vcpus_and_base_memory(specs):
    # constrained-vcpu.md has a typo (Active vCPUs 4 for E4-2s_v3); the name wins.
    assert specs["Standard_E4-2s_v3"] == {"vCPU": 2, "memoryGiB": 32, "gpu": None}
    assert specs["Standard_E32-8s_v3"] == {"vCPU": 8, "memoryGiB": 256, "gpu": None}
    assert specs["Standard_E32-16s_v3"]["vCPU"] == 16


def test_gpu_columns_and_model_from_host_specs(specs):
    assert specs["Standard_NV36ads_A10_v5"] == {
        "vCPU": 36, "memoryGiB": 440, "gpu": {"count": 1, "type": "NVIDIA A10", "memoryGiB": 24}}
    assert specs["Standard_NV72ads_A10_v5"]["gpu"] == {"count": 2, "type": "NVIDIA A10", "memoryGiB": 48}


def test_fractional_gpu_keeps_fraction(specs):
    gpu = specs["Standard_NV6ads_A10_v5"]["gpu"]
    assert gpu == {"count": 0.1667, "fraction": "1/6", "type": "NVIDIA A10", "memoryGiB": 4}


def test_per_gpu_accelerator_memory_is_totalled(specs):
    assert specs["Standard_ND96amsr_A100_v4"]["gpu"] == {"count": 8, "type": "NVIDIA A100", "memoryGiB": 640}


def test_archived_gpu_table_model_from_size_name(specs):
    assert specs["Standard_NV12s_v2"]["gpu"] == {"count": 2, "type": "NVIDIA M60", "memoryGiB": 16}


def test_name_and_number_helpers():
    assert gen.normalise_size_name("Standard_E32-**16**s_v5<sup>1</sup>") == "Standard_E32-16s_v5"
    assert gen.normalise_size_name("[Standard_D2s_v5](d.md)") == "Standard_D2s_v5"
    assert gen.normalise_size_name("A1\\Basic_A1") == "Basic_A1"
    assert gen.normalise_size_name("Memory") is None
    assert gen.parse_number("1,128") == 1128
    assert gen.parse_number("1/6") == pytest.approx(1 / 6)
    assert gen.parse_number("") is None
    assert gen.constrained_base("Standard_E32-8s_v5") == ("Standard_E32s_v5", 8)
    assert gen.constrained_base("Standard_D2s_v5") is None


def test_write_specs_is_sorted_lf_two_space(tmp_path, specs):
    out = tmp_path / "specs.json"
    gen.write_specs(specs, out)
    raw = out.read_bytes()
    assert b"\r\n" not in raw and raw.endswith(b"\n")
    assert raw.startswith(b'{\n  "Basic_A0": {\n    "gpu": null,')
    assert list(json.loads(raw)) == sorted(specs)


# --- fetch_azure lookup ------------------------------------------------------

def test_b2pts_v2_is_exact_from_generated_json():
    assert fetch_azure.parse_sku_specs_with_source("Standard_B2pts_v2") == (2, 1.0, "exact")


def test_doc_lookup_variants(monkeypatch):
    monkeypatch.setattr(fetch_azure, "DOC_SKU_SPECS", {
        "Standard_E32s_v5": {"vCPU": 32, "memoryGiB": 256, "gpu": None},
        "Standard_M176ds_3_v3": {"vCPU": 176, "memoryGiB": 2794, "gpu": None},
        "Standard_D2_v2": {"vCPU": 2, "memoryGiB": 7, "gpu": None},
        "Standard_NG32adms_V620_v1": {"vCPU": 32, "memoryGiB": 176,
                                      "gpu": {"count": 1, "type": "AMD Radeon Pro V620", "memoryGiB": 32}},
        "Standard_NV6ads_A10_v5": {"vCPU": 6, "memoryGiB": 55,
                                   "gpu": {"count": 0.1667, "fraction": "1/6", "type": "NVIDIA A10", "memoryGiB": 4}},
    })
    f = fetch_azure.parse_sku_specs_with_source
    assert f("Standard_E32-8s_v5") == (8, 256.0, "exact")
    assert f("Standard_M176ds-44_3_v3") == (44, 2794.0, "exact")
    assert f("Standard_D2_v2_Promo") == (2, 7.0, "exact")
    assert f("Standard_NG32adms_V620 ") == (32, 176.0, "exact")
    # Not in the docs: hand table, then inference.
    assert f("Standard_B32ms") == (32, 128, "exact")
    assert f("Standard_D4s_v9")[2] == "inferred"
    # Record-shaped gpu: fractional GPUs become count 1 with the VM's share of memory.
    assert fetch_azure.doc_sku_gpu("Standard_NV6ads_A10_v5") == {"count": 1, "type": "NVIDIA A10", "memoryGiB": 4.0}
    assert fetch_azure.doc_sku_gpu("Standard_NG32adms_V620") == {
        "count": 1, "type": "AMD Radeon Pro V620", "memoryGiB": 32.0}
    assert fetch_azure.doc_sku_gpu("Standard_E32s_v5") is None

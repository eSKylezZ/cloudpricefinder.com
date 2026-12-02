#!/usr/bin/env python3
"""Build scripts/data/azure_vm_specs.json from Microsoft's public VM size docs.

The Azure Retail Prices API has no vCPU / memory / GPU fields, so
fetch_azure.py looks sizes up in the JSON this script writes. The source is
the public markdown of learn.microsoft.com's VM size pages, kept on GitHub in
MicrosoftDocs/azure-compute-docs (no API key or account needed):

  1. one unauthenticated GitHub API call lists the repo tree;
  2. every ``articles/virtual-machines/**.md`` file is downloaded from
     raw.githubusercontent.com (not rate limited like the API);
  3. each page has its ``[!INCLUDE ...]`` directives expanded, then every
     markdown table that has a size-name column plus vCPU / memory and/or
     accelerator columns is parsed.

Output (sorted keys, 2-space indent, LF)::

  {"Standard_D4s_v5": {"vCPU": 4, "memoryGiB": 16, "gpu": null},
   "Standard_NC24ads_A100_v4": {"vCPU": 24, "memoryGiB": 220,
       "gpu": {"count": 1, "type": "NVIDIA A100", "memoryGiB": 80}}, ...}

Conventions:
  * Microsoft's "GB" in these tables is treated as GiB.
  * gpu.memoryGiB is the VM's TOTAL accelerator memory (AWS convention). A few
    doc tables list it per GPU (e.g. ND96amsr_A100_v4: 8 GPUs, "80"); when the
    value equals one GPU's memory and count > 1 it is multiplied up.
  * Fractional GPUs (NVads_A10_v5 1/6 GPU, NVv4 1/8 MI25, ...) keep the real
    fraction: ``count`` is a float < 1 rounded to 4 dp, ``fraction`` holds the
    doc's text (e.g. "1/6") and ``memoryGiB`` is the VM's share of VRAM.
    fetch_azure.py turns that into a schema-valid record (count 1).
  * Constrained-core sizes (Standard_E32-8s_v5) are written explicitly when the
    docs list them; fetch_azure.py also derives any other X<N>-<M> size from
    its documented base size (Azure keeps the base size's memory).
  * Pages under sizes/ win over the constrained-vCPU page, which wins over the
    benchmark score tables (used only for sizes nothing else lists).

Re-run by hand (or from CI) with::

  python scripts/azure_specs_from_docs.py            # download + write JSON
  python scripts/azure_specs_from_docs.py --docs DIR # parse an existing checkout/cache
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

REPO = "MicrosoftDocs/azure-compute-docs"
BRANCH = "main"
TREE_URL = f"https://api.github.com/repos/{REPO}/git/trees/{BRANCH}?recursive=1"
RAW_URL = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/"
DOCS_ROOT = "articles/virtual-machines/"
USER_AGENT = "cloudpricefinder-azure-specs/1.0"
OUT_PATH = Path(__file__).resolve().parent / "data" / "azure_vm_specs.json"

# Retired series (Basic/Standard A v1, D/DS v1, G/GS, NV/NC/ND v1-v2, H, ...)
# were removed from the live docs but Microsoft still prices some of them.
# These pages are read at pinned commits of the public azure-docs repo, so the
# content never changes under us. Lowest priority: the live docs always win.
ARCHIVE_SOURCES = {
    "_archive/sizes-previous-gen.md":
        "MicrosoftDocs/azure-docs/7c9623dd867b997912af71c27c05df8234581b06/articles/virtual-machines/sizes-previous-gen.md",
    "_archive/h-series.md":
        "MicrosoftDocs/azure-docs/76222352f2d8ba1200867c78aa66d5245bc271ff/articles/virtual-machines/h-series.md",
}

# Source priority (higher wins when two tables disagree).
PRIO_SIZES = 3       # articles/virtual-machines/sizes/**
PRIO_CONSTRAINED = 2  # constrained-vcpu.md
PRIO_OTHER = 1        # benchmark score tables, archived retired-series pages

# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------

def _get(url: str, retries: int = 4) -> bytes:
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("unreachable")


def list_doc_paths() -> List[str]:
    """Every markdown file under articles/virtual-machines/ (one API call)."""
    tree = json.loads(_get(TREE_URL))
    if tree.get("truncated"):
        raise SystemExit("GitHub tree listing was truncated; cannot list all size pages")
    return sorted(e["path"] for e in tree["tree"]
                  if e["type"] == "blob" and e["path"].startswith(DOCS_ROOT)
                  and e["path"].endswith(".md"))


def download_docs(dest: Path) -> Dict[str, str]:
    """Download the docs into dest (mirroring repo paths); return {path: text}."""
    paths = list_doc_paths()

    def one(p: str) -> Tuple[str, str]:
        data = _get(RAW_URL + p)
        out = dest / p
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        return p, data.decode("utf-8", errors="replace")

    def archived(item: Tuple[str, str]) -> Tuple[str, str]:
        local, src = item
        data = _get("https://raw.githubusercontent.com/" + src)
        out = dest / local
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        return local, data.decode("utf-8", errors="replace")

    with ThreadPoolExecutor(8) as ex:
        docs = dict(ex.map(one, paths))
        docs.update(ex.map(archived, ARCHIVE_SOURCES.items()))
    return docs


def read_docs(root: Path) -> Dict[str, str]:
    """{repo-relative path: text} for a download cache (or a repo checkout)."""
    docs = {}
    for sub in (DOCS_ROOT, "_archive/"):
        for f in sorted((root / sub).rglob("*.md")):
            docs[f.relative_to(root).as_posix()] = f.read_text(encoding="utf-8", errors="replace")
    return docs

# ---------------------------------------------------------------------------
# Markdown helpers
# ---------------------------------------------------------------------------

_INCLUDE_RE = re.compile(r"\[!INCLUDE\s*\[[^\]]*\]\s*\(([^)]+)\)\s*\]", re.I)


def _resolve(base_path: str, rel: str) -> str:
    parts = base_path.split("/")[:-1]
    for seg in rel.split("#")[0].split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
        else:
            parts.append(seg)
    return "/".join(parts)


def expand_includes(path: str, docs: Dict[str, str], seen: Optional[set] = None) -> str:
    """Inline [!INCLUDE] directives (recursively); unknown includes are dropped."""
    seen = set(seen or ()) | {path}

    def sub(m: re.Match) -> str:
        target = _resolve(path, m.group(1).strip())
        if target in seen or target not in docs:
            return ""
        return "\n" + expand_includes(target, docs, seen) + "\n"

    return _INCLUDE_RE.sub(sub, docs.get(path, ""))


def _split_row(line: str) -> List[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def iter_tables(text: str) -> Iterable[Tuple[List[str], List[List[str]]]]:
    """Yield (header cells, data rows) for every pipe table in the text."""
    lines = text.splitlines()
    i = 0
    while i < len(lines) - 1:
        if "|" in lines[i] and _SEP_RE.match(lines[i + 1]):
            header = _split_row(lines[i])
            rows = []
            j = i + 2
            # A table runs until the first line that isn't a pipe row.
            while (j < len(lines) and "|" in lines[j]
                   and not lines[j].lstrip().startswith(("#", ">"))):
                if _SEP_RE.match(lines[j]):  # a second separator line ("| --- |") inside the table
                    j += 1
                    continue
                rows.append(_split_row(lines[j]))
                j += 1
            yield header, rows
            i = j
        else:
            i += 1


_TAG_RE = re.compile(r"<sup>.*?</sup>|<[^>]+>", re.I | re.S)
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def clean_cell(cell: str) -> str:
    s = _LINK_RE.sub(r"\1", cell)
    s = _TAG_RE.sub("", s)
    s = s.replace("**", "").replace("`", "").replace("\\", "")
    s = re.sub(r"[¹²³⁰-⁹*†‡]", "", s)
    return s.strip()


_NAME_RE = re.compile(r"^(Standard|Basic)_[A-Za-z0-9][A-Za-z0-9_-]*$", re.I)


def normalise_size_name(cell: str) -> Optional[str]:
    """'Standard_E32-**16**s_v5<sup>1</sup>' -> 'Standard_E32-16s_v5'; None if not a size."""
    s = cell.replace("&nbsp;", " ")
    if "\\" in s:  # 'A1\Basic_A1' (old Basic-tier tables: classic name \ ARM name)
        s = s.split("\\")[-1]
    s = clean_cell(s)
    s = re.sub(r"\s+", "", s)
    s = s.rstrip("_-")
    if not _NAME_RE.match(s):
        return None
    prefix, rest = s.split("_", 1)
    return prefix.capitalize() + "_" + rest


def parse_number(cell: str) -> Optional[float]:
    """'1,128' -> 1128, '0.5' -> 0.5, '1/6' -> 0.1667, '' / 'N/A' -> None."""
    s = clean_cell(cell).replace(",", "")
    m = re.search(r"(\d+)\s*/\s*(\d+)", s)
    if m and not re.search(r"\d\s*/\s*\d+\s*\d", s.replace(m.group(0), "", 1)):
        if int(m.group(2)):
            return float(Fraction(int(m.group(1)), int(m.group(2))))
    m = re.search(r"\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def _fraction_text(cell: str) -> Optional[str]:
    m = re.search(r"(\d+)\s*/\s*(\d+)", clean_cell(cell))
    return f"{m.group(1)}/{m.group(2)}" if m else None

# ---------------------------------------------------------------------------
# GPU model names
# ---------------------------------------------------------------------------

# (pattern on the doc's accelerator description or size name, canonical name, per-GPU GiB)
_GPU_MODELS: List[Tuple[re.Pattern, str, float]] = [
    (re.compile(r"Blackwell Ultra|GB300", re.I), "NVIDIA GB300", 288),
    (re.compile(r"RTX\s*PRO\s*6000|RTXPRO6000", re.I), "NVIDIA RTX PRO 6000 Blackwell", 96),
    (re.compile(r"\bGB200\b|_GB200_|Blackwell", re.I), "NVIDIA GB200", 192),
    (re.compile(r"H200", re.I), "NVIDIA H200", 141),
    (re.compile(r"H100", re.I), "NVIDIA H100", 80),
    (re.compile(r"A100", re.I), "NVIDIA A100", 80),
    (re.compile(r"\bA10\b|_A10_", re.I), "NVIDIA A10", 24),
    (re.compile(r"\bT4\b|_T4_", re.I), "NVIDIA T4", 16),
    (re.compile(r"V100", re.I), "NVIDIA V100", 16),
    (re.compile(r"P100", re.I), "NVIDIA P100", 16),
    (re.compile(r"P40", re.I), "NVIDIA P40", 24),
    (re.compile(r"K80", re.I), "NVIDIA K80", 12),
    (re.compile(r"M60", re.I), "NVIDIA M60", 8),
    (re.compile(r"MI300X", re.I), "AMD Instinct MI300X", 192),
    (re.compile(r"MI25", re.I), "AMD Instinct MI25", 16),
    (re.compile(r"V620", re.I), "AMD Radeon Pro V620", 32),
    (re.compile(r"V710", re.I), "AMD Radeon Pro V710", 28),
    (re.compile(r"U250", re.I), "AMD Alveo U250 FPGA", 64),
]

# Sizes whose page doesn't name the accelerator (or names it ambiguously).
# (pattern, model text, per-GPU GiB override or None)
_GPU_BY_SIZE: List[Tuple[re.Pattern, str, Optional[float]]] = [
    (re.compile(r"^Standard_ND\d+r?s_v2$"), "NVIDIA V100", 32),      # NDv2: 8x V100 32GB
    (re.compile(r"^Standard_ND\d+asr_v4$"), "NVIDIA A100", 40),      # ND A100 v4: 40GB parts
    (re.compile(r"^Standard_NC\d+r?s_v2$"), "NVIDIA P100", None),
    (re.compile(r"^Standard_NC\d+r?s_v3$"), "NVIDIA V100", None),
    (re.compile(r"^Standard_NC\d+r?$"), "NVIDIA K80", None),
    (re.compile(r"^Standard_ND\d+r?s$"), "NVIDIA P40", None),
    (re.compile(r"^Standard_NV\d+$"), "NVIDIA M60", None),
    (re.compile(r"^Standard_NV\d+s_v[23]$"), "NVIDIA M60", None),
    (re.compile(r"^Standard_NV\d+as_v4$"), "AMD Instinct MI25", None),
    (re.compile(r"^Standard_NP\d+s$"), "AMD Alveo U250 FPGA", None),
]


def canonical_gpu(text: str) -> Optional[Tuple[str, float]]:
    for pat, name, per_gpu in _GPU_MODELS:
        if pat.search(text or ""):
            return name, per_gpu
    return None


def gpu_model_for(size: str, page_desc: Optional[str]) -> Optional[Tuple[str, float]]:
    for pat, name, per_gpu in _GPU_BY_SIZE:
        if pat.match(size):
            model = canonical_gpu(name)
            return (model[0], per_gpu or model[1]) if model else None
    return canonical_gpu(size) or canonical_gpu(page_desc or "")


def page_accelerator_desc(text: str) -> Optional[str]:
    """The model text in a host-specs row like '| Accelerators | 1 - 4 GPUs | Nvidia PCIe A100 GPU (80GB) |'."""
    for header, rows in iter_tables(text):
        for row in rows:
            if row and clean_cell(row[0]).lower() in ("accelerators", "accelerator", "gpu", "gpus"):
                desc = " ".join(clean_cell(c) for c in row[1:])
                if desc and not re.fullmatch(r"(none|n/a|-|\s)*", desc, re.I):
                    return desc
    return None

# ---------------------------------------------------------------------------
# Table parsing
# ---------------------------------------------------------------------------

def _classify(header: List[str]) -> Dict[str, int]:
    """Map roles ('vcpu', 'mem', 'acc', 'accmem', 'base') to column indexes."""
    cols: Dict[str, int] = {}
    for i, h in enumerate(header):
        t = clean_cell(h).lower()
        if "accelerator" in t or "gpu" in t:
            if "memory" in t or "vram" in t or "mem" in t:
                cols.setdefault("accmem", i)
            elif "qty" in t or "count" in t or t in ("accelerators", "gpu", "gpus", "accelerator"):
                cols.setdefault("acc", i)
            continue
        if ("vcpu" in t or "cores" in t) and not any(x in t for x in ("disabled", "per ", "numa")):
            if "active" in t:
                cols["vcpu"] = i
            else:
                cols.setdefault("vcpu", i)
            continue
        if "memory" in t and not any(x in t for x in ("bandwidth", "epc", "cache", "l3", "per ")):
            cols.setdefault("mem", i)
            if "mib" in t:
                cols["mem_mib"] = 1
            if re.search(r"\btib\b|\btb\b", t):
                cols["mem_tib"] = 1
            continue
        if "base size" in t:
            cols["base"] = i
    return cols


def parse_tables(text: str, priority: int = PRIO_SIZES, page_gpu_desc: Optional[str] = None) -> List[dict]:
    """Return one entry per size row found: {name, vCPU?, memoryGiB?, acc?, accFraction?, accMem?, base?, prio}."""
    out = []
    for header, rows in iter_tables(text):
        if not rows:
            continue
        name_cols = [i for i in range(len(header))
                     if sum(1 for r in rows if i < len(r) and normalise_size_name(r[i])) >= max(1, (len(rows) + 1) // 2)]
        if len(name_cols) != 1:
            continue  # no size column, or a "current size -> target size" mapping table
        name_col = name_cols[0]
        cols = _classify(header)
        cols = {k: v for k, v in cols.items() if v != name_col or k in ("mem_mib", "mem_tib")}
        if not any(k in cols for k in ("vcpu", "mem", "acc", "accmem", "base")):
            continue
        for r in rows:
            if name_col >= len(r):
                continue
            name = normalise_size_name(r[name_col])
            if not name:
                continue
            e: dict = {"name": name, "prio": priority, "gpuDesc": page_gpu_desc}
            if "vcpu" in cols and cols["vcpu"] < len(r):
                v = parse_number(r[cols["vcpu"]])
                if v:
                    e["vCPU"] = int(v)
            if "mem" in cols and cols["mem"] < len(r):
                m = parse_number(r[cols["mem"]])
                if m:
                    if re.search(r"\d\s*MB\b", clean_cell(r[cols["mem"]])):
                        m = m / 1024  # '768 MB' in the old Basic-tier table
                    if cols.get("mem_mib"):
                        m = m / 1024
                    if cols.get("mem_tib"):
                        m = m * 1024
                    e["memoryGiB"] = m
            if "acc" in cols and cols["acc"] < len(r):
                a = parse_number(r[cols["acc"]])
                if a:
                    e["acc"] = a
                    if a < 1:
                        e["accFraction"] = _fraction_text(r[cols["acc"]])
            if "accmem" in cols and cols["accmem"] < len(r):
                am = parse_number(r[cols["accmem"]])
                if am:
                    e["accMem"] = am
            if "base" in cols and cols["base"] < len(r):
                b = normalise_size_name("Standard_" + re.sub(r"^Standard_", "", clean_cell(r[cols["base"]]), flags=re.I))
                if b:
                    e["base"] = b
            out.append(e)
    return out


def _priority_for(path: str) -> int:
    """0 = don't parse (retirement / modernization guides compare old vs new sizes)."""
    if path.startswith("_archive/"):
        return PRIO_OTHER
    rel = path[len(DOCS_ROOT):] if path.startswith(DOCS_ROOT) else path
    if rel.startswith("sizes/lifecycle/") or rel.startswith("sizes/retirement/"):
        return 0
    if rel.startswith("sizes/"):
        return PRIO_SIZES
    if rel == "constrained-vcpu.md":
        return PRIO_CONSTRAINED
    return PRIO_OTHER


def _is_include(path: str) -> bool:
    return "/includes/" in path


_CONSTRAINED_RE = re.compile(r"^(Standard_[A-Z]+)(\d+)-(\d+)(.*)$")


def constrained_base(name: str) -> Optional[Tuple[str, int]]:
    """'Standard_E32-8s_v5' -> ('Standard_E32s_v5', 8)."""
    m = _CONSTRAINED_RE.match(name)
    if not m:
        return None
    return f"{m.group(1)}{m.group(2)}{m.group(4)}", int(m.group(3))


def collect_entries(docs: Dict[str, str]) -> List[dict]:
    """Parse every page (with includes expanded) plus includes no page pulls in."""
    included: set = set()
    entries: List[dict] = []
    for path in docs:
        if _is_include(path):
            continue
        text = expand_includes(path, docs)
        for m in _INCLUDE_RE.finditer(docs[path]):
            included.add(_resolve(path, m.group(1).strip()))
        if "|" not in text or not _priority_for(path):
            continue
        entries.extend(parse_tables(text, _priority_for(path), page_accelerator_desc(text)))
    for path in docs:
        if _is_include(path) and path not in included and _priority_for(path):
            text = expand_includes(path, docs)
            entries.extend(parse_tables(text, _priority_for(path), page_accelerator_desc(text)))
    return entries


def build_specs(entries: List[dict]) -> Tuple[Dict[str, dict], List[str]]:
    """Merge table rows into {size: {vCPU, memoryGiB, gpu}}; return (specs, conflict notes)."""
    best: Dict[str, dict] = {}
    conflicts: List[str] = []

    def take(name: str, field: str, value, prio: int, extra: Optional[dict] = None):
        cur = best.setdefault(name, {})
        old = cur.get(field)
        if old is None or prio > old[1]:
            cur[field] = (value, prio, extra)
        elif prio == old[1] and old[0] != value:
            conflicts.append(f"{name}.{field}: {old[0]} vs {value} (kept first)")

    for e in entries:
        n, p = e["name"], e["prio"]
        if "vCPU" in e:
            take(n, "vCPU", e["vCPU"], p)
        if "memoryGiB" in e:
            take(n, "memoryGiB", e["memoryGiB"], p)
        if "acc" in e or "accMem" in e:
            take(n, "acc", (e.get("acc"), e.get("accMem")), p,
                 {"fraction": e.get("accFraction"), "desc": e.get("gpuDesc")})
        if "base" in e:
            take(n, "base", e["base"], p)
        if e.get("gpuDesc"):
            best.setdefault(n, {}).setdefault("gpuDesc", e["gpuDesc"])

    specs: Dict[str, dict] = {}

    def resolve(name: str, depth: int = 0) -> Optional[dict]:
        if name in specs:
            return specs[name]
        cur = best.get(name)
        cb = constrained_base(name)
        if cb and depth < 3:
            base = resolve(cb[0], depth + 1)
            if base is None and cur and "base" in cur:
                base = resolve(cur["base"][0], depth + 1)
            if base is not None:
                # Constrained-core: active vCPUs come from the name (the docs'
                # "Active vCPUs" column has typos), everything else from the base.
                specs[name] = {"vCPU": cb[1], "memoryGiB": base["memoryGiB"], "gpu": base["gpu"]}
                return specs[name]
        if not cur or "vCPU" not in cur or "memoryGiB" not in cur:
            return None
        gpu = None
        if "acc" in cur:
            (count, accmem), _, extra = cur["acc"]
            model = gpu_model_for(name, (extra or {}).get("desc") or cur.get("gpuDesc"))
            if count is None and model and accmem:
                count = max(1.0, round(accmem / model[1]))
            if count:
                mem = accmem
                if model and count > 1 and mem and abs(mem - model[1]) < 0.5:
                    mem = mem * count  # table lists per-GPU memory; we store the total
                if mem is None and model:
                    mem = model[1] * count
                gpu = {
                    "count": int(count) if float(count).is_integer() else round(count, 4),
                    "type": model[0] if model else "Unknown accelerator",
                    "memoryGiB": _num(mem) if mem else None,
                }
                if count < 1:
                    gpu["fraction"] = (extra or {}).get("fraction") or str(Fraction(count).limit_denominator(16))
        specs[name] = {"vCPU": cur["vCPU"][0], "memoryGiB": _num(cur["memoryGiB"][0]), "gpu": gpu}
        return specs[name]

    for name in sorted(best):
        resolve(name)
    return specs, conflicts


def _num(x: float):
    x = round(float(x), 4)
    return int(x) if x.is_integer() else x


def write_specs(specs: Dict[str, dict], path: Path = OUT_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({k: specs[k] for k in sorted(specs)}, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--docs", type=Path, help="parse an existing download/checkout instead of downloading")
    ap.add_argument("--cache", type=Path, help="where to save downloaded markdown (default: temp dir)")
    ap.add_argument("--out", type=Path, default=OUT_PATH)
    ap.add_argument("--min-sizes", type=int, default=800,
                    help="refuse to write if fewer sizes than this were parsed (docs layout changed?)")
    args = ap.parse_args(argv)

    if args.docs:
        docs = read_docs(args.docs)
    else:
        import tempfile
        cache = args.cache or Path(tempfile.mkdtemp(prefix="azure-docs-"))
        docs = download_docs(cache)
        print(f"downloaded {len(docs)} markdown files to {cache}")

    entries = collect_entries(docs)
    specs, conflicts = build_specs(entries)
    gpus = sum(1 for v in specs.values() if v["gpu"])
    print(f"parsed {len(entries)} table rows -> {len(specs)} sizes ({gpus} with accelerators)")
    for c in conflicts[:30]:
        print("  conflict:", c)
    if len(conflicts) > 30:
        print(f"  ... {len(conflicts) - 30} more conflicts")
    if len(specs) < args.min_sizes:
        print(f"refusing to write: only {len(specs)} sizes (< --min-sizes {args.min_sizes})", file=sys.stderr)
        return 1
    write_specs(specs, args.out)
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

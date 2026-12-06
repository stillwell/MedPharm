#!/usr/bin/env python3
# MedPharm ERP - Medical & Pharmaceutical Management System
# Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
# Author: Robert Andrew Stillwell
# Email: Andrew.Stillwell@enlightec.com
# License: GNU General Public License v3.0
#
# ─────────────────────────────────────────────────────────────────────────────
# Enrich the MedPharm `medications` table with prescribing information
# (indications, contraindications, side effects, drug interactions, warnings,
# dosage) from the NIH/NLM DailyMed Structured Product Labeling (SPL) corpus.
#
# Why this script exists separately from load_fda_data.py:
#   The FDA NDC Directory has names, codes, and forms — but not the clinical
#   knowledge fields (indications/side-effects/interactions). DailyMed has
#   those, but encoded in HL7 V3 SPL XML files — one file per drug label,
#   with section content tagged by LOINC codes. This script parses those
#   XML files (or fetches them on demand from NLM) and folds the extracted
#   plain-text into the existing Medication rows.
#
# Two operating modes:
#
#   fetch — given a list of NDCs (or a --top=N query against the local table),
#           call the DailyMed REST API to discover the SPL setid for each NDC
#           and pull the XML, rate-limited to be polite to NLM. Caches each
#           SPL to disk so re-runs are free.
#
#   parse — given a directory of SPL XML files (typically extracted from
#           one of the FDA bulk-release ZIPs), parse each and upsert.
#           No network use; suitable for air-gapped operators.
#
# Resumability: an `dailymed_ingest_log` table tracks SHA-256 + last-modified
# per setid so a crashed run picks up where it left off.
#
# Scale: the full release (every label DailyMed publishes) is a few dozen
# ZIP files, tens of gigabytes in all. Pick what to ingest:
#   - For a focused load (50–500 drugs in the local table):  fetch --top=500
#   - For every label:  bulk  (downloads each full-release ZIP listed on
#     the DailyMed "Download All Drug Labels" page, resumably, and
#     ingests it; `bulk --list` shows the files and sizes first)
#   - For files already downloaded:  parse --from-zip / --from-dir
#
# ─────────────────────────────────────────────────────────────────────────────

from __future__ import annotations

import argparse
import hashlib
import io
import os
import re
import sys
import time
import urllib.request
import urllib.error
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Optional

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from database.db_manager import DatabaseManager
from database.models import Medication
from database.paths import default_db_path
from database import downloads

def _ensure_lxml():
    """Import lxml.etree, auto-installing lxml into the active venv if missing.

    Refuses to auto-install into system Python (no venv detected) — that
    path needs sudo and would clutter system packages with project deps.
    Falls back to the original "install with: pip install lxml" guidance
    on any failure.
    """
    try:
        from lxml import etree as _etree
        return _etree
    except ImportError:
        pass

    in_venv = (
        getattr(sys, "real_prefix", None) is not None       # legacy virtualenv
        or sys.prefix != getattr(sys, "base_prefix", sys.prefix)  # PEP 405 venv
        or bool(os.environ.get("VIRTUAL_ENV"))
    )
    if not in_venv:
        print("ERROR: lxml is required and you appear to be running system "
              "Python.\n       Install lxml manually (do NOT run this script "
              "as root):\n         pip install lxml\n       Or activate a "
              "virtualenv first:\n         source venv/bin/activate && "
              "python3 database/load_dailymed_spl.py ...")
        sys.exit(2)

    import subprocess
    print("lxml is missing — auto-installing into the active venv "
          f"({sys.prefix}) via pip...")
    try:
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "--quiet", "lxml>=5.0.0"],
            timeout=300,
        )
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: 'pip install lxml' exited with rc={exc.returncode}. "
              f"Install manually:\n         pip install lxml")
        sys.exit(2)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR: pip is not available or timed out ({exc}). "
              f"Install lxml manually:\n         pip install lxml")
        sys.exit(2)

    import importlib
    importlib.invalidate_caches()
    try:
        from lxml import etree as _etree
        print("lxml installed; continuing.")
        return _etree
    except ImportError:
        print("ERROR: pip install reported success but the lxml import still "
              "fails. Inspect the venv at " + sys.prefix)
        sys.exit(2)


etree = _ensure_lxml()


SPL_NAMESPACE = "urn:hl7-org:v3"
NS = {"hl7": SPL_NAMESPACE}

# DailyMed REST API endpoints (no auth required for read).
DM_SEARCH_BY_NDC = "https://dailymed.nlm.nih.gov/dailymed/services/v2/spls.json"
DM_SPL_XML = "https://dailymed.nlm.nih.gov/dailymed/services/v2/spls/{setid}.xml"
DM_RATE_LIMIT_SECONDS = 1.0   # polite default; NLM doesn't publish a hard limit

# Full release: one or more ZIPs per label set, named
# dm_spl_release_<set>[_partN].zip. The page below lists the current ones;
# the number of parts changes as DailyMed grows, so they are read from the
# page at run time instead of being written down here.
DM_ALL_LABELS_PAGE = "https://dailymed.nlm.nih.gov/dailymed/spl-resources-all-drug-labels.cfm"
DM_FULL_RELEASE_SETS = ("human_rx", "human_otc", "homeopathic", "animal", "remainder")

# LOINC codes for the SPL sections we care about.
# Source: DailyMed SPL Implementation Guide.
LOINC_SECTIONS = {
    "34067-9": "indications",        # INDICATIONS & USAGE
    "34070-3": "contraindications",  # CONTRAINDICATIONS
    "34073-7": "drug_interactions",  # DRUG INTERACTIONS
    "34084-4": "adverse_reactions",  # ADVERSE REACTIONS
    "34068-7": "dosage",             # DOSAGE & ADMINISTRATION
    "34071-1": "warnings",           # WARNINGS
    "50742-6": "boxed_warning",      # BOXED WARNING — highest severity
    "43685-7": "warnings_precautions",
    "42229-5": "precautions",
}

CACHE_DIR_DEFAULT = _ROOT / "data" / "dailymed-cache"


# ── Ingest log table ──────────────────────────────────────────────────────────
# Created lazily so we don't add a SQLAlchemy model to models.py for what is
# really a side-table for the loader's resume bookkeeping. Plain SQL.

_INGEST_LOG_DDL = """
CREATE TABLE IF NOT EXISTS dailymed_ingest_log (
    setid       TEXT PRIMARY KEY,
    ndc_code    TEXT,
    sha256      TEXT NOT NULL,
    parsed_at   TEXT NOT NULL,
    sections    INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'ok'
)
"""


def _ensure_log_table(db: DatabaseManager) -> None:
    from sqlalchemy import text
    with db.engine.begin() as conn:
        conn.execute(text(_INGEST_LOG_DDL))


def _already_ingested(db: DatabaseManager, setid: str, sha: str) -> bool:
    from sqlalchemy import text
    with db.engine.begin() as conn:
        row = conn.execute(text(
            "SELECT sha256, status FROM dailymed_ingest_log WHERE setid=:s"
        ), {"s": setid}).first()
    # A label that matched no drug is tried again next time: the drug it
    # describes may only arrive with a later FDA load.
    return bool(row and row[0] == sha and row[1] == "ok")


def _record_ingest(db: DatabaseManager, setid: str, ndc: Optional[str],
                    sha: str, sections: int, status: str = "ok") -> None:
    from sqlalchemy import text
    with db.engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO dailymed_ingest_log (setid, ndc_code, sha256, parsed_at, sections, status) "
            "VALUES (:s, :n, :h, :t, :sec, :st) "
            "ON CONFLICT(setid) DO UPDATE SET "
            "ndc_code=excluded.ndc_code, sha256=excluded.sha256, "
            "parsed_at=excluded.parsed_at, sections=excluded.sections, "
            "status=excluded.status"
        ), {"s": setid, "n": ndc, "h": sha,
            "t": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "sec": sections, "st": status})


# ── HTTP helpers ──────────────────────────────────────────────────────────────

def _http_get(url: str, *, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": "MedPharm-ERP/1.7.6 (load_dailymed_spl.py; +https://github.com/stillwell/MedPharm)",
        "Accept": "application/xml, application/json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _ratelimit_sleep(last_call: dict, key: str = "default",
                      delay: float = DM_RATE_LIMIT_SECONDS) -> None:
    now = time.time()
    elapsed = now - last_call.get(key, 0.0)
    if elapsed < delay:
        time.sleep(delay - elapsed)
    last_call[key] = time.time()


def _ndc_variants(ndc: str) -> list[str]:
    """Return NDC formats DailyMed will accept.

    FDA registers labelers with 4-, 5-, or 6-digit codes. The FDA NDC
    Directory exports the "11-digit normalized" form (5-4-2 with leading
    zeros) — but DailyMed's search wants the labeler in its native
    registered form. So '00002-1152' from FDA is '0002-1152' to DailyMed.
    Try multiple variants so the lookup works regardless of how the NDC
    was registered.
    """
    parts = ndc.split("-")
    if len(parts) < 2:
        return [ndc]
    labeler, product = parts[0], parts[1]
    package = parts[2] if len(parts) > 2 else None
    variants = [labeler + "-" + product]
    # Strip one leading zero from a 5-digit labeler.
    if len(labeler) >= 5 and labeler.startswith("0"):
        variants.append(labeler[1:] + "-" + product)
        if labeler.startswith("00"):
            variants.append(labeler[2:] + "-" + product)
    # Pad a 4-digit labeler up to 5.
    if len(labeler) == 4:
        variants.append("0" + labeler + "-" + product)
    # Trim/pad product to 3 or 4 digits.
    if len(product) >= 4 and product.startswith("0"):
        variants.append(labeler + "-" + product[1:])
    if package and len(package) == 2 and package == "00":
        # The FDA loader synthesises -00 when only the product code is known.
        # Drop it for DailyMed lookups; it would be rejected.
        pass
    # Dedup, preserve order.
    seen = set()
    out = []
    for v in variants:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _spl_setid_for_ndc(ndc: str, last_call: dict) -> Optional[str]:
    """Look up the DailyMed setid for an NDC via the v2 search API.
    Returns None if no SPL is published for that NDC. Tries the NDC in
    several common format variants since FDA and DailyMed disagree on
    leading-zero conventions for the labeler."""
    import json as _json
    for variant in _ndc_variants(ndc):
        _ratelimit_sleep(last_call, key="search")
        url = f"{DM_SEARCH_BY_NDC}?ndc={variant}"
        try:
            data = _json.loads(_http_get(url))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                continue
            raise
        items = data.get("data") or []
        for item in items:
            setid = item.get("setid") or item.get("set_id")
            if setid:
                return setid
    return None


def _fetch_spl_xml(setid: str, cache_dir: Path, last_call: dict,
                    *, force: bool = False) -> Optional[bytes]:
    """Fetch the SPL XML for a given setid, with on-disk cache. Returns the
    raw bytes (or None on permanent error)."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{setid}.xml"
    if cached.exists() and cached.stat().st_size > 0 and not force:
        return cached.read_bytes()
    _ratelimit_sleep(last_call, key="spl")
    url = DM_SPL_XML.format(setid=setid)
    try:
        body = _http_get(url, timeout=120)
    except urllib.error.HTTPError as exc:
        print(f"  [spl] HTTP {exc.code} for setid {setid}; skipping")
        return None
    cached.write_bytes(body)
    return body


# ── SPL parsing ───────────────────────────────────────────────────────────────

_WS_RE = re.compile(r"\s+")


def _section_text(section_el) -> str:
    r"""Extract plain text from an SPL <section><text> tree.

    SPL bodies are nested HL7 paragraphs / lists / tables. We don't care
    about the exact markup — we just want readable text suitable for a UI
    label. Itertext gathers descendant text in document order; a single
    \s+→space normalize keeps it tractable.
    """
    text_el = section_el.find("hl7:text", NS)
    if text_el is None:
        return ""
    raw = "".join(text_el.itertext())
    return _WS_RE.sub(" ", raw).strip()


def _section_loinc(section_el) -> Optional[str]:
    code_el = section_el.find("hl7:code", NS)
    if code_el is None:
        return None
    return code_el.get("code")


def _extract_setid(root) -> Optional[str]:
    sid = root.find("hl7:setId", NS)
    return sid.get("root") if sid is not None else None


def _extract_ndcs(root) -> list[str]:
    """Walk the SPL product structure to find every NDC the label covers.

    SPL: <component><structuredBody><component><section><subject><manufacturedProduct>
         <manufacturedProduct><asEntityWithGeneric>... NDC codes appear as
         <code code="..." codeSystem="2.16.840.1.113883.6.69"/> (NDC OID).

    We are tolerant of structure variation across SPL versions — just
    iterate every <code> element and keep ones with the NDC codeSystem.
    """
    NDC_OID = "2.16.840.1.113883.6.69"
    ndcs = []
    for code in root.iter(f"{{{SPL_NAMESPACE}}}code"):
        if code.get("codeSystem") == NDC_OID:
            ndc = code.get("code")
            if ndc:
                ndcs.append(ndc)
    # De-dup, preserve order.
    seen = set()
    out = []
    for n in ndcs:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _normalize_ndc(raw: str) -> str:
    """Match the canonicalisation used by load_fda_data.py so the join works."""
    if not raw:
        return ""
    parts = raw.split("-")
    if len(parts) == 2:
        return f"{parts[0].zfill(5)}-{parts[1].zfill(4)}-00"
    if len(parts) == 3:
        return f"{parts[0].zfill(5)}-{parts[1].zfill(4)}-{parts[2].zfill(2)}"
    return raw


def parse_spl_xml(xml_bytes: bytes) -> dict:
    """Parse SPL XML and return a dict suitable for upsert.

    Returns:
        {
            "setid": str | None,
            "ndcs": [str],
            "sections": {logical_name: text}     # only the LOINC codes we map
        }
    """
    parser = etree.XMLParser(huge_tree=True, recover=True, resolve_entities=False)
    root = etree.fromstring(xml_bytes, parser=parser)
    sections = {}
    for sec in root.iter(f"{{{SPL_NAMESPACE}}}section"):
        loinc = _section_loinc(sec)
        if loinc and loinc in LOINC_SECTIONS:
            text = _section_text(sec)
            if text:
                logical = LOINC_SECTIONS[loinc]
                # Some labels split a section into multiple <section> elements
                # (e.g. multi-page warnings). Concatenate.
                if logical in sections:
                    sections[logical] += "\n\n" + text
                else:
                    sections[logical] = text
    return {
        "setid": _extract_setid(root),
        "ndcs": _extract_ndcs(root),
        "sections": sections,
    }


# Rows a label may overwrite: the bulk-loaded catalogue, never the
# hand-curated seed (data_source 'seed').
_ENRICHABLE_SOURCES = ("fda_ndc", "orange_book", "dsld")

# ── Apply parsed sections to the medications table ────────────────────────────

def _apply_to_medications(db: DatabaseManager, parsed: dict) -> int:
    """Update Medication rows that match any NDC in `parsed["ndcs"]`.

    Returns the number of rows updated.
    """
    sections = parsed.get("sections") or {}
    if not sections:
        return 0
    indications = sections.get("indications") or None
    contraindications = sections.get("contraindications") or None
    # Combine adverse_reactions + warnings + boxed_warning into side_effects so
    # the existing schema slot reflects everything safety-relevant on the label.
    side_effects_parts = []
    for key in ("boxed_warning", "warnings", "adverse_reactions"):
        if sections.get(key):
            side_effects_parts.append(sections[key])
    side_effects = "\n\n".join(side_effects_parts) or None
    description = sections.get("dosage") or None

    updated = 0
    canonical = [_normalize_ndc(n) for n in parsed.get("ndcs", []) if n]
    if not canonical:
        return 0
    with db.get_session() as session:
        # Match on the leading NDC segment (labeler-product) too, since the
        # FDA NDC loader stores 11-digit '-2' suffix and SPL NDCs are usually
        # 9-digit. We canonicalise both sides in _normalize_ndc, so a direct
        # in_(...) match works for the common case.
        # Only bulk-loaded rows are enriched. Hand-curated seed rows keep
        # their own text, the same rule load_fda_data.py follows.
        loaded = Medication.data_source.in_(_ENRICHABLE_SOURCES)
        rows = session.query(Medication).filter(
            Medication.ndc_code.in_(canonical), loaded
        ).all()
        if not rows:
            # Try prefix match on the labeler-product portion (first 10 chars).
            prefixes = sorted({n[:10] for n in canonical})
            for pfx in prefixes:
                like = pfx + "%"
                rows.extend(session.query(Medication).filter(
                    Medication.ndc_code.like(like), loaded
                ).all())
        for m in rows:
            if indications:
                m.indications = indications
            if contraindications:
                m.contraindications = contraindications
            if side_effects:
                m.side_effects = side_effects
            if description:
                m.description = description
            updated += 1
    return updated


# ── Source iterators ──────────────────────────────────────────────────────────

def _iter_xmls_from_dir(path: Path) -> Iterator[tuple[str, bytes]]:
    for f in sorted(path.rglob("*.xml")):
        yield (str(f), f.read_bytes())


def _iter_xmls_from_zip(path) -> Iterator[tuple[str, bytes]]:
    """Every SPL XML in a ZIP, including ZIPs inside it.

    DailyMed's full-release files hold one small ZIP per label (the XML
    plus its images), so the XML is one level down.
    """
    yield from _iter_xmls_in_zipfile(zipfile.ZipFile(path), str(path))


def _iter_xmls_in_zipfile(zf: zipfile.ZipFile, label: str,
                          depth: int = 0) -> Iterator[tuple[str, bytes]]:
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename.lower()
            if name.endswith(".xml"):
                with zf.open(info) as fh:
                    yield (f"{label}:{info.filename}", fh.read())
            elif name.endswith(".zip") and depth < 2:
                try:
                    inner = zipfile.ZipFile(io.BytesIO(zf.read(info)))
                except zipfile.BadZipFile:
                    print(f"  [zip] skipping unreadable {info.filename} in {label}")
                    continue
                yield from _iter_xmls_in_zipfile(
                    inner, f"{label}:{info.filename}", depth + 1)


def _iter_xmls_from_ndc_list(ndcs: Iterable[str], cache_dir: Path,
                              last_call: dict, force: bool = False
                              ) -> Iterator[tuple[str, bytes]]:
    for ndc in ndcs:
        ndc = ndc.strip()
        if not ndc:
            continue
        setid = _spl_setid_for_ndc(ndc, last_call)
        if not setid:
            print(f"  [fetch] no SPL for NDC {ndc}")
            continue
        body = _fetch_spl_xml(setid, cache_dir, last_call, force=force)
        if body:
            yield (f"<api:{setid}>", body)


def _top_n_ndcs(db: DatabaseManager, n: int) -> list[str]:
    """Pick N NDCs from the local medications table to enrich.

    Strategy: prefer rows that don't yet have indications / side_effects
    populated (so each enrichment pass adds new content) and that have
    a non-pseudo NDC (skip DSLD-tagged synthetic codes). Order by ID
    for determinism.
    """
    with db.get_session() as session:
        q = session.query(Medication.ndc_code).filter(
            Medication.is_active == True,
            Medication.ndc_code.isnot(None),
            ~Medication.ndc_code.startswith("DSLD-"),
            Medication.indications.is_(None),
        ).order_by(Medication.id).limit(n)
        return [r[0] for r in q.all() if r[0]]


# ── Full release (every label) ────────────────────────────────────────────────

_RELEASE_HREF = re.compile(r'href\s*=\s*["\']([^"\']*dm_spl_release_[a-z0-9_]+\.zip)["\']',
                           re.IGNORECASE)


def release_set(file_name: str) -> str:
    """'dm_spl_release_human_rx_part2.zip' -> 'human_rx'."""
    stem = Path(file_name).name.lower()
    stem = re.sub(r"\.zip$", "", stem)
    stem = re.sub(r"^dm_spl_release_", "", stem)
    return re.sub(r"_part\d+$", "", stem)


def find_full_release_files(page_html: str, page_url: str = DM_ALL_LABELS_PAGE
                            ) -> list[str]:
    """The full-release ZIP links on the DailyMed download page, in page
    order, without duplicates. Only https links on NLM's own servers are
    kept; the daily/weekly/monthly update files use other names and are
    left out (the full release already includes them)."""
    from urllib.parse import urljoin, urlparse
    found: list[str] = []
    for href in _RELEASE_HREF.findall(page_html):
        url = urljoin(page_url, href.strip())
        parts = urlparse(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or not (host == "nlm.nih.gov"
                                           or host.endswith(".nlm.nih.gov")):
            continue
        if url not in found:
            found.append(url)
    return found


def _get_page(url: str) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": downloads.USER_AGENT, "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", errors="replace")


def full_release_plan(sets: Iterable[str] = DM_FULL_RELEASE_SETS, *,
                      get_page=None) -> list[str]:
    """Full-release ZIP URLs for the chosen label sets."""
    wanted = {s.lower() for s in sets}
    html = (get_page or _get_page)(DM_ALL_LABELS_PAGE)
    urls = [u for u in find_full_release_files(html)
            if release_set(u.rsplit("/", 1)[-1]) in wanted]
    if not urls:
        raise downloads.DownloadError(
            f"no full-release files for {', '.join(sorted(wanted))} found on "
            f"{DM_ALL_LABELS_PAGE}; the page layout may have changed")
    return urls


def ingest_full_release(db: DatabaseManager, cache_dir: Path, *,
                        sets: Iterable[str] = DM_FULL_RELEASE_SETS,
                        refresh: bool = False, delete_zips: bool = False,
                        get_page=None, fetch=None) -> dict:
    """Download and ingest every full-release ZIP for `sets`.

    Safe to stop and run again: each ZIP downloads resumably, labels
    already applied are skipped through dailymed_ingest_log, and a ZIP
    that was ingested to the end gets a "<name>.done" marker so the next
    run passes over it without reading it again (even after
    --delete-zips removed it). --refresh fetches the current release and
    goes through it again.
    Returns totals plus a list of failures (empty when all went well).
    """
    fetch = fetch or downloads.fetch
    folder = Path(cache_dir) / "full-release"
    totals = {"files": 0, "seen": 0, "parsed": 0, "skipped": 0,
              "updated_rows": 0, "errors": 0, "failures": []}
    try:
        urls = full_release_plan(sets, get_page=get_page)
    except (downloads.DownloadError, urllib.error.URLError, OSError) as exc:
        totals["failures"].append(f"dailymed: could not read the file list ({exc})")
        return totals
    print(f"  [bulk] {len(urls)} full-release file(s) to process")
    for url in urls:
        name = url.rsplit("/", 1)[-1]
        dest = folder / name
        done = folder / (name + ".done")
        if done.exists() and not refresh:
            print(f"  [bulk] {name}: already ingested, skipping")
            totals["files"] += 1
            continue
        try:
            fetch(url, dest, refresh=refresh, label=name)
        except (downloads.DownloadError, urllib.error.URLError, OSError) as exc:
            totals["failures"].append(f"dailymed {name}: download failed ({exc})")
            continue
        try:
            stats = _run_ingest(db, _iter_xmls_from_zip(dest))
        except zipfile.BadZipFile as exc:
            dest.unlink(missing_ok=True)
            totals["failures"].append(
                f"dailymed {name}: damaged download, removed ({exc}); run again")
            continue
        for k in ("seen", "parsed", "skipped", "updated_rows", "errors"):
            totals[k] += stats[k]
        if stats["errors"]:
            totals["failures"].append(
                f"dailymed {name}: {stats['errors']} label(s) could not be parsed")
        done.write_text(datetime.now(timezone.utc).isoformat(timespec="seconds"))
        totals["files"] += 1
        if delete_zips:
            dest.unlink(missing_ok=True)
    return totals


def list_full_release(sets: Iterable[str] = DM_FULL_RELEASE_SETS, *,
                      get_page=None, size_of=None) -> int:
    """Print each full-release file with its size; returns the total bytes
    (sizes the server doesn't report count as 0)."""
    size_of = size_of or downloads.remote_size
    total = 0
    for url in full_release_plan(sets, get_page=get_page):
        n = size_of(url)
        total += n or 0
        print(f"  {downloads.human_size(n):>12}  {url}")
    print(f"  {downloads.human_size(total):>12}  in all")
    return total


# ── Driver ────────────────────────────────────────────────────────────────────

def _run_ingest(db: DatabaseManager, source_iter: Iterable[tuple[str, bytes]],
                 *, max_files: Optional[int] = None,
                 dry_run: bool = False, force: bool = False) -> dict:
    _ensure_log_table(db)
    n_seen = n_skipped = n_parsed = n_updated_rows = n_errors = 0
    started = time.time()
    for label, xml_bytes in source_iter:
        n_seen += 1
        sha = hashlib.sha256(xml_bytes).hexdigest()
        try:
            parsed = parse_spl_xml(xml_bytes)
        except Exception as exc:
            n_errors += 1
            print(f"  [parse-error] {label}: {exc}")
            continue
        setid = parsed.get("setid") or label
        if not force and _already_ingested(db, setid, sha):
            n_skipped += 1
        else:
            if dry_run:
                pass   # parsed but not written
            else:
                rows = _apply_to_medications(db, parsed)
                _record_ingest(db, setid, (parsed["ndcs"] or [None])[0],
                               sha, len(parsed.get("sections") or {}),
                               status="ok" if rows else "no-match")
                n_updated_rows += rows
            n_parsed += 1
        if n_seen % 50 == 0:
            elapsed = max(time.time() - started, 0.001)
            print(f"  [ingest] seen={n_seen} parsed={n_parsed} skipped={n_skipped} "
                  f"updated_rows={n_updated_rows} err={n_errors} "
                  f"rate={n_seen/elapsed:.1f} files/s")
        if max_files is not None and n_seen >= max_files:
            break
    elapsed = max(time.time() - started, 0.001)
    print(f"  [ingest] DONE seen={n_seen} parsed={n_parsed} skipped={n_skipped} "
          f"updated_rows={n_updated_rows} err={n_errors} "
          f"in {elapsed:.1f}s ({n_seen/elapsed:.1f} files/s)")
    return {
        "seen": n_seen, "parsed": n_parsed, "skipped": n_skipped,
        "updated_rows": n_updated_rows, "errors": n_errors,
    }


# ── CLI ───────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Enrich the medications table with DailyMed SPL data.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("mode", choices=["fetch", "parse", "bulk", "show"],
                   help="fetch (use NLM REST API), parse (local files), "
                        "bulk (download and ingest every label), "
                        "show (report ingest log)")
    src = p.add_argument_group("source selection (one of)")
    src.add_argument("--ndc", action="append", default=[],
                     help="(fetch) one NDC; repeatable")
    src.add_argument("--ndc-list", type=Path,
                     help="(fetch) file with one NDC per line")
    src.add_argument("--top", type=int, default=None,
                     help="(fetch) ingest top N NDCs from the local table that "
                          "lack indications. Useful for incremental enrichment.")
    src.add_argument("--from-dir", type=Path,
                     help="(parse) directory of *.xml SPL files")
    src.add_argument("--from-zip", type=Path,
                     help="(parse) ZIP file containing SPL *.xml entries")

    bulk = p.add_argument_group("bulk")
    bulk.add_argument("--sets", default=",".join(DM_FULL_RELEASE_SETS),
                      help="(bulk) label sets, comma-separated "
                           f"(default: all of {','.join(DM_FULL_RELEASE_SETS)})")
    bulk.add_argument("--list", action="store_true",
                      help="(bulk) list the files and their sizes, download nothing")
    bulk.add_argument("--delete-zips", action="store_true",
                      help="(bulk) delete each ZIP once it has been ingested")
    bulk.add_argument("--refresh", action="store_true",
                      help="(bulk) fetch the current release again and re-read it")

    p.add_argument("--db-path", default=None,
                   help="SQLite DB path (default: the one the apps use, "
                        "see database/paths.py)")
    p.add_argument("--database-url", default=None,
                   help="Full SQLAlchemy URL (e.g. postgresql+psycopg://...); "
                        "overrides --db-path / MEDPHARM_DB_PATH. "
                        "Defaults to $MEDPHARM_DATABASE_URL.")
    p.add_argument("--cache-dir", default=str(CACHE_DIR_DEFAULT),
                   help=f"SPL download cache (default: {CACHE_DIR_DEFAULT})")
    p.add_argument("--max-files", type=int, default=None,
                   help="Cap files processed (testing)")
    p.add_argument("--dry-run", action="store_true",
                   help="Parse and report, do not update the medications table")
    p.add_argument("--force", action="store_true",
                   help="Re-ingest even when sha256 in dailymed_ingest_log matches")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    # Same database the apps open; see load_fda_data.main for why.
    db_path = args.db_path or default_db_path()
    database_url = args.database_url or os.environ.get("MEDPHARM_DATABASE_URL")
    cache_dir = Path(args.cache_dir)
    db = DatabaseManager(db_path=db_path, database_url=database_url)
    db.init_db()

    print(f"DB:     {db.safe_target}")
    print(f"Cache:  {cache_dir}")
    print(f"Mode:   {args.mode}{' (DRY RUN)' if args.dry_run else ''}")

    if args.mode == "show":
        from sqlalchemy import text
        _ensure_log_table(db)
        with db.engine.begin() as conn:
            n = conn.execute(text("SELECT COUNT(*) FROM dailymed_ingest_log")).scalar()
            print(f"\ndailymed_ingest_log: {n} rows")
            for row in conn.execute(text(
                "SELECT setid, ndc_code, sections, status, parsed_at "
                "FROM dailymed_ingest_log ORDER BY parsed_at DESC LIMIT 20"
            )):
                print(f"  {row[4]} | {row[3]:5s} | {row[2]:2d} sec | ndc={row[1] or '-'} | {row[0]}")
        return 0

    last_call: dict = {}
    if args.mode == "fetch":
        ndcs = list(args.ndc)
        if args.ndc_list:
            ndcs.extend(args.ndc_list.read_text().splitlines())
        if args.top is not None:
            top_ndcs = _top_n_ndcs(db, args.top)
            print(f"  [top] selected {len(top_ndcs)} NDCs from local table")
            ndcs.extend(top_ndcs)
        ndcs = [n.strip() for n in ndcs if n.strip()]
        if not ndcs:
            print("ERROR: fetch mode requires --ndc / --ndc-list / --top")
            return 2
        print(f"  [fetch] queueing {len(ndcs)} NDC(s); rate-limit "
              f"{DM_RATE_LIMIT_SECONDS}s/req")
        source = _iter_xmls_from_ndc_list(ndcs, cache_dir, last_call,
                                            force=args.force)
        _run_ingest(db, source, max_files=args.max_files,
                    dry_run=args.dry_run, force=args.force)
    elif args.mode == "bulk":
        sets = [x.strip() for x in args.sets.split(",") if x.strip()]
        if args.list:
            try:
                list_full_release(sets)
            except (downloads.DownloadError, urllib.error.URLError, OSError) as exc:
                print(f"  [FAIL] could not read the file list: {exc}")
                return 1
            return 0
        totals = ingest_full_release(db, cache_dir, sets=sets,
                                     refresh=args.refresh,
                                     delete_zips=args.delete_zips)
        for f in totals["failures"]:
            print(f"  [FAIL] {f}")
        return 1 if totals["failures"] else 0
    elif args.mode == "parse":
        if args.from_dir:
            source = _iter_xmls_from_dir(args.from_dir)
        elif args.from_zip:
            source = _iter_xmls_from_zip(args.from_zip)
        else:
            print("ERROR: parse mode requires --from-dir or --from-zip")
            return 2
        _run_ingest(db, source, max_files=args.max_files,
                    dry_run=args.dry_run, force=args.force)
    return 0


if __name__ == "__main__":
    sys.exit(main())

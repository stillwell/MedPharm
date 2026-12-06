# MedPharm ERP - Medical & Pharmaceutical Management System
# Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
# Author: Robert Andrew Stillwell
# Email: Andrew.Stillwell@enlightec.com
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
MedPharm ERP - one install path for every seed and loader.

Installs MedPharm's data sets into ONE database, in a fixed order, and
then checks the result:

  1. base seed        database/seed_data.py      staff, patients, 55 drugs,
                                                 interaction rules, billing
  2. reference data   database/seed_expanded.py  symptoms, conditions,
                                                 extra drugs
  3. demo layer       database/seed_demo.py      NPIs, today's appointments,
                                                 insurance claims
  4. FDA / NIH        database/load_fda_data.py  (optional) FDA NDC Directory,
                                                 FDA Orange Book, NIH DSLD
                                                 supplements
  5. DailyMed labels  database/load_dailymed_spl.py
                                                 (optional) label text for
                                                 the bulk-loaded drugs
  6. verify           checks the database is consistent (below)

Every step is idempotent: running the whole thing again adds nothing and
changes nothing that is already there. --full (FDA NDC Directory, FDA
Orange Book, every NIH DSLD label and every DailyMed label) is tens of gigabytes; if it is
stopped or a download breaks, run the same command again and it picks up
where it left off. The launchers (desktop, portal,
API, Docker) call :func:`install_all` on start-up, so whichever entry
point runs first, the database ends up with the same data.

The target database is the one the apps open (database/paths.py):
MEDPHARM_DATABASE_URL when set, else MEDPHARM_DB_PATH, else the default
SQLite file. Pass --db or --database-url to pick another.

CLI::

    python -m database.install_seeds --full --show-sizes  # what --full downloads
    python -m database.install_seeds --full             # every source, in full
    python -m database.install_seeds                    # steps 1-3 + verify
    python -m database.install_seeds --no-demo          # skip the demo layer
    python -m database.install_seeds --fda ndc          # + FDA NDC Directory
    python -m database.install_seeds --fda all --max-rows 5000
    python -m database.install_seeds --dailymed-dir ~/spl-xml
    python -m database.install_seeds --dailymed-all --dailymed-sets human_rx
    python -m database.install_seeds --verify-only      # just check

Exit status: 0 when every requested step ran and verify found no errors
(warnings are printed but do not fail), 1 otherwise.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# Allow both ``python -m database.install_seeds`` and running the file.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import func, inspect, or_, and_
from sqlalchemy.orm import aliased

from database.db_manager import DatabaseManager
from database.models import (
    Base, User, UserRole, Patient, Medication, MedicationInteraction,
    Symptom, Condition, PrescriptionItem, Invoice, InsuranceClaim,
    Appointment, OrangeBookProduct, OrangeBookPatent, OrangeBookExclusivity,
)


# Where each kind of medications row comes from (Medication.data_source).
KNOWN_SOURCES = {"seed", "fda_ndc", "orange_book", "dsld"}
_FDA_NDC_RE = re.compile(r"^\d{5}-\d{4}-\d{2}$")


# ── install ────────────────────────────────────────────────────────────────

def install_all(dm: DatabaseManager, *, demo: bool = True,
                quiet: bool = False) -> dict:
    """Install the built-in data sets (base, reference, demo) into ``dm``.

    Safe to call on every launch: each step only fills what is missing.
    Errors in the base or reference seed propagate (the database would be
    unusable without them); the demo layer reports its own failures and
    never stops start-up.
    """
    from database.seed_data import seed_database
    from database.seed_expanded import seed_expanded_data
    from database.seed_demo import seed_demo_data

    dm.init_db()
    result: dict = {}

    was_empty = dm.is_database_empty()
    seed_database(dm)
    result["base"] = "seeded" if was_empty else "present"

    with dm.get_session() as s:
        had_reference = (s.query(Symptom).count() > 0
                         and s.query(Condition).count() > 0)
    seed_expanded_data(dm)
    result["reference"] = "present" if had_reference else "seeded"

    if demo:
        result["demo"] = seed_demo_data(dm, quiet=quiet)
    return result


def _load_fda(dm: DatabaseManager, sources: list[str], cache_dir: Path,
              max_rows: Optional[int], refresh: bool) -> list[str]:
    """Run the FDA/NIH loaders. Returns a list of failures (empty = ok)."""
    from database import load_fda_data as fda

    args = argparse.Namespace(refresh=refresh, max_rows=max_rows,
                              dry_run=False)
    commands = {"ndc": fda.cmd_ndc, "orange-book": fda.cmd_orange_book,
                "dsld": fda.cmd_dsld}
    wanted = (list(commands) if "all" in sources
              else [name for name in commands if name in sources])
    failures = []
    for name in wanted:
        try:
            stats = commands[name](args, dm, cache_dir)
            if getattr(stats, "errors", 0):
                failures.append(f"{name}: {stats.errors} row(s) could not be saved")
        except fda._DownloadError as exc:
            failures.append(f"{name}: download failed ({exc})")
        except Exception as exc:  # keep going; report at the end
            failures.append(f"{name}: {exc}")
    return failures


def _load_dailymed(dm: DatabaseManager, *, from_dir: Optional[Path],
                   from_zip: Optional[Path], top: Optional[int],
                   cache_dir: Path, full_sets: Optional[list[str]] = None,
                   refresh: bool = False, delete_zips: bool = False) -> list[str]:
    """Enrich bulk-loaded drugs with DailyMed label text. `full_sets`
    downloads and ingests DailyMed's whole release for those label sets."""
    # Imported only when asked for: the module needs lxml.
    from database import load_dailymed_spl as dmd

    failures = []
    if full_sets:
        totals = dmd.ingest_full_release(dm, cache_dir, sets=full_sets,
                                         refresh=refresh, delete_zips=delete_zips)
        failures += totals["failures"]
    sources = []
    if from_dir:
        sources.append(dmd._iter_xmls_from_dir(from_dir))
    if from_zip:
        sources.append(dmd._iter_xmls_from_zip(from_zip))
    if top:
        ndcs = dmd._top_n_ndcs(dm, top)
        sources.append(dmd._iter_xmls_from_ndc_list(ndcs, cache_dir, {}))
    for src in sources:
        try:
            stats = dmd._run_ingest(dm, src)
            if stats.get("errors"):
                failures.append(f"dailymed: {stats['errors']} label(s) could not be parsed")
        except Exception as exc:
            failures.append(f"dailymed: {exc}")
    return failures


# ── verify ─────────────────────────────────────────────────────────────────

@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    level: str = "error"      # "error" fails verify; "warning" only reports


@dataclass
class VerifyReport:
    target: str
    checks: list[Check] = field(default_factory=list)

    @property
    def errors(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.level == "error"]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.level == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def add(self, name: str, ok: bool, detail: str = "",
            level: str = "error") -> None:
        self.checks.append(Check(name, bool(ok), detail, level))

    def render(self) -> str:
        lines = [f"Verify: {self.target}"]
        for c in self.checks:
            mark = "ok  " if c.ok else ("FAIL" if c.level == "error" else "WARN")
            lines.append(f"  [{mark}] {c.name}" + (f": {c.detail}" if c.detail else ""))
        lines.append(f"  {len(self.errors)} error(s), {len(self.warnings)} warning(s)")
        return "\n".join(lines)


def _split_sqlite_files(dm: DatabaseManager) -> list[str]:
    """Both default SQLite files present means two half-installed systems."""
    if os.environ.get("MEDPHARM_DATABASE_URL") or os.environ.get("MEDPHARM_DB_PATH"):
        return []
    from database.paths import DEFAULT_DB_PATH, LEGACY_DB_PATH
    present = [p for p in (LEGACY_DB_PATH, DEFAULT_DB_PATH) if os.path.exists(p)]
    return present if len(present) > 1 else []


def verify(dm: DatabaseManager) -> VerifyReport:
    """Check that the installed data forms one consistent system."""
    report = VerifyReport(target=dm.safe_target)

    have = set(inspect(dm.engine).get_table_names())
    missing = sorted(set(Base.metadata.tables) - have)
    report.add("schema", not missing,
               f"missing tables: {', '.join(missing)}" if missing
               else f"{len(Base.metadata.tables)} tables")
    if missing:
        return report

    split = _split_sqlite_files(dm)
    report.add("one database", not split,
               ("both " + " and ".join(split) + " exist; the apps use only "
                "the first. Set MEDPHARM_DB_PATH to choose one") if split
               else "", level="warning")

    with dm.get_session() as s:
        # Staff logins
        users = s.query(func.count(User.id)).scalar()
        admins = s.query(func.count(User.id)).filter(User.role == UserRole.ADMIN).scalar()
        report.add("staff accounts", users > 0 and admins > 0,
                   f"{users} users, {admins} admin(s)")

        # Medication catalogue
        meds = s.query(func.count(Medication.id)).scalar()
        report.add("medications", meds > 0, f"{meds} rows")
        by_source = dict(s.query(Medication.data_source, func.count(Medication.id))
                         .group_by(Medication.data_source).all())
        unknown = {k: v for k, v in by_source.items() if (k or "seed") not in KNOWN_SOURCES}
        report.add("medication sources", not unknown,
                   ", ".join(f"{k or 'seed'}={v}" for k, v in sorted(
                       by_source.items(), key=lambda kv: str(kv[0])))
                   + (f"; unknown: {unknown}" if unknown else ""),
                   level="warning")
        blank = s.query(func.count(Medication.id)).filter(or_(
            Medication.brand_name.is_(None), Medication.brand_name == "",
            Medication.generic_name.is_(None), Medication.generic_name == "",
        )).scalar()
        report.add("medication names", blank == 0,
                   f"{blank} row(s) with no brand or generic name" if blank else "")

        bad_ndc = []
        for (ndc,) in (s.query(Medication.ndc_code)
                       .filter(Medication.data_source == "fda_ndc")
                       .yield_per(5000)):
            if not ndc or not _FDA_NDC_RE.match(ndc):
                bad_ndc.append(ndc)
        report.add("FDA NDC format", not bad_ndc,
                   (f"{len(bad_ndc)} FDA row(s) not in 5-4-2 form, e.g. "
                    f"{bad_ndc[:3]}") if bad_ndc else "", level="warning")

        # Hand-curated drugs listed twice. Interaction warnings hang off one
        # row, so the other copy would never warn.
        groups = defaultdict(list)
        for mid, brand, strength in (s.query(Medication.id, Medication.brand_name,
                                             Medication.strength)
                                     .filter(or_(Medication.data_source == "seed",
                                                 Medication.data_source.is_(None)))):
            key = ((brand or "").strip().lower(), (strength or "").replace(" ", "").lower())
            groups[key].append(mid)
        dupes = {k: v for k, v in groups.items() if len(v) > 1}
        report.add("curated drugs listed once", not dupes,
                   ("listed twice: " + ", ".join(
                       f"{b} {st}".strip() for b, st in sorted(dupes)))
                   if dupes else "", level="warning")

        # Interaction rules
        inter = s.query(func.count(MedicationInteraction.id)).scalar()
        report.add("interaction rules", inter > 0, f"{inter} rows")
        self_pairs = s.query(func.count(MedicationInteraction.id)).filter(
            MedicationInteraction.medication_a_id == MedicationInteraction.medication_b_id
        ).scalar()
        report.add("no self-interactions", self_pairs == 0,
                   f"{self_pairs} row(s)" if self_pairs else "")
        ma, mb = aliased(Medication), aliased(Medication)
        dangling = (s.query(func.count(MedicationInteraction.id))
                    .outerjoin(ma, ma.id == MedicationInteraction.medication_a_id)
                    .outerjoin(mb, mb.id == MedicationInteraction.medication_b_id)
                    .filter(or_(ma.id.is_(None), mb.id.is_(None))).scalar())
        report.add("interactions point at real drugs", dangling == 0,
                   f"{dangling} row(s)" if dangling else "")
        rev = aliased(MedicationInteraction)
        mirrored = (s.query(func.count(MedicationInteraction.id))
                    .join(rev, and_(
                        rev.medication_a_id == MedicationInteraction.medication_b_id,
                        rev.medication_b_id == MedicationInteraction.medication_a_id))
                    .filter(MedicationInteraction.medication_a_id
                            < MedicationInteraction.medication_b_id).scalar())
        report.add("interaction pairs listed once", mirrored == 0,
                   f"{mirrored} pair(s) stored both ways" if mirrored else "",
                   level="warning")

        # Reference catalogue
        symptoms = s.query(func.count(Symptom.id)).scalar()
        conditions = s.query(func.count(Condition.id)).scalar()
        report.add("symptoms and conditions", symptoms > 0 and conditions > 0,
                   f"{symptoms} symptoms, {conditions} conditions")

        # Links between data sets
        orphan_items = (s.query(func.count(PrescriptionItem.id))
                        .outerjoin(Medication, Medication.id == PrescriptionItem.medication_id)
                        .filter(Medication.id.is_(None)).scalar())
        report.add("prescriptions point at real drugs", orphan_items == 0,
                   f"{orphan_items} item(s)" if orphan_items else "")
        orphan_claims = (s.query(func.count(InsuranceClaim.id))
                         .outerjoin(Invoice, Invoice.id == InsuranceClaim.invoice_id)
                         .filter(Invoice.id.is_(None)).scalar())
        report.add("claims point at real invoices", orphan_claims == 0,
                   f"{orphan_claims} claim(s)" if orphan_claims else "")
        orphan_appts = (s.query(func.count(Appointment.id))
                        .outerjoin(Patient, Patient.id == Appointment.patient_id)
                        .filter(Patient.id.is_(None)).scalar())
        report.add("appointments point at real patients", orphan_appts == 0,
                   f"{orphan_appts} appointment(s)" if orphan_appts else "")

        # FDA Orange Book (only once it has been loaded)
        ob_products = s.query(func.count(OrangeBookProduct.id)).scalar()
        if ob_products:
            orphans = 0
            for model in (OrangeBookPatent, OrangeBookExclusivity):
                orphans += (s.query(func.count(model.id))
                            .outerjoin(OrangeBookProduct, and_(
                                OrangeBookProduct.appl_type == model.appl_type,
                                OrangeBookProduct.appl_no == model.appl_no,
                                OrangeBookProduct.product_no == model.product_no))
                            .filter(OrangeBookProduct.id.is_(None)).scalar())
            report.add("Orange Book patents and exclusivity point at real products",
                       orphans == 0,
                       f"{orphans} row(s) name a product the Orange Book doesn't list"
                       if orphans else f"{ob_products} products", level="warning")
            fda_rows = (s.query(func.count(Medication.id))
                        .filter(Medication.data_source == "fda_ndc").scalar())
            linked = (s.query(func.count(Medication.id))
                      .filter(Medication.application_number.in_(
                          s.query(OrangeBookProduct.application_number)))
                      .scalar())
            report.add("Orange Book linked to drugs", linked > 0 or not fda_rows,
                       f"{linked} drug(s) linked by application number" if linked
                       else ("no FDA drug carries an application number yet; "
                             "run --fda ndc again to fill them in" if fda_rows
                             else "no FDA NDC drugs loaded to link to"),
                       level="warning")
    return report


# ── CLI ────────────────────────────────────────────────────────────────────

def _open(db_arg: Optional[str], url_arg: Optional[str]) -> DatabaseManager:
    """Same precedence as every other entry point: --database-url, then
    $MEDPHARM_DATABASE_URL, then the SQLite file (--db or the apps' default)."""
    from database.paths import default_db_path
    return DatabaseManager(db_path=db_arg or default_db_path(), database_url=url_arg)


_DAILYMED_SETS = ("human_rx", "human_otc", "homeopathic", "animal", "remainder")
_DAILYMED_CACHE = Path(__file__).resolve().parent.parent / "data" / "dailymed-cache"


def _show_sizes(fda_sources: list[str], dailymed_sets: list[str]) -> int:
    """Print what the requested downloads weigh, download nothing."""
    from database import downloads, load_fda_data as fda
    total = 0
    unknown = False
    print("Downloads:")
    wanted = {"ndc", "orange-book", "dsld"} if "all" in fda_sources else set(fda_sources)
    for name, url in (("ndc", fda.NDC_URL), ("orange-book", fda.ORANGE_BOOK_URL)):
        if name in wanted:
            n = downloads.remote_size(url)
            total += n or 0
            unknown |= n is None
            print(f"  {downloads.human_size(n):>12}  {url}")
    if "dsld" in wanted:
        try:
            count = (fda._dsld_get_page(0, 1, retries=1).get("stats") or {}).get("count")
        except fda._DownloadError as exc:
            count = None
            print(f"  {'':>12}  NIH DSLD: could not reach the API ({exc})")
        if count:
            print(f"  {'':>12}  NIH DSLD: {count} labels through the API, "
                  f"about {count // 100 + 1} requests (no single file)")
    if dailymed_sets:
        from database import load_dailymed_spl as dmd
        try:
            total += dmd.list_full_release(dailymed_sets)
        except (downloads.DownloadError, OSError) as exc:
            unknown = True
            print(f"  DailyMed: could not read the file list ({exc})")
    if unknown:
        print(f"  at least {downloads.human_size(total)} of files; some sizes "
              f"could not be read")
    else:
        print(f"  {downloads.human_size(total):>12}  of files in all")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    from database.load_fda_data import CACHE_DIR_DEFAULT as FDA_CACHE

    p = argparse.ArgumentParser(
        prog="python -m database.install_seeds",
        description="Install every MedPharm seed into one database, then verify it.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--db", metavar="PATH",
                   help="SQLite file to install into (default: the one the apps "
                        "use; ignored when a database URL is set)")
    p.add_argument("--database-url", metavar="URL",
                   help="SQLAlchemy URL (default: $MEDPHARM_DATABASE_URL)")
    p.add_argument("--no-demo", action="store_true",
                   help="skip the demo layer (today's appointments, claims)")
    p.add_argument("--fda", action="append", choices=["ndc", "orange-book", "dsld", "all"],
                   default=[],
                   help="also load the FDA NDC Directory, FDA Orange Book or "
                        "NIH DSLD (downloads; repeatable; all = every one)")
    p.add_argument("--fda-cache-dir", type=Path, default=FDA_CACHE,
                   help=f"download cache for --fda (default: {FDA_CACHE})")
    p.add_argument("--refresh", action="store_true",
                   help="re-download FDA files even when cached")
    p.add_argument("--max-rows", type=int, default=None,
                   help="cap rows per FDA/NIH source (for testing)")
    p.add_argument("--dailymed-dir", type=Path, help="folder of DailyMed SPL XML files")
    p.add_argument("--dailymed-zip", type=Path, help="DailyMed SPL bulk zip")
    p.add_argument("--dailymed-top", type=int, metavar="N",
                   help="fetch DailyMed labels for N bulk-loaded drugs (network)")
    p.add_argument("--dailymed-all", action="store_true",
                   help="download and ingest every DailyMed label (the full "
                        "release, tens of GB; resumable)")
    p.add_argument("--dailymed-sets", default=",".join(_DAILYMED_SETS),
                   help="label sets for --dailymed-all, comma-separated "
                        f"(default: {','.join(_DAILYMED_SETS)})")
    p.add_argument("--dailymed-delete-zips", action="store_true",
                   help="delete each DailyMed ZIP once ingested, to save disk")
    p.add_argument("--dailymed-cache-dir", type=Path, default=_DAILYMED_CACHE,
                   help=f"download cache for DailyMed (default: {_DAILYMED_CACHE})")
    p.add_argument("--full", action="store_true",
                   help="every source in full: same as --fda all --dailymed-all")
    p.add_argument("--show-sizes", action="store_true",
                   help="print the size of the requested downloads and stop")
    p.add_argument("--verify-only", action="store_true", help="only run the checks")
    p.add_argument("-q", "--quiet", action="store_true", help="less output")
    args = p.parse_args(argv)
    if args.full:
        args.fda = ["all"]
        args.dailymed_all = True
    dailymed_sets = ([x.strip() for x in args.dailymed_sets.split(",") if x.strip()]
                     if args.dailymed_all else [])
    unknown = sorted(set(dailymed_sets) - set(_DAILYMED_SETS))
    if unknown:
        p.error(f"unknown DailyMed set(s): {', '.join(unknown)}")
    if args.show_sizes:
        return _show_sizes(args.fda, dailymed_sets)

    dm = _open(args.db, args.database_url)
    print(f"Database: {dm.safe_target}")
    failures: list[str] = []

    if args.verify_only:
        # Look, don't touch: init_db() would create missing tables and
        # make a broken database pass the schema check.
        url = dm._resolve_database_url()
        if (url.get_backend_name() == "sqlite" and url.database
                and url.database != ":memory:" and not os.path.exists(url.database)):
            print(f"  [FAIL] no database at {url.database}")
            return 1
        dm.connect()
    else:
        install_all(dm, demo=not args.no_demo, quiet=args.quiet)
        if args.fda:
            failures += _load_fda(dm, args.fda, args.fda_cache_dir,
                                  args.max_rows, args.refresh)
        if (args.dailymed_dir or args.dailymed_zip or args.dailymed_top
                or dailymed_sets):
            failures += _load_dailymed(
                dm, from_dir=args.dailymed_dir, from_zip=args.dailymed_zip,
                top=args.dailymed_top, cache_dir=args.dailymed_cache_dir,
                full_sets=dailymed_sets, refresh=args.refresh,
                delete_zips=args.dailymed_delete_zips)

    report = verify(dm)
    print(report.render())
    for f in failures:
        print(f"  [FAIL] {f}")
    return 0 if report.ok and not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())

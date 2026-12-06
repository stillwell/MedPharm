"""One install path for every MedPharm seed and loader.

Run from the repo root with:  pytest -q tests/seeds
"""
import argparse
import os

import pytest
from sqlalchemy import func, select

from tests.seeds.conftest import make_ndc_zip, spl_xml


def _counts(dm):
    """Row count of every table, for before/after comparisons."""
    from database.models import Base
    with dm.engine.connect() as conn:
        return {t.name: conn.execute(select(func.count()).select_from(t)).scalar()
                for t in Base.metadata.sorted_tables}


def _ndc_args(**kw):
    return argparse.Namespace(refresh=False, max_rows=None, dry_run=False, **kw)


# ── install path ─────────────────────────────────────────────────────────────

def test_install_all_fills_every_data_set_and_verifies(dm):
    from database.install_seeds import install_all, verify
    install_all(dm, quiet=True)
    c = _counts(dm)
    assert c["users"] == 5 and c["patients"] == 15
    assert c["medications"] == 75          # 55 base + 20 reference
    assert c["medication_interactions"] == 24
    assert c["symptoms"] > 0 and c["conditions"] > 0
    assert c["insurance_claims"] > 0
    report = verify(dm)
    assert report.ok, report.render()
    assert not report.warnings, report.render()


def test_install_all_twice_changes_nothing(dm):
    from database.install_seeds import install_all
    install_all(dm, quiet=True)
    first = _counts(dm)
    install_all(dm, quiet=True)
    assert _counts(dm) == first


def test_cli_installs_and_reinstalls_cleanly(db_path, capsys):
    from database.install_seeds import main
    assert main(["--db", db_path, "-q"]) == 0
    assert main(["--db", db_path, "-q"]) == 0
    out = capsys.readouterr().out
    assert "0 error(s), 0 warning(s)" in out


def test_cli_verify_only_fails_on_an_empty_database(db_path):
    from database.install_seeds import main
    assert main(["--db", db_path, "--verify-only"]) == 1


def test_cli_loads_fda_from_cache_into_the_same_database(db_path, fda_cache):
    from database.install_seeds import main
    from database.db_manager import DatabaseManager
    from database.models import Medication
    args = ["--db", db_path, "-q", "--fda", "ndc", "--fda-cache-dir", str(fda_cache)]
    assert main(args) == 0
    assert main(args) == 0                 # re-run: updates in place
    dm = DatabaseManager(db_path=db_path)
    dm.init_db()
    with dm.get_session() as s:
        fda = s.query(Medication).filter_by(data_source="fda_ndc").all()
        assert sorted(m.ndc_code for m in fda) == [
            "00002-1152-00", "00003-0169-00", "12345-0678-00"]
        assert s.query(Medication).filter_by(data_source="seed").count() == 75


def test_cli_reports_a_failed_download_without_losing_the_seeds(db_path, tmp_path, monkeypatch):
    from database import load_fda_data
    from database.install_seeds import main

    def offline(*a, **k):
        raise load_fda_data._DownloadError("ndc: network unreachable")
    monkeypatch.setattr(load_fda_data, "_download_with_cache", offline)
    empty_cache = tmp_path / "empty-cache"
    assert main(["--db", db_path, "-q", "--fda", "ndc",
                 "--fda-cache-dir", str(empty_cache)]) == 1
    assert main(["--db", db_path, "--verify-only"]) == 0


# ── order between seeds and loaders ──────────────────────────────────────────

def test_fda_catalogue_first_then_seeds(dm, fda_cache):
    """The bulk catalogue may be loaded before the first launch seeds."""
    from database import load_fda_data
    from database.install_seeds import install_all, verify
    load_fda_data.cmd_ndc(_ndc_args(), dm, fda_cache)
    install_all(dm, quiet=True)
    report = verify(dm)
    assert report.ok, report.render()
    c = _counts(dm)
    assert c["medications"] == 75 + 3


def test_fda_loader_never_overwrites_a_curated_row(dm):
    from database import load_fda_data
    from database.install_seeds import install_all
    from database.models import Medication
    install_all(dm, demo=False, quiet=True)
    with dm.get_session() as s:
        ndc = s.query(Medication).filter_by(brand_name="Warfarin").one().ndc_code
    stats = load_fda_data._UpsertStats()
    with dm.get_session() as s:
        load_fda_data._upsert_batch(s, [dict(
            ndc_code=ndc, brand_name="Overwritten", generic_name="x",
            drug_class="x", data_source="fda_ndc")], stats)
    assert stats.skipped == 1
    with dm.get_session() as s:
        assert s.query(Medication).filter_by(ndc_code=ndc).one().brand_name == "Warfarin"


def test_one_bad_fda_row_does_not_drop_the_rest_of_its_batch(dm):
    from database import load_fda_data
    from database.models import Medication
    good = lambda n: dict(ndc_code=n, brand_name=f"Drug {n}", generic_name="g",
                          drug_class="c", data_source="fda_ndc")
    bad = dict(ndc_code="00009-0009-00", brand_name=None, generic_name="g",
               drug_class="c", data_source="fda_ndc")      # brand_name is NOT NULL
    batch = [good("00001-0001-00"), good("00002-0002-00"), bad, good("00003-0003-00")]
    stats = load_fda_data._UpsertStats()
    with dm.get_session() as s:
        load_fda_data._upsert_batch(s, batch, stats)
    assert (stats.inserted, stats.errors) == (3, 1)
    with dm.get_session() as s:
        assert s.query(Medication).count() == 3


def test_dsld_supplements_load_alongside_the_seeds(dm):
    from database import load_fda_data
    from database.install_seeds import install_all, verify
    install_all(dm, demo=False, quiet=True)
    rows = [{"_id": "270355", "fullName": "Vitamin D3 2000 IU",
             "brandName": "Example Naturals",
             "physicalState": {"langualCodeDescription": "Softgel"},
             "productType": {"langualCodeDescription": "Vitamin"}}]
    for _ in range(2):                     # twice: stays one row
        load_fda_data._stream_into_db(rows, dm, load_fda_data._dsld_row_to_medication_kwargs,
                                      label="dsld")
    c = _counts(dm)
    assert c["medications"] == 76
    assert verify(dm).ok


# ── reference seed vs base seed ──────────────────────────────────────────────

def test_reference_seed_does_not_duplicate_base_drugs(dm):
    """A second Depakote row would carry none of the base seed's interaction
    warnings, so a prescriber could pick it and never see the Lamictal one."""
    from database.install_seeds import install_all
    from database.models import Medication
    install_all(dm, demo=False, quiet=True)
    with dm.get_session() as s:
        for brand in ("Depakote", "Januvia", "Prednisone", "Jardiance",
                      "Ritalin", "Amlodipine", "Losartan"):
            assert s.query(Medication).filter_by(brand_name=brand).count() == 1, brand
        depakote = s.query(Medication).filter_by(brand_name="Depakote").one().id
        lamictal = s.query(Medication).filter_by(brand_name="Lamictal").one().id
        # A different strength is a different product and still comes in.
        assert s.query(Medication).filter_by(brand_name="Synthroid").count() == 2
    warnings = dm.check_interactions([depakote, lamictal])
    assert warnings and warnings[0]["severity"] == "major"


def test_reference_seed_fills_missing_conditions(dm):
    from database.install_seeds import install_all
    from database.models import Condition, Symptom
    from database.seed_expanded import seed_expanded_data
    install_all(dm, demo=False, quiet=True)
    with dm.get_session() as s:
        symptoms = s.query(Symptom).count()
        meds_before = _counts(dm)["medications"]
        s.query(Condition).delete()
    seed_expanded_data(dm)
    with dm.get_session() as s:
        assert s.query(Condition).count() > 0
        assert s.query(Symptom).count() == symptoms
    assert _counts(dm)["medications"] == meds_before


# ── DailyMed ─────────────────────────────────────────────────────────────────

def test_dailymed_enriches_bulk_rows_but_not_curated_ones(dm, tmp_path):
    from database import load_dailymed_spl as dmd
    from database.models import Medication, DrugSchedule
    with dm.get_session() as s:
        s.add(Medication(ndc_code="00002-1152-00", brand_name="Testdrug",
                         generic_name="testamine", drug_class="x", data_source="fda_ndc"))
        s.add(Medication(ndc_code="00069-3150-83", brand_name="Curated",
                         generic_name="curatamine", drug_class="x", data_source="seed",
                         indications="Hand-written text"))
    xml_dir = tmp_path / "spl"
    xml_dir.mkdir()
    (xml_dir / "a.xml").write_bytes(spl_xml(["0002-1152-01", "0069-3150-83"]))
    stats = dmd._run_ingest(dm, dmd._iter_xmls_from_dir(xml_dir))
    assert stats["errors"] == 0
    with dm.get_session() as s:
        assert s.query(Medication).filter_by(brand_name="Testdrug").one().indications == "Treats testing."
        assert s.query(Medication).filter_by(brand_name="Curated").one().indications == "Hand-written text"
    # Same file again: recognised from the ingest log, nothing re-applied.
    again = dmd._run_ingest(dm, dmd._iter_xmls_from_dir(xml_dir))
    assert again["skipped"] == 1


# ── one database ─────────────────────────────────────────────────────────────

def _point_paths_at(monkeypatch, tmp_path):
    from database import paths
    legacy = str(tmp_path / "medpharm_erp.db")
    default = str(tmp_path / "data" / "medpharm.db")
    monkeypatch.setattr(paths, "LEGACY_DB_PATH", legacy)
    monkeypatch.setattr(paths, "DEFAULT_DB_PATH", default)
    return legacy, default


def test_loaders_default_to_the_database_the_apps_use(monkeypatch, tmp_path):
    """They used to open <repo>/medpharm_erp.db, a second file on a fresh
    install that the launchers then switched to."""
    from database import paths, load_fda_data, load_dailymed_spl
    legacy, default = _point_paths_at(monkeypatch, tmp_path)
    assert load_fda_data.main(["prune-stale"]) == 0
    assert load_dailymed_spl.main(["show"]) == 0
    assert os.path.exists(default)
    assert not os.path.exists(legacy)
    assert paths.default_db_path() == default


def test_seed_demo_cli_defaults_to_the_database_the_apps_use(monkeypatch, tmp_path):
    from database import seed_demo
    legacy, default = _point_paths_at(monkeypatch, tmp_path)
    [dm] = seed_demo._resolve_targets(None, False)
    assert dm.db_path == default
    assert not os.path.exists(legacy)
    [dm] = seed_demo._resolve_targets(None, True)
    assert dm.db_path == default
    monkeypatch.setenv("MEDPHARM_DB_PATH", str(tmp_path / "chosen.db"))
    [dm] = seed_demo._resolve_targets(None, False)
    assert dm.db_path == str(tmp_path / "chosen.db")


def test_verify_warns_when_two_sqlite_files_exist(monkeypatch, tmp_path, dm):
    from database.install_seeds import install_all, verify
    legacy, default = _point_paths_at(monkeypatch, tmp_path)
    os.makedirs(os.path.dirname(default))
    open(legacy, "w").close()
    open(default, "w").close()
    install_all(dm, demo=False, quiet=True)
    report = verify(dm)
    assert report.ok
    assert [c.name for c in report.warnings] == ["one database"]


# ── verify catches problems ──────────────────────────────────────────────────

def test_verify_flags_a_duplicated_curated_drug(dm):
    from database.install_seeds import install_all, verify
    from database.models import Medication
    install_all(dm, demo=False, quiet=True)
    with dm.get_session() as s:
        s.add(Medication(ndc_code="9999-9999-99", brand_name="Depakote",
                         generic_name="Divalproex Sodium", drug_class="x",
                         strength="500mg"))
    report = verify(dm)
    assert report.ok
    [warning] = report.warnings
    assert warning.name == "curated drugs listed once" and "depakote" in warning.detail


def test_verify_fails_on_a_self_interaction(dm):
    from database.install_seeds import install_all, verify
    from database.models import Medication, MedicationInteraction, InteractionSeverity
    install_all(dm, demo=False, quiet=True)
    with dm.get_session() as s:
        mid = s.query(Medication.id).filter_by(brand_name="Zyrtec").scalar()
        s.add(MedicationInteraction(medication_a_id=mid, medication_b_id=mid,
                                    severity=InteractionSeverity.MINOR))
    report = verify(dm)
    assert not report.ok
    assert [c.name for c in report.errors] == ["no self-interactions"]

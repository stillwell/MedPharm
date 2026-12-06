"""FDA Orange Book: products, patents and exclusivity in the apps' database,
linked to the NDC Directory drugs by application number, safe to re-run."""
import argparse
from datetime import date

import pytest

from tests.seeds.conftest import OB_PATENTS, OB_PRODUCTS, make_orange_book_zip


def _args(**kw):
    return argparse.Namespace(**{"refresh": False, "max_rows": None,
                                 "dry_run": False, **kw})


def _ob_counts(dm):
    from database.models import (OrangeBookExclusivity, OrangeBookPatent,
                                 OrangeBookProduct)
    with dm.get_session() as s:
        return (s.query(OrangeBookProduct).count(), s.query(OrangeBookPatent).count(),
                s.query(OrangeBookExclusivity).count())


def test_orange_book_loads_products_patents_and_exclusivity(dm, fda_cache):
    from database import load_fda_data as fda
    from database.models import OrangeBookExclusivity, OrangeBookPatent, OrangeBookProduct
    stats = fda.cmd_orange_book(_args(), dm, fda_cache)
    assert stats.errors == 0 and stats.skipped == 1          # the broken row
    assert _ob_counts(dm) == (3, 1, 1)                       # duplicate patent dropped
    with dm.get_session() as s:
        eliquis = s.query(OrangeBookProduct).filter_by(trade_name="ELIQUIS").one()
        assert eliquis.application_number == "NDA202155"
        assert eliquis.te_code == "AB" and eliquis.market_status == "RX"
        assert eliquis.is_reference_listed_drug and eliquis.is_reference_standard
        assert eliquis.approval_date == date(2012, 12, 28)
        old = s.query(OrangeBookProduct).filter_by(trade_name="TESTDRUG").one()
        assert (old.appl_no, old.product_no) == ("012345", "001")   # zero-padded
        assert old.approval_date is None
        assert old.approval_date_text == "Approved Prior to Jan 1, 1982"
        patent = s.query(OrangeBookPatent).one()
        assert patent.expires_on == date(2026, 11, 21)
        assert patent.covers_drug_substance and not patent.delist_requested
        assert s.query(OrangeBookExclusivity).one().code == "PED"


def test_orange_book_reload_replaces_the_snapshot(dm, fda_cache):
    from database import load_fda_data as fda
    fda.cmd_orange_book(_args(), dm, fda_cache)
    fda.cmd_orange_book(_args(), dm, fda_cache)
    assert _ob_counts(dm) == (3, 1, 1)                        # nothing doubled
    # The FDA drops a product and its patent: the next load drops them too.
    make_orange_book_zip(fda_cache / "orangebook.zip",
                         products=OB_PRODUCTS[:1] + OB_PRODUCTS[2:],
                         patents=OB_PATENTS[:1])
    fda.cmd_orange_book(_args(), dm, fda_cache)
    assert _ob_counts(dm) == (2, 0, 1)


def test_a_damaged_orange_book_leaves_the_last_good_one(dm, fda_cache):
    from database import load_fda_data as fda
    fda.cmd_orange_book(_args(), dm, fda_cache)
    make_orange_book_zip(fda_cache / "orangebook.zip", patents=None)
    with pytest.raises(RuntimeError, match="patent.txt not found"):
        fda.cmd_orange_book(_args(), dm, fda_cache)
    assert _ob_counts(dm) == (3, 1, 1)


def test_ndc_drugs_link_to_the_orange_book(dm, fda_cache):
    from database import load_fda_data as fda
    from database.install_seeds import install_all, verify
    from database.models import Medication, OrangeBookProduct
    install_all(dm)
    fda.cmd_ndc(_args(), dm, fda_cache)
    fda.cmd_orange_book(_args(), dm, fda_cache)
    with dm.get_session() as s:
        eliquis = s.query(Medication).filter_by(brand_name="Eliquis",
                                                data_source="fda_ndc").one()
        assert eliquis.application_number == "NDA202155"
        te = (s.query(OrangeBookProduct.te_code)
              .filter_by(application_number=eliquis.application_number).all())
        assert te == [("AB",)]
    report = verify(dm)
    assert report.ok and not report.warnings, report.render()
    assert "2 drug(s) linked" in report.render()       # Eliquis and Testdrug


def test_verify_warns_about_an_unlinked_or_orphaned_orange_book(dm, fda_cache):
    from database import load_fda_data as fda
    from database.install_seeds import install_all, verify
    from database.models import Medication, OrangeBookPatent
    install_all(dm)
    fda.cmd_ndc(_args(), dm, fda_cache)
    fda.cmd_orange_book(_args(), dm, fda_cache)
    with dm.get_session() as s:
        # A database loaded before application numbers were stored.
        s.query(Medication).update({Medication.application_number: None})
        s.add(OrangeBookPatent(appl_type="N", appl_no="999999", product_no="001",
                               patent_no="1234567", use_code=""))
    report = verify(dm)
    assert report.ok                                    # warnings only
    names = {c.name for c in report.warnings}
    assert names == {"Orange Book linked to drugs",
                     "Orange Book patents and exclusivity point at real products"}


def test_cli_fda_all_includes_the_orange_book(db_path, fda_cache, monkeypatch):
    from database import install_seeds, load_fda_data as fda
    monkeypatch.setattr(fda, "cmd_dsld", lambda *a: fda._UpsertStats())
    assert install_seeds.main(["--db", db_path, "--fda", "all",
                               "--fda-cache-dir", str(fda_cache)]) == 0
    from database.db_manager import DatabaseManager
    dm = DatabaseManager(db_path=db_path)
    dm.init_db()
    assert _ob_counts(dm) == (3, 1, 1)


def test_older_database_gets_the_application_number_column(tmp_path):
    import sqlite3
    from sqlalchemy import create_engine, inspect
    from database.db_manager import DatabaseManager
    path = tmp_path / "old.db"
    dm = DatabaseManager(db_path=str(path))
    dm.init_db()
    con = sqlite3.connect(path)
    con.execute("DROP INDEX IF EXISTS ix_medications_application_number")
    con.execute("ALTER TABLE medications DROP COLUMN application_number")
    con.commit()
    con.close()
    DatabaseManager(db_path=str(path)).init_db()
    cols = {c["name"] for c in inspect(create_engine(f"sqlite:///{path}")).get_columns("medications")}
    assert "application_number" in cols

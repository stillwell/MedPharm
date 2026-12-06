"""Fixtures for the seed install tests: every test gets its own SQLite file
in a temp folder and never sees a shared database URL from the shell."""
import io
import os
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    monkeypatch.delenv("MEDPHARM_DATABASE_URL", raising=False)
    monkeypatch.delenv("MEDPHARM_DB_PATH", raising=False)


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "seeds.db")


@pytest.fixture()
def dm(db_path):
    from database.db_manager import DatabaseManager
    m = DatabaseManager(db_path=db_path)
    m.init_db()
    return m


# A few rows in the FDA NDC Directory's product.txt layout (tab separated).
NDC_HEADER = [
    "PRODUCTID", "PRODUCTNDC", "PRODUCTTYPENAME", "PROPRIETARYNAME",
    "PROPRIETARYNAMESUFFIX", "NONPROPRIETARYNAME", "DOSAGEFORMNAME",
    "ROUTENAME", "STARTMARKETINGDATE", "ENDMARKETINGDATE",
    "MARKETINGCATEGORYNAME", "LABELERNAME", "ACTIVE_NUMERATOR_STRENGTH",
    "ACTIVE_INGRED_UNIT", "PHARM_CLASSES", "DEASCHEDULE",
]
NDC_ROWS = [
    ["0002-1152_x", "0002-1152", "HUMAN PRESCRIPTION DRUG", "Testdrug", "",
     "testamine", "TABLET, FILM COATED", "ORAL", "20200101", "",
     "NDA", "Example Labs", "10", "mg/1",
     "Selective Serotonin Reuptake Inhibitor [EPC]", ""],
    ["12345-678_x", "12345-678", "HUMAN OTC DRUG", "Calmex", "XR",
     "calmazepam", "CAPSULE", "ORAL", "20190101", "",
     "ANDA", "Sample Pharma", "1", "mg/1",
     "Benzodiazepine [EPC]", "CIV"],
    ["0003-0169_x", "0003-0169", "HUMAN PRESCRIPTION DRUG", "Eliquis", "",
     "apixaban", "TABLET, FILM COATED", "ORAL", "20121228", "",
     "NDA", "E.R. Squibb & Sons", "5", "mg/1",
     "Factor Xa Inhibitor [EPC]", ""],
]


def make_ndc_zip(path, rows=NDC_ROWS):
    text = "\t".join(NDC_HEADER) + "\n" + "".join("\t".join(r) + "\n" for r in rows)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("product.txt", text.encode("windows-1252"))
    return path


@pytest.fixture()
def fda_cache(tmp_path):
    """A download cache holding a small NDC Directory, so the loader runs
    offline (it uses a cached file instead of downloading)."""
    cache = tmp_path / "fda-cache"
    cache.mkdir()
    make_ndc_zip(cache / "ndctext.zip")
    return cache


def spl_xml(ndcs, indications="Treats testing.", setid="11111111-2222-3333-4444-555555555555"):
    codes = "".join(
        f'<code code="{n}" codeSystem="2.16.840.1.113883.6.69"/>' for n in ndcs)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<document xmlns="urn:hl7-org:v3">
  <setId root="{setid}"/>
  <component><structuredBody>
    <component><section>
      <subject><manufacturedProduct><manufacturedProduct>{codes}</manufacturedProduct></manufacturedProduct></subject>
    </section></component>
    <component><section>
      <code code="34067-9" codeSystem="2.16.840.1.113883.6.1"/>
      <text><paragraph>{indications}</paragraph></text>
    </section></component>
  </structuredBody></component>
</document>""".encode()

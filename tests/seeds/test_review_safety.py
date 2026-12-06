"""Safety fixes from the review of the Dec 6 merges (#8, #9, #10).

1. Drug-interaction and duplicate-therapy checks match by active
   ingredient, so a rule written between two curated rows also fires for
   other brands and strengths of those drugs and for FDA NDC rows.
2. The demo layer only ever touches the base seed's example patients:
   on a database with real patients it invents no insurance claims,
   moves no payment dates and books no demo appointments.
"""
from datetime import date, datetime

import pytest


# ── 1. interactions by active ingredient ──────────────────────────────────

@pytest.mark.parametrize("name, key", [
    ("Warfarin Sodium", {"warfarin"}),
    ("Tramadol HCl", {"tramadol"}),
    ("Tramadol Hydrochloride", {"tramadol"}),
    ("Lithium Carbonate", {"lithium"}),
    ("Levothyroxine (100mcg)", {"levothyroxine"}),
    ("Metformin Extended-Release", {"metformin"}),
    ("Amphetamine/Dextroamphetamine", {"amphetamine", "dextroamphetamine"}),
    ("Amphetamine Aspartate, Amphetamine Sulfate, Dextroamphetamine "
     "Saccharate, Dextroamphetamine Sulfate", {"amphetamine", "dextroamphetamine"}),
    ("Losartan Potassium and Hydrochlorothiazide", {"losartan", "hydrochlorothiazide"}),
    ("Potassium Chloride", {"potassium chloride"}),
    ("Divalproex Sodium", {"valproate"}),
    ("Valproic Acid", {"valproate"}),
    ("", set()),
    (None, set()),
])
def test_ingredient_key(name, key):
    from database.ingredients import ingredient_key
    assert ingredient_key(name) == frozenset(key)


def _med_id(dm, **filters):
    from database.models import Medication
    with dm.get_session() as s:
        return s.query(Medication).filter_by(**filters).one().id


def _add_fda_med(dm, ndc, generic, brand, drug_class="HUMAN PRESCRIPTION DRUG"):
    from database.models import Medication
    with dm.get_session() as s:
        m = Medication(ndc_code=ndc, generic_name=generic, brand_name=brand,
                       strength="5 mg/1", drug_class=drug_class,
                       data_source="fda_ndc")
        s.add(m)
        s.flush()
        return m.id


@pytest.fixture()
def seeded(dm):
    from database.install_seeds import install_all
    install_all(dm, demo=False, quiet=True)
    return dm


def test_interaction_rule_covers_other_brands_and_strengths(seeded):
    # The Levothyroxine / Omeprazole rule is stored between Synthroid 50mcg
    # and Prilosec 20mg; Synthroid 100mcg and generic Omeprazole 20mg are
    # separate rows that used to raise nothing.
    synthroid_100 = _med_id(seeded, brand_name="Synthroid", strength="100mcg")
    omeprazole = _med_id(seeded, brand_name="Omeprazole")
    found = seeded.check_interactions([synthroid_100, omeprazole])
    assert found and found[0]["severity"] == "moderate", found


def test_interaction_rule_covers_fda_ndc_rows(seeded):
    warfarin_fda = _add_fda_med(seeded, "00093-1712-01", "Warfarin Sodium", "Warfarin Sodium")
    naproxen_fda = _add_fda_med(seeded, "00093-0149-01", "Naproxen Sodium", "Anaprox DS")
    found = seeded.check_interactions([warfarin_fda, naproxen_fda])
    assert [f["severity"] for f in found] == ["major"], found

    # And from the medication's own page (desktop Medications screen).
    others = {i["other_medication"] for i in seeded.get_medication_interactions(warfarin_fda)}
    assert {"Naproxen", "Diflucan"} <= others


def test_unrelated_drugs_still_raise_nothing(seeded):
    amox = _med_id(seeded, brand_name="Amoxicillin")
    zyrtec = _med_id(seeded, brand_name="Zyrtec")
    assert seeded.check_interactions([amox, zyrtec]) == []
    # Two rows of the same drug are not an interaction with each other.
    prilosec = _med_id(seeded, brand_name="Prilosec")
    omeprazole = _med_id(seeded, brand_name="Omeprazole")
    assert seeded.check_interactions([prilosec, omeprazole]) == []


def _active_rx(dm, patient_id, med_id):
    return dm.create_prescription(patient_id=patient_id, prescriber_id=1, items=[{
        "medication_id": med_id, "dosage": "1 tab", "quantity": 30,
        "refills_allowed": 0}])


def _bare_patient(dm):
    return dm.create_patient(first_name="Test", last_name="Patient",
                             dob=date(1970, 1, 1))


def test_cds_warns_on_interaction_with_an_fda_row(seeded):
    pid = _bare_patient(seeded)
    _active_rx(seeded, pid, _med_id(seeded, brand_name="Warfarin"))
    fluconazole_fda = _add_fda_med(seeded, "00093-5512-01", "Fluconazole", "Fluconazole")
    report = seeded.cds_check_prescription(patient_id=pid, medication_id=fluconazole_fda)
    kinds = [w["type"] for w in report["warnings"]]
    assert "drug_interaction" in kinds, report


def test_cds_warns_on_the_same_drug_under_another_row(seeded):
    pid = _bare_patient(seeded)
    _active_rx(seeded, pid, _med_id(seeded, brand_name="Prilosec"))
    omeprazole_fda = _add_fda_med(seeded, "00093-5410-01",
                                  "Omeprazole Magnesium", "Omeprazole DR")
    report = seeded.cds_check_prescription(patient_id=pid, medication_id=omeprazole_fda)
    assert any(w["type"] == "duplicate_therapy" for w in report["warnings"]), report


def test_cds_interaction_listed_once_per_rule(seeded):
    pid = _bare_patient(seeded)
    # Two active rows of warfarin: the rule still shows once.
    _active_rx(seeded, pid, _med_id(seeded, brand_name="Warfarin"))
    _active_rx(seeded, pid, _add_fda_med(seeded, "00093-1712-01",
                                         "Warfarin Sodium", "Coumadin"))
    report = seeded.cds_check_prescription(
        patient_id=pid, medication_id=_med_id(seeded, brand_name="Naproxen"))
    inter = [w for w in report["warnings"] if w["type"] == "drug_interaction"]
    assert len(inter) == 1, report


# ── 2. demo layer leaves real records alone ───────────────────────────────

def _real_clinic(dm):
    """A clinic that removed the example data and added a real patient
    called Smith with insurance, an invoice and a payment from last year."""
    from database.install_seeds import install_all
    from database.models import (Insurance, CoverageType, Invoice, InvoiceStatus,
                                 Payment, PaymentMethod, PaymentStatus)
    from database.seed_demo import delete_demo_data
    install_all(dm, quiet=True)
    delete_demo_data(dm, quiet=True)
    with dm.get_session() as s:
        from database.models import Patient
        p = Patient(first_name="Alice", last_name="Smith", dob=date(1950, 2, 3),
                    email="alice@example.org")
        s.add(p)
        s.flush()
        s.add(Insurance(patient_id=p.id, provider_name="Real Insurer",
                        policy_number="R-1", coverage_type=CoverageType.PPO,
                        copay_amount=20, is_active=True))
        inv = Invoice(patient_id=p.id, invoice_number="INV-00000001",
                      subtotal=100, tax=0, total_amount=100, amount_paid=100,
                      status=InvoiceStatus.PAID, due_date=date(2025, 1, 31))
        s.add(inv)
        s.flush()
        s.add(Payment(invoice_id=inv.id, amount=100,
                      payment_method=PaymentMethod.CHECK,
                      payment_date=datetime(2025, 1, 15, 9, 0),
                      status=PaymentStatus.COMPLETED))
        return p.id


def test_demo_layer_leaves_real_patients_alone(dm):
    from database.install_seeds import install_all
    from database.models import Appointment, InsuranceClaim, Payment
    _real_clinic(dm)
    result = install_all(dm, quiet=True)      # what every launcher runs
    assert result["demo"] == {"skipped": True}
    with dm.get_session() as s:
        assert s.query(InsuranceClaim).count() == 0
        assert s.query(Appointment).count() == 0
        [pay] = s.query(Payment).all()
        assert pay.payment_date == datetime(2025, 1, 15, 9, 0)


def test_demo_steps_skip_real_patients_next_to_examples(dm):
    """Example and real patients side by side: only the examples get
    demo claims, appointments and payment dates."""
    from database.install_seeds import install_all
    from database.models import Appointment, InsuranceClaim, Invoice, Patient, Payment
    from database.seed_demo import seed_demo_data
    install_all(dm, demo=False, quiet=True)
    with dm.get_session() as s:
        s.query(Patient).filter_by(email="jsmith@email.com").one().email = "john@real.example"
    seed_demo_data(dm, quiet=True)
    with dm.get_session() as s:
        real = s.query(Patient).filter_by(email="john@real.example").one().id
        assert s.query(InsuranceClaim).filter_by(patient_id=real).count() == 0
        assert s.query(Appointment).filter(
            Appointment.patient_id == real,
            Appointment.notes.like("%[demo-data]%")).count() == 0
        assert s.query(InsuranceClaim).count() > 0      # examples still enriched


def test_npi_only_backfilled_on_the_example_account(dm):
    from database.install_seeds import install_all
    from database.models import User
    install_all(dm, demo=False, quiet=True)
    with dm.get_session() as s:
        u = s.query(User).filter_by(username="dr.carter").one()
        u.npi = None
        u.email = "carter@realclinic.example"
    from database.seed_demo import _ensure_provider_npis, _Log
    assert _ensure_provider_npis(dm, _Log(True)) == 0
    with dm.get_session() as s:
        assert s.query(User).filter_by(username="dr.carter").one().npi is None

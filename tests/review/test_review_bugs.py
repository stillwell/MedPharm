"""Reproductions for the bugs reported in the MedPharm v1.7.6 review.

Every test asserts the CORRECT behaviour, so each one FAILS against
commit 55a618c and should pass once the bug is fixed. Keep them as
regression tests. IDs (B1, B2, ...) match the review document.
"""
import datetime as _dt
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.review.helpers import forge_token, login_api, portal_login

REPO = Path(__import__("database").__file__).resolve().parent.parent


# ── Security ─────────────────────────────────────────────────────────────

def test_B1_default_jwt_secret_lets_anyone_forge_admin_token(api, monkeypatch):
    """api/auth.py:37 falls back to a secret that is published in the source."""
    token = forge_token("medpharm-dev-secret-change-in-production")
    r = api.get("/api/v1/staff/patients", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401, (
        f"forged admin token for a non-existent user was accepted "
        f"({r.status_code}, {len(r.get_json().get('patients', []))} patients returned)")


def test_B1b_start_cloud_sh_secret_is_also_public():
    text = (REPO / "start_cloud.sh").read_text()
    assert "dev-secret-do-not-use-in-production" not in text, \
        "start_cloud.sh ships a fixed JWT secret, so tokens are forgeable on that path too"


def test_B2_tokens_survive_account_deactivation(api, dm, doctor_hdr):
    hdr, body = doctor_hdr
    from database.models import User
    with dm.get_session() as s:
        s.get(User, body["user"]["id"]).is_active = False
    r = api.get("/api/v1/staff/patients", headers=hdr)
    assert r.status_code == 401, "deactivated staff account keeps full API access"
    r = api.post("/api/v1/auth/refresh", json={"refresh_token": body["refresh_token"]})
    assert r.status_code == 401, "deactivated staff account can mint new access tokens for 7 days"


def test_B3_registration_error_leaks_sql_and_password_hash(api, dm):
    """api/routes.py:233 returns str(exception) to the caller."""
    from database.models import Patient
    with dm.get_session() as s:
        p = next(p for p in s.query(Patient).all() if not p.portal_account)
        ident = dict(first_name=p.first_name, last_name=p.last_name,
                     dob=p.dob.isoformat(), ssn_last4=p.ssn_last4)
    r = api.post("/api/v1/auth/register", json={
        **ident, "username": "jsmith_portal",           # already taken
        "email": "x@example.org", "password": "Correct-Horse-Battery-9"})
    msg = r.get_json()["error"]
    assert "INSERT" not in msg and "scrypt:" not in msg and "pbkdf2:" not in msg, msg[:300]


def test_B4_phi_reads_on_rest_api_are_not_audited(api, dm, doctor_hdr):
    hdr, _ = doctor_hdr
    before = len(dm.recent_phi_access(limit=10000))
    assert api.get("/api/v1/staff/patients/1", headers=hdr).status_code == 200
    assert api.get("/api/v1/staff/patients?q=a", headers=hdr).status_code == 200
    after = len(dm.recent_phi_access(limit=10000))
    assert after > before, "staff read a full patient chart and the PHI access log did not change"


def test_B5_any_staff_role_can_adjudicate_insurance_claims(api, dm, pharmacist_hdr):
    hdr, _ = pharmacist_hdr
    claim = next(c for c in dm.get_insurance_claims() if c["status"] in ("submitted", "in_review"))
    r = api.post(f"/api/v1/staff/insurance/claims/{claim['id']}/process", headers=hdr,
                 json={"approved_amount": claim["claimed_amount"]})
    assert r.status_code == 403, "a pharmacist approved an insurance claim and posted a payment"


def test_B6_portal_username_is_case_sensitive_despite_help_text(portal):
    ok, _ = portal_login(portal.test_client(), "jsmith_portal", "patient123")
    assert ok.status_code == 302  # control: exact-case login works
    c = portal.test_client()
    r, _ = portal_login(c, "JSmith_Portal", "patient123")
    assert r.status_code == 302 and "/dashboard" in r.headers.get("Location", ""), \
        "help.html says usernames are case-insensitive, but login fails with different case"


def test_B7_field_encryption_uses_public_dev_key_without_cryptography(monkeypatch):
    """requirements.txt omits `cryptography`, so the home-made fallback cipher runs
    with a key derived from a string in the source."""
    import importlib, base64, hashlib
    monkeypatch.delenv("MEDPHARM_FIELD_KEY", raising=False)
    import security.encryption as enc
    enc = importlib.reload(enc)
    ct = enc.encrypt_field("Patient reports suicidal thoughts")
    public_key = base64.urlsafe_b64encode(
        hashlib.sha256(b"medpharm-dev-field-key-do-not-use-in-production").digest()).decode()
    attacker = enc.FieldCipher(public_key)
    try:
        leaked = attacker.decrypt(ct)
    except enc.FieldEncryptionError:   # wrong key: the cipher refuses, as it should
        leaked = None
    assert leaked != "Patient reports suicidal thoughts", \
        f"ciphertext decrypts with the public dev key (cryptography installed: {enc._HAVE_CRYPTO})"


# ── Prescriptions / patient safety ──────────────────────────────────────

def _make_rx(dm, med_name, refills, status="active"):
    from database.models import Medication
    with dm.get_session() as s:
        med = s.query(Medication).filter(Medication.brand_name == med_name).first()
        med_id, sched = med.id, med.schedule.value
    rx_id = dm.create_prescription(patient_id=1, prescriber_id=1, items=[{
        "medication_id": med_id, "dosage": "1 tab", "quantity": 30,
        "refills_allowed": refills}])
    if status != "active":
        dm.update_prescription_status(rx_id, status)
    return rx_id, med_id, sched


def test_B8_patient_can_refill_a_cancelled_prescription(api, dm, patient_hdr):
    hdr, _ = patient_hdr
    rx_id, _, _ = _make_rx(dm, "Lisinopril", refills=3, status="cancelled")
    r = api.post(f"/api/v1/patient/prescriptions/{rx_id}/refill", headers=hdr)
    used = dm.get_prescription(rx_id)["items"][0]["refills_used"]
    assert r.status_code != 200 and used == 0, \
        f"refill of a CANCELLED prescription succeeded ({r.status_code}, refills_used={used})"


def test_B8b_patient_can_refill_an_expired_prescription(api, dm, patient_hdr):
    hdr, _ = patient_hdr
    rx_id, _, _ = _make_rx(dm, "Lisinopril", refills=3)
    from database.models import Prescription
    with dm.get_session() as s:
        s.get(Prescription, rx_id).expiry_date = _dt.date.today() - _dt.timedelta(days=30)
    r = api.post(f"/api/v1/patient/prescriptions/{rx_id}/refill", headers=hdr)
    assert r.status_code != 200, "refill accepted on a prescription past its expiry_date"


def test_B9_schedule_II_prescription_accepts_refills(dm):
    """21 CFR 1306.12: Schedule II prescriptions may not be refilled."""
    rx_id, _, sched = _make_rx(dm, "Adderall XR", refills=5)
    assert sched == "II"
    item = dm.get_prescription(rx_id)["items"][0]
    assert item["refills_allowed"] == 0, \
        f"Schedule II Adderall XR saved with {item['refills_allowed']} refills"


def test_B9b_patient_self_refills_schedule_II(api, dm, patient_hdr):
    hdr, _ = patient_hdr
    rx_id, _, _ = _make_rx(dm, "Adderall XR", refills=5)
    r = api.post(f"/api/v1/patient/prescriptions/{rx_id}/refill", headers=hdr)
    assert r.status_code != 200, "patient app dispensed a refill of a CII stimulant with no pharmacist step"


def test_B10_cds_misses_duplicate_of_same_drug(dm):
    """cds_check_prescription excludes Medication.id == medication_id, so
    prescribing a drug the patient is already on raises no warning."""
    _, med_id, _ = _make_rx(dm, "Lisinopril", refills=0)
    report = dm.cds_check_prescription(patient_id=1, medication_id=med_id)
    assert any(w["type"] == "duplicate_therapy" for w in report["warnings"]), report


def test_B10b_cds_allergy_check_misses_drug_class(dm):
    from database.models import Medication
    dm.add_allergy(patient_id=1, allergen="Penicillin")
    with dm.get_session() as s:
        amox = s.query(Medication).filter(Medication.brand_name == "Amoxicillin").first().id
    report = dm.cds_check_prescription(patient_id=1, medication_id=amox)
    assert any(w["type"] == "allergy" for w in report["warnings"]), \
        "penicillin-allergic patient: amoxicillin raised no allergy warning"


def test_B10c_cds_is_never_called():
    hits = [p for p in REPO.rglob("*.py")
            if "docs" not in p.parts and "cds_check_prescription(" in p.read_text(errors="ignore")
            and p.name != "db_manager.py"]
    assert hits, "cds_check_prescription() exists but nothing in the app calls it"


def test_B11_invoice_can_be_generated_twice_for_one_prescription(dm):
    rx_id, _, _ = _make_rx(dm, "Lisinopril", refills=0)
    a = dm.create_invoice_from_prescription(rx_id)
    b = dm.create_invoice_from_prescription(rx_id)
    assert b is None or a == b, "same prescription billed twice (plus a second $150 consult fee)"


# ── Billing & claims ─────────────────────────────────────────────────────

def _open_claim(dm):
    inv_id = dm.create_invoice(1, [{"description": "Visit", "quantity": 1,
                                    "unit_price": 200, "total_price": 200}])
    ins = dm.get_patient_insurance(1)[0]
    cid = dm.submit_insurance_claim(inv_id, ins["id"], 1, claimed_amount=200)
    return inv_id, cid


def test_B12_same_claim_can_be_paid_twice_via_api(api, dm, doctor_hdr):
    hdr, _ = doctor_hdr
    inv_id, cid = _open_claim(dm)
    for _ in range(2):
        api.post(f"/api/v1/staff/insurance/claims/{cid}/process", headers=hdr,
                 json={"approved_amount": 150})
    inv = dm.get_invoice(inv_id)
    pays = dm.get_payment_history(invoice_id=inv_id)
    assert len(pays) == 1 and inv["amount_paid"] == 150, \
        f"{len(pays)} insurance payments posted; amount_paid={inv['amount_paid']} on a $200 invoice"


def test_B13_insurance_overpayment_is_hidden(dm):
    inv_id, cid = _open_claim(dm)
    res = dm.process_insurance_payment(cid, approved_amount=500)
    inv = dm.get_invoice(inv_id)
    assert inv["amount_paid"] <= inv["total_amount"], \
        f"$500 approved on a $200 claim; amount_paid={inv['amount_paid']}, balance shown {inv['balance_due']} (credit lost)"


def test_B14_process_claim_bad_number_is_500(api, dm, doctor_hdr):
    hdr, _ = doctor_hdr
    _, cid = _open_claim(dm)
    r = api.post(f"/api/v1/staff/insurance/claims/{cid}/process", headers=hdr,
                 json={"approved_amount": "abc"})
    assert r.status_code == 400, f"got {r.status_code}"


def test_B15_patient_can_file_duplicate_claims(api, dm, patient_hdr):
    hdr, _ = patient_hdr
    inv_id = dm.create_invoice(1, [{"description": "Visit", "quantity": 1,
                                    "unit_price": 80, "total_price": 80}])
    ins_id = dm.get_patient_insurance(1)[0]["id"]
    codes = [api.post("/api/v1/patient/insurance/claims", headers=hdr,
                      json={"invoice_id": inv_id, "insurance_id": ins_id}).status_code
             for _ in range(3)]
    n = len(dm.get_insurance_claims(invoice_id=inv_id))
    assert n == 1, f"{n} open claims for one invoice (responses {codes})"


def test_B16_patient_can_record_payment_as_insurance(api, dm, patient_hdr):
    hdr, _ = patient_hdr
    inv_id = dm.create_invoice(1, [{"description": "Visit", "quantity": 1,
                                    "unit_price": 80, "total_price": 80}])
    r = api.post(f"/api/v1/patient/billing/{inv_id}/pay", headers=hdr,
                 json={"amount": 80, "payment_method": "insurance"})
    assert r.status_code == 400, "patient marked their own invoice paid 'by insurance'"


def test_B17_revenue_chart_skips_february(dm, monkeypatch):
    import database.db_manager as m

    class FakeDate(_dt.date):
        @classmethod
        def today(cls):
            return cls(2027, 3, 15)
    monkeypatch.setattr(m, "date", FakeDate)
    months = [r["month"] for r in dm.get_revenue_by_month(12)]
    assert "Feb 2027" in months and len(set(months)) == 12, months


# ── Appointments / dashboards ────────────────────────────────────────────

def test_B18_staff_appointments_date_filter_is_ignored(api, dm, doctor_hdr):
    hdr, _ = doctor_hdr
    target = _dt.date.today() + _dt.timedelta(days=40)
    from database.models import AppointmentType
    dm.create_appointment(patient_id=1, provider_id=1,
                          appointment_type=list(AppointmentType)[0],
                          scheduled_datetime=_dt.datetime.combine(target, _dt.time(10)),
                          reason="review-probe")
    r = api.get(f"/api/v1/staff/appointments?date={target.isoformat()}", headers=hdr)
    reasons = [a["reason"] for a in r.get_json()["appointments"]]
    assert "review-probe" in reasons, \
        f"date={target} returned {len(reasons)} rows and not the appointment on that date"


def test_B19_upcoming_appointments_include_past_dates(api, dm, patient_hdr):
    hdr, _ = patient_hdr
    from database.models import AppointmentType
    dm.create_appointment(patient_id=1, provider_id=1,
                          appointment_type=list(AppointmentType)[0],
                          scheduled_datetime=_dt.datetime(2020, 1, 1, 9), reason="old")
    nxt = api.get("/api/v1/patient/dashboard", headers=hdr).get_json()["next_appointments"]
    past = [a["scheduled_datetime"] for a in nxt if a["scheduled_datetime"] < _dt.datetime.now().isoformat()]
    assert not past, f"'upcoming' appointments in the past: {past}"


def test_B20_patient_medications_id_is_overwritten(api, dm, patient_hdr):
    hdr, _ = patient_hdr
    meds = api.get("/api/v1/patient/medications", headers=hdr).get_json()["medications"]
    assert meds
    clashes = [m for m in meds if m["id"] == m["medication_id"]]
    assert not clashes, ("{**item, **med} lets the medication's id replace the "
                         f"prescription-item id ({len(clashes)}/{len(meds)} rows)")


# ── FHIR / data units ────────────────────────────────────────────────────

def test_B21_fhir_patient_birthdate_is_always_null(api, doctor_hdr):
    hdr, _ = doctor_hdr
    p = api.get("/fhir/Patient/1", headers=hdr).get_json()
    assert p.get("birthDate"), "FHIR Patient.birthDate is null (code reads 'date_of_birth', dict key is 'dob')"


def test_B22_fhir_temperature_units_wrong(api, doctor_hdr):
    hdr, _ = doctor_hdr
    obs = api.get("/fhir/Patient/1/Observation", headers=hdr).get_json()
    temps = [e["resource"]["valueQuantity"] for e in obs["entry"]
             if e["resource"]["code"]["coding"][0]["code"] == "8310-5"]
    bad = [t for t in temps if t["unit"] == "Cel" and t["value"] > 45]
    assert not bad, f"temperatures exported as Celsius: {bad[:2]}"


def test_B23_bmi_formula_assumes_kg_but_data_is_lb(dm):
    """Seed weights are 120-220 (pounds); add_vitals divides by metres squared."""
    dm.add_vitals(patient_id=1, recorded_by_id=1, weight=180, height=175)
    bmi = dm.get_patient_vitals(1, limit=1)[0]["bmi"]
    assert bmi < 40, f"180 lb / 175 cm stored as BMI {bmi} (true value about 26.6)"


# ── Data integrity ───────────────────────────────────────────────────────

def test_B24_sqlite_foreign_keys_not_enforced(api, doctor_hdr):
    hdr, _ = doctor_hdr
    r = api.post("/api/v1/staff/patients/987654/notes", headers=hdr, json={"body": "orphan"})
    assert r.status_code in (400, 404), f"note saved for a patient that does not exist ({r.status_code})"


def test_B25_npi_validation_never_runs(dm):
    assert not dm.validate_npi("1234567890")
    try:
        uid = dm.create_user(username="dr.bad", password="Xx-123456789!", role=__import__(
            "database.models", fromlist=["UserRole"]).UserRole.DOCTOR,
            first_name="Bad", last_name="Npi", email="bad@example.org", npi="1234567890")
    except ValueError:   # refused on save, as it should be
        return
    assert dm.get_user(uid)["npi"] != "1234567890", "invalid NPI accepted on save"


# ── Launchers / config ───────────────────────────────────────────────────

def test_B26_run_web_ignores_port_argument():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    import tempfile, os
    tmp = tempfile.mkdtemp()
    env = {**os.environ, "PYTHONPATH": str(REPO), "MEDPHARM_DB_PATH": f"{tmp}/w.db"}
    proc = subprocess.Popen([sys.executable, str(REPO / "run_web.py"), str(port)],
                            cwd=tmp, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        up = False
        for _ in range(60):
            time.sleep(0.5)
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    up = True
                    break
            if proc.poll() is not None:
                break
    finally:
        proc.terminate()
        out = proc.communicate(timeout=10)[0].decode(errors="ignore")
    assert up, f"start_web.sh passes a port but run_web.py always binds 5000. Log tail: {out[-300:]}"


def test_B27_portal_runs_debugger_on_all_interfaces():
    src = (REPO / "run_web.py").read_text()
    assert 'debug=True' not in src, "run_web.py: app.run(host='0.0.0.0', debug=True)"


def test_B28_two_default_databases():
    qt = (REPO / "run_qt.py").read_text()
    inst = (REPO / "install.sh").read_text()
    assert not ("medpharm_erp.db" in qt and 'DB_PATH="${DB_DIR}/medpharm.db"' in inst), \
        "install.sh seeds data/medpharm.db; run_qt.py/run_web.py default to ./medpharm_erp.db"


def test_B29_cryptography_missing_from_requirements():
    reqs = (REPO / "requirements.txt").read_text() + (REPO / "requirements-cloud.txt").read_text()
    assert "cryptography" in reqs, \
        "security/encryption.py needs `cryptography`; no requirements file installs it"


def test_B30_portal_shows_raw_iso_timestamps(portal, dm):
    c = portal.test_client()
    r, _ = portal_login(c, "jsmith_portal", "patient123")
    assert r.status_code == 302  # control: logged in
    html = c.get("/appointments").get_data(as_text=True)
    assert not re.search(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", html), "raw ISO timestamps on Appointments page"


# ── Audit / desktop hardening (static checks) ────────────────────────────

def _callers(name):
    return [p for p in REPO.rglob("*.py")
            if not {"docs", "security", "tests"} & set(p.parts)
            and f"{name}(" in p.read_text(errors="ignore")
            and f"def {name}(" not in p.read_text(errors="ignore")]


def test_B34_activity_audit_log_is_never_written():
    assert _callers("log_action"), "db_manager.log_action() (hash-chained audit) has no callers"


def test_B35_desktop_login_has_no_lockout_or_idle_logoff():
    src = (REPO / "qt_app/dialogs/login_dialog.py").read_text()
    mw = (REPO / "qt_app/main_window.py").read_text()
    assert "Lockout" in src or "lockout" in src, "desktop login has no failed-attempt lockout"
    assert "idle" in mw.lower(), "desktop app never logs an idle user out"


def test_B36_security_controls_built_but_not_wired():
    # TOTP codes are checked through AccountManager.verify_mfa (security/accounts.py),
    # which adds replay protection and recovery codes on top of security/totp.py.
    unused = [n for n in ("flask_rate_limit", "verify_mfa", "install_phi_redaction_filter")
              if not _callers(n)]
    assert not unused, f"implemented in security/ but never used by the apps: {unused}"


def test_B37_float_money_leaves_invoice_partial_at_zero_balance(dm):
    inv_id = dm.create_invoice(1, [{"description": "Copay", "quantity": 1,
                                    "unit_price": 0.07, "total_price": 0.07}])
    dm.record_payment(inv_id, 0.01, "credit_card")
    dm.record_payment(inv_id, 0.06, "credit_card")
    inv = dm.get_invoice(inv_id)
    assert inv["status"] == "paid", f"fully paid invoice left as {inv['status']!r}, balance {inv['balance_due']!r}"

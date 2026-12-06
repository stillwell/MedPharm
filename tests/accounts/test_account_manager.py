# MedPharm ERP - Copyright (C) 2026 Enlightec Ltd.
# Licensed under the GNU General Public License v3.0 or later.
"""Account manager: adding, editing, deactivating and deleting accounts,
passwords, two-step verification (TOTP + recovery codes), and how the API,
the patient portal and the desktop app enforce them."""
import re
import sqlite3
import time

import pytest

from security.accounts import (
    AccountError, AccountHasHistoryError, AccountManager, PATIENT, RECOVERY_CODE_COUNT, STAFF,
)
from security.totp import current_totp
from tests.review.helpers import login_api, portal_login

STRONG = "Cobalt-Lantern-42"
STRONGER = "Harbor-Quartz-77!"


def _admin_id(dm):
    return next(u["id"] for u in AccountManager(dm).list_staff() if u["username"] == "admin")


def _staff_id(dm, username):
    return next(u["id"] for u in AccountManager(dm).list_staff() if u["username"] == username)


def _portal_id(dm, username):
    return next(a["id"] for a in AccountManager(dm).list_portal_accounts()
                if a["username"] == username)


def _new_staff(acc, actor, username="dr.lopez", **kw):
    fields = dict(username=username, password=STRONG, role="doctor", first_name="Ana",
                  last_name="Lopez", email=f"{username}@example.org", phone="",
                  license_number="", npi="", specialization="")
    fields.update(kw)
    return acc.create_staff(actor, **fields)


def _enroll(acc, account_type, account_id, name="x", when=None):
    """Turn on two-step verification with a code from `when` (default: a
    minute ago, so the current code is still unused). Returns (secret, codes)."""
    when = time.time() - 60 if when is None else when
    setup = acc.begin_mfa_setup(account_type, account_id, name)
    codes = acc.confirm_mfa_setup(account_type, account_id,
                                  current_totp(setup.secret, now=when), now=when)
    return setup.secret, codes


def _audit_actions(dm):
    con = sqlite3.connect(dm.db_path)
    try:
        return [r[0] for r in con.execute("SELECT action FROM audit_log")]
    finally:
        con.close()


# ── rules in security/accounts.py ────────────────────────────────────────────

def test_create_staff_validates_and_audits(dm):
    acc, admin = AccountManager(dm), _admin_id(dm)
    with pytest.raises(AccountError):
        _new_staff(acc, admin, username="x!")                   # bad username
    with pytest.raises(AccountError):
        _new_staff(acc, admin, password="short")                # weak password
    with pytest.raises(AccountError):
        _new_staff(acc, admin, username="DR.CARTER")            # taken, any case
    with pytest.raises(AccountError):
        _new_staff(acc, admin, email="james.carter@medpharm.com")   # email taken
    uid = _new_staff(acc, admin)
    user = acc.get_staff(uid)
    assert user["username"] == "dr.lopez" and user["must_change_password"]
    assert "Account: created staff account" in _audit_actions(dm)
    assert STRONG not in str(user)


def test_admin_cannot_lock_themselves_out(dm):
    acc, admin = AccountManager(dm), _admin_id(dm)
    with pytest.raises(AccountError):
        acc.update_staff(admin, admin, role="doctor")           # own role
    with pytest.raises(AccountError):
        acc.set_staff_active(admin, admin, False)               # own account
    with pytest.raises(AccountError):
        acc.delete_staff(admin, admin)
    other = _new_staff(acc, admin, role="admin")
    # With a second admin, the first can be demoted by the second...
    acc.update_staff(other, admin, role="doctor")
    # ...but the last active admin can't be.
    with pytest.raises(AccountError):
        acc.update_staff(admin, other, role="doctor")


def test_delete_refused_for_account_with_history(dm):
    acc, admin = AccountManager(dm), _admin_id(dm)
    carter = _staff_id(dm, "dr.carter")
    with pytest.raises(AccountHasHistoryError) as exc:
        acc.delete_staff(admin, carter)
    assert exc.value.references
    assert acc.get_staff(carter)
    fresh = _new_staff(acc, admin)
    acc.delete_staff(admin, fresh)
    assert acc.get_staff(fresh) is None


def test_portal_delete_refused_for_messages_and_phi_views(dm):
    from database.models import MessageThread, PHIAccessLog, SecureMessage
    acc, admin = AccountManager(dm), _admin_id(dm)
    sender = next(a for a in acc.list_portal_accounts() if a["username"] == "jsmith_portal")
    viewer = next(a for a in acc.list_portal_accounts() if a["username"] == "ewilliams_portal")
    with dm.get_session() as s:
        thread = MessageThread(patient_id=sender["patient_id"], subject="Refill question")
        s.add(thread)
        s.flush()
        s.add(SecureMessage(thread_id=thread.id, sender_type="patient",
                            sender_id=sender["id"], body_encrypted="x"))
        s.add(PHIAccessLog(actor_type="patient", actor_id=viewer["id"],
                           entity_type="patient", entity_id=viewer["patient_id"]))
    with pytest.raises(AccountHasHistoryError) as exc:
        acc.delete_portal_account(admin, sender["id"])
    assert exc.value.references.get("secure_messages") == 1
    with pytest.raises(AccountHasHistoryError) as exc:
        acc.delete_portal_account(admin, viewer["id"])
    assert exc.value.references.get("phi_access_log") == 1
    assert _portal_id(dm, "jsmith_portal") and _portal_id(dm, "ewilliams_portal")


def test_password_history_and_change(dm):
    acc, admin = AccountManager(dm), _admin_id(dm)
    uid = _new_staff(acc, admin)
    with pytest.raises(AccountError):
        acc.change_own_password(uid, "wrong", STRONGER)
    acc.change_own_password(uid, STRONG, STRONGER)
    assert not acc.get_staff(uid)["must_change_password"]
    with pytest.raises(AccountError):                           # reused
        acc.reset_staff_password(admin, uid, STRONG)


def test_totp_replay_and_recovery_codes(dm):
    acc = AccountManager(dm)
    uid = _staff_id(dm, "dr.chen")
    secret, codes = _enroll(acc, STAFF, uid)
    assert len(codes) == RECOVERY_CODE_COUNT
    now = time.time()
    code = current_totp(secret, now=now)
    assert acc.verify_mfa(STAFF, uid, code, now=now) == "totp"
    assert acc.verify_mfa(STAFF, uid, code, now=now) is None    # replay refused
    assert acc.verify_mfa(STAFF, uid, codes[0]) == "recovery"
    assert acc.verify_mfa(STAFF, uid, codes[0]) is None         # used up
    assert acc.mfa_status(STAFF, uid)["recovery_codes_left"] == RECOVERY_CODE_COUNT - 1


def test_pending_setup_does_not_replace_working_secret(dm):
    acc = AccountManager(dm)
    uid = _staff_id(dm, "dr.chen")
    secret, _ = _enroll(acc, STAFF, uid)
    acc.begin_mfa_setup(STAFF, uid, "dr.chen")                  # new phone, not confirmed
    assert acc.mfa_status(STAFF, uid)["enabled"]
    assert acc.verify_mfa(STAFF, uid, current_totp(secret)) == "totp"
    acc.cancel_mfa_setup(STAFF, uid)
    assert acc.mfa_status(STAFF, uid)["enabled"]


def test_wrong_setup_code_turns_nothing_on(dm):
    acc = AccountManager(dm)
    uid = _staff_id(dm, "dr.chen")
    acc.begin_mfa_setup(STAFF, uid, "dr.chen")
    with pytest.raises(AccountError):
        acc.confirm_mfa_setup(STAFF, uid, "000000")
    assert not acc.mfa_status(STAFF, uid)["enabled"]


# ── REST API ─────────────────────────────────────────────────────────────────

def _admin_hdr(api):
    return login_api(api, "staff", "admin", "admin123")[0]


def test_admin_endpoints_need_admin(api):
    doctor, _ = login_api(api, "staff", "dr.carter", "doctor123")
    assert api.get("/api/v1/admin/users", headers=doctor).status_code == 403
    assert api.get("/api/v1/admin/users").status_code == 401
    admin = _admin_hdr(api)
    users = api.get("/api/v1/admin/users", headers=admin).get_json()["users"]
    assert {"admin", "dr.carter"} <= {u["username"] for u in users}
    assert not any("password_hash" in u for u in users)


def test_api_create_edit_delete(api):
    admin = _admin_hdr(api)
    r = api.post("/api/v1/admin/users", headers=admin, json={
        "username": "rn.ortiz", "password": STRONG, "role": "pharmacist",
        "first_name": "Rosa", "last_name": "Ortiz", "email": "rosa@example.org"})
    assert r.status_code == 201, r.get_json()
    uid = r.get_json()["user"]["id"]
    r = api.patch(f"/api/v1/admin/users/{uid}", headers=admin, json={"last_name": "Ortiz-Diaz"})
    assert r.get_json()["user"]["last_name"] == "Ortiz-Diaz"
    assert api.patch(f"/api/v1/admin/users/{uid}", headers=admin,
                     json={"password": "x"}).status_code == 400
    assert api.delete(f"/api/v1/admin/users/{uid}", headers=admin).status_code == 200
    assert api.get(f"/api/v1/admin/users/{uid}", headers=admin).status_code == 404


def test_api_delete_with_history_is_409(api, dm):
    admin = _admin_hdr(api)
    r = api.delete(f"/api/v1/admin/users/{_staff_id(dm, 'dr.carter')}", headers=admin)
    assert r.status_code == 409 and r.get_json()["references"]


def test_deactivation_cuts_off_tokens(api, dm):
    doctor, _ = login_api(api, "staff", "dr.brooks", "doctor123")
    assert api.get("/api/v1/auth/mfa", headers=doctor).status_code == 200
    admin = _admin_hdr(api)
    uid = _staff_id(dm, "dr.brooks")
    assert api.patch(f"/api/v1/admin/users/{uid}", headers=admin,
                     json={"is_active": False}).status_code == 200
    assert api.get("/api/v1/auth/mfa", headers=doctor).status_code == 401
    r = api.post("/api/v1/auth/login/staff",
                 json={"username": "dr.brooks", "password": "doctor123"})
    assert r.status_code == 401


def test_reset_forces_password_change_and_revokes_old_tokens(api, dm):
    # No pause: a reset in the same second as the old sign-in still revokes it.
    admin = _admin_hdr(api)
    old, _ = login_api(api, "staff", "pharm.davis", "pharm123")
    uid = _staff_id(dm, "pharm.davis")
    assert api.post(f"/api/v1/admin/users/{uid}/password", headers=admin,
                    json={"password": STRONG}).status_code == 200
    assert api.get("/api/v1/auth/mfa", headers=old).status_code == 401

    hdr, body = login_api(api, "staff", "pharm.davis", STRONG)
    assert body["password_change_required"] is True
    r = api.get("/api/v1/staff/dashboard", headers=hdr)
    assert r.status_code == 403 and r.get_json()["password_change_required"]
    r = api.post("/api/v1/auth/password", headers=hdr,
                 json={"current_password": STRONG, "new_password": STRONGER})
    assert r.status_code == 200, r.get_json()
    hdr, body = login_api(api, "staff", "pharm.davis", STRONGER)
    assert body["password_change_required"] is False


def test_api_two_step_setup_login_and_removal(api, dm):
    hdr, _ = login_api(api, "staff", "dr.chen", "doctor123")
    setup = api.post("/api/v1/auth/mfa/setup", headers=hdr).get_json()
    assert setup["otpauth_uri"].startswith("otpauth://totp/")
    # The API checks against "now"; a code from 30 s ago is inside the window.
    code = current_totp(setup["secret"], now=time.time() - 30)
    r = api.post("/api/v1/auth/mfa/confirm", headers=hdr, json={"code": code})
    assert r.status_code == 200, r.get_json()
    recovery = r.get_json()["recovery_codes"]
    assert len(recovery) == RECOVERY_CODE_COUNT

    login = {"username": "dr.chen", "password": "doctor123"}
    r = api.post("/api/v1/auth/login/staff", json=login)
    assert r.status_code == 401 and r.get_json()["mfa_required"]
    r = api.post("/api/v1/auth/login/staff", json=dict(login, totp_code=code))
    assert r.status_code == 401                                 # already used
    r = api.post("/api/v1/auth/login/staff",
                 json=dict(login, totp_code=current_totp(setup["secret"])))
    assert r.status_code == 200, r.get_json()
    r = api.post("/api/v1/auth/login/staff", json=dict(login, recovery_code=recovery[0]))
    assert r.status_code == 200
    r = api.post("/api/v1/auth/login/staff", json=dict(login, recovery_code=recovery[0]))
    assert r.status_code == 401

    admin = _admin_hdr(api)
    r = api.delete(f"/api/v1/admin/users/{_staff_id(dm, 'dr.chen')}/mfa", headers=admin)
    assert r.get_json()["removed"]
    assert api.post("/api/v1/auth/login/staff", json=login).status_code == 200


def test_required_two_step_blocks_api_until_set_up(api, dm):
    admin = _admin_hdr(api)
    uid = _staff_id(dm, "dr.chen")
    api.patch(f"/api/v1/admin/users/{uid}", headers=admin, json={"mfa_required": True})
    r = api.post("/api/v1/auth/login/staff",
                 json={"username": "dr.chen", "password": "doctor123"})
    assert r.status_code == 403 and r.get_json()["mfa_enrollment_required"]


def test_portal_accounts_via_api(api, dm):
    admin = _admin_hdr(api)
    accounts = api.get("/api/v1/admin/portal-accounts", headers=admin).get_json()["accounts"]
    assert any(a["username"] == "jsmith_portal" for a in accounts)
    pid = _portal_id(dm, "ewilliams_portal")
    assert api.patch(f"/api/v1/admin/portal-accounts/{pid}", headers=admin,
                     json={"is_active": False}).status_code == 200
    r = api.post("/api/v1/auth/login/patient",
                 json={"username": "ewilliams_portal", "password": "patient123"})
    assert r.status_code == 401


# ── patient portal ───────────────────────────────────────────────────────────

def _csrf(client, path):
    page = client.get(path).get_data(as_text=True)
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', page)
    return m.group(1) if m else ""


def test_portal_reset_forces_new_password(portal, dm):
    AccountManager(dm).reset_portal_password(_admin_id(dm), _portal_id(dm, "mjohnson_portal"),
                                             STRONG)
    client = portal.test_client()
    r, _ = portal_login(client, "mjohnson_portal", STRONG)
    assert r.status_code == 302 and r.headers["Location"].endswith("/account/password")
    r = client.get("/dashboard")
    assert r.status_code == 302 and r.headers["Location"].endswith("/account/password")

    token = _csrf(client, "/account/password")
    r = client.post("/account/password", data={
        "csrf_token": token, "current_password": STRONG,
        "new_password": STRONGER, "confirm_password": "nope"})
    assert b"don&#39;t match" in r.data or b"don't match" in r.data
    r = client.post("/account/password", data={
        "csrf_token": token, "current_password": STRONG,
        "new_password": STRONGER, "confirm_password": STRONGER})
    assert r.status_code == 302 and r.headers["Location"].endswith("/dashboard")
    assert client.get("/dashboard").status_code == 200


def test_portal_password_change_page_and_link(portal):
    client = portal.test_client()
    portal_login(client, "jsmith_portal", "patient123")
    page = client.get("/profile").get_data(as_text=True)
    assert "/account/password" in page
    assert client.get("/account/password").status_code == 200
    # Without a CSRF token nothing changes.
    r = client.post("/account/password", data={
        "current_password": "patient123", "new_password": STRONGER,
        "confirm_password": STRONGER})
    assert r.status_code in (400, 403)


def test_portal_session_ends_when_account_deactivated(portal, dm):
    client = portal.test_client()
    portal_login(client, "jsmith_portal", "patient123")
    assert client.get("/dashboard").status_code == 200
    AccountManager(dm).set_portal_active(_admin_id(dm), _portal_id(dm, "jsmith_portal"), False)
    r = client.get("/dashboard")
    assert r.status_code == 302 and "/login" in r.headers["Location"]


# ── schema upgrade of an existing database ───────────────────────────────────

def test_existing_database_gets_new_columns(dm):
    acc = AccountManager(dm)
    uid = _staff_id(dm, "dr.chen")
    secret, _ = _enroll(acc, STAFF, uid)
    con = sqlite3.connect(dm.db_path)
    try:
        for table, column in (("users", "mfa_required"), ("users", "must_change_password"),
                              ("users", "tokens_valid_after"), ("users", "last_login_at"),
                              ("users", "password_changed_at"),
                              ("patient_portal_accounts", "must_change_password"),
                              ("patient_portal_accounts", "tokens_valid_after"),
                              ("patient_portal_accounts", "password_changed_at"),
                              ("mfa_secrets", "confirmed_at"), ("mfa_secrets", "last_totp_step")):
            con.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        con.commit()
    finally:
        con.close()

    from database.db_manager import DatabaseManager
    upgraded = DatabaseManager(db_path=dm.db_path)
    upgraded.init_db()
    acc = AccountManager(upgraded)
    # Two-step verification set up before the upgrade keeps working.
    assert acc.mfa_status(STAFF, uid)["enabled"]
    assert acc.verify_mfa(STAFF, uid, current_totp(secret)) == "totp"
    assert not acc.get_staff(uid)["must_change_password"]


# ── desktop widgets (offscreen) ──────────────────────────────────────────────

@pytest.fixture()
def qapp(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    qtwidgets = pytest.importorskip("PyQt6.QtWidgets")
    return qtwidgets.QApplication.instance() or qtwidgets.QApplication([])


def test_accounts_page_lists_accounts(qapp, dm):
    from qt_app.widgets.accounts_widget import AccountsWidget
    admin = AccountManager(dm).get_staff(_admin_id(dm))
    w = AccountsWidget(dm, {"id": admin["id"], "username": "admin", "role": "admin"})
    w.refresh_data()      # the main window does this when the page is opened
    names = {w.staff_table.item(r, 0).text().split()[0] for r in range(w.staff_table.rowCount())}
    assert {"admin", "dr.carter", "pharm.davis"} <= names
    assert w.portal_table.rowCount() >= 5
    # Your own row can't be deactivated or deleted.
    own = next(r for r in range(w.staff_table.rowCount())
               if w.staff_table.item(r, 0).text().startswith("admin"))
    w.staff_table.selectRow(own)
    assert not w.delete_btn.isEnabled() and not w.active_btn.isEnabled()


def test_desktop_sign_in_asks_for_code(qapp, dm):
    from qt_app.dialogs.login_dialog import LoginDialog
    acc = AccountManager(dm)
    secret, _ = _enroll(acc, STAFF, _staff_id(dm, "dr.chen"))
    dlg = LoginDialog(dm)
    dlg.username_input.setText("dr.chen")
    dlg.password_input.setText("doctor123")
    dlg.attempt_login()
    assert dlg.pages.currentIndex() == 1 and dlg.result() == 0
    dlg.code_input.setText("000000")
    dlg.verify_code()
    assert dlg.result() == 0
    dlg.code_input.setText(current_totp(secret))
    dlg.verify_code()
    assert dlg.result() == 1


def test_only_admins_get_the_accounts_page():
    src = open("qt_app/main_window.py").read()
    assert "self.NAV_ITEMS + (self.ADMIN_NAV_ITEMS if self.is_admin else [])" in src
    assert "if self.is_admin:\n            self.accounts_widget = AccountsWidget(" in src


def test_password_rules_endpoint_for_the_apps(api, dm):
    # The mobile and Windows apps show these words beside the new-password field.
    assert api.get("/api/v1/auth/password/rules").status_code == 401
    hdr, _ = login_api(api, "patient", "jsmith_portal", "patient123")
    r = api.get("/api/v1/auth/password/rules", headers=hdr)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["rules"] == AccountManager(dm).password_rules()
    assert body["min_length"] == AccountManager(dm).policy.min_length


def test_password_rules_readable_while_a_reset_is_pending(api, dm):
    admin = _admin_hdr(api)
    uid = _staff_id(dm, "pharm.davis")
    assert api.post(f"/api/v1/admin/users/{uid}/password", headers=admin,
                    json={"password": STRONG}).status_code == 200
    hdr, body = login_api(api, "staff", "pharm.davis", STRONG)
    assert body["password_change_required"] is True
    assert api.get("/api/v1/auth/password/rules", headers=hdr).status_code == 200
    assert api.get("/api/v1/staff/dashboard", headers=hdr).status_code == 403


def test_portal_account_changes_own_password_over_the_api(api, dm):
    # The flow the apps' password screen drives: change, old token stops, new password signs in.
    hdr, _ = login_api(api, "patient", "jsmith_portal", "patient123")
    r = api.post("/api/v1/auth/password", headers=hdr,
                 json={"current_password": "wrong-one", "new_password": STRONGER})
    assert r.status_code == 400 and "current password" in r.get_json()["error"]
    r = api.post("/api/v1/auth/password", headers=hdr,
                 json={"current_password": "patient123", "new_password": "short"})
    assert r.status_code == 400
    r = api.post("/api/v1/auth/password", headers=hdr,
                 json={"current_password": "patient123", "new_password": STRONGER})
    assert r.status_code == 200, r.get_json()
    assert api.get("/api/v1/patient/dashboard", headers=hdr).status_code == 401
    r = api.post("/api/v1/auth/login/patient",
                 json={"username": "jsmith_portal", "password": "patient123"})
    assert r.status_code == 401
    hdr, body = login_api(api, "patient", "jsmith_portal", STRONGER)
    assert body["password_change_required"] is False

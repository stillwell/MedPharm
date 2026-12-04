"""Checks for behaviour added while fixing the review bugs."""
from pathlib import Path

from tests.review.helpers import login_api

REPO = Path(__file__).resolve().parents[2]


def test_portal_login_posts_are_rate_limited(portal):
    client = portal.test_client()
    statuses = [client.post("/login", data={"username": "x", "password": "y"}).status_code
                for _ in range(40)]
    assert 429 in statuses, statuses
    assert client.get("/login").status_code == 200   # page loads are not counted


def test_api_login_is_rate_limited(api):
    # Default: 30 sign-in attempts per IP per minute (MEDPHARM_LOGIN_RATE_LIMIT).
    statuses = [api.post("/api/v1/auth/login/staff",
                         json={"username": "nobody", "password": "wrong"}).status_code
                for _ in range(40)]
    assert 429 in statuses, statuses


def test_staff_with_mfa_must_send_valid_code(api, dm):
    from security.encryption import encrypt_field
    from security.totp import generate_totp_secret, current_totp
    user = dm.authenticate_user("dr.carter", "doctor123")
    secret = generate_totp_secret()
    dm.enroll_mfa(account_type="staff", account_id=user.id,
                  secret_encrypted=encrypt_field(secret),
                  backup_codes_encrypted=encrypt_field("[]"))
    creds = {"username": "dr.carter", "password": "doctor123"}
    r = api.post("/api/v1/auth/login/staff", json=creds)
    assert r.status_code == 401 and r.get_json().get("mfa_required")
    r = api.post("/api/v1/auth/login/staff", json={**creds, "totp_code": "000000"})
    assert r.status_code == 401
    r = api.post("/api/v1/auth/login/staff",
                 json={**creds, "totp_code": current_totp(secret)})
    assert r.status_code == 200, r.get_json()


def test_staff_without_mfa_still_logs_in(api):
    login_api(api, "staff", "dr.carter", "doctor123")


def test_api_staff_changes_keep_a_verifiable_audit_chain(tmp_path):
    from database.db_manager import DatabaseManager
    from database.models import User, UserRole
    from security.audit import verify_audit_chain
    dm = DatabaseManager(db_path=str(tmp_path / "chain.db"))
    dm.init_db()
    with dm.get_session() as s:
        s.add(User(username="u", password_hash="x", first_name="U",
                   last_name="S", role=UserRole.ADMIN, email="u@example.org"))
    for i in range(3):
        dm.log_action(1, "API: test", "user", 1, details={"i": i})
    ok, _, msg = verify_audit_chain(dm)
    assert ok, msg


def test_installer_fails_when_qt_libraries_are_missing():
    text = (REPO / "install.sh").read_text()
    assert "Qt module: FAILED" in text
    assert "VALIDATION_ERRORS" in text and "exit 1" in text
    # ((x++)) returns non-zero from 0 and kills `set -e` scripts.
    assert "((errors++))" not in text


def test_default_database_path(monkeypatch, tmp_path):
    from database import paths
    monkeypatch.setenv("MEDPHARM_DB_PATH", str(tmp_path / "x.db"))
    assert paths.default_db_path() == str(tmp_path / "x.db")

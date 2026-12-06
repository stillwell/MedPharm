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
MedPharm ERP - REST API Routes
JSON API endpoints for Android and mobile clients.
"""

from flask import Blueprint, request, jsonify, g, current_app

from api.auth import (
    create_token, decode_token, account_is_active,
    token_required, patient_required, staff_required, roles_required
)
from database.models import CLAIM_ADJUDICATOR_ROLES
from database.db_manager import ClaimAlreadyOpenError
from security.lockout import LockoutTracker, AccountLockedError
from security.phi import log_phi_access, PHIAccessReason
from security.rate_limit import AppScopedLimiter, flask_rate_limit, login_rate_capacity
from security.accounts import (
    AccountManager, AccountError, AccountHasHistoryError, STAFF, PATIENT,
)

api_bp = Blueprint("api", __name__, url_prefix="/api/v1")

_auth_limiter = AppScopedLimiter()


def _auth_rate_limit(scope: str):
    return flask_rate_limit(_auth_limiter, scope=scope,
                            capacity=login_rate_capacity(), window_seconds=60)


def _accounts() -> AccountManager:
    return AccountManager(g.db_manager, current_app.config.get("SECURITY_CONFIG"))


def _mfa_failure(account_type: str, account_id: int, data: dict):
    """Return an error response when the account has MFA enrolled and the
    request lacks a valid ``totp_code`` (an authenticator code, or one of the
    account's recovery codes); return None when sign-in may go on."""
    accounts = _accounts()
    if not accounts.mfa_status(account_type, account_id)["enabled"]:
        return None
    code = str(data.get("totp_code", "") or data.get("recovery_code", "") or "")
    if not code:
        return jsonify({"error": "MFA code required", "mfa_required": True}), 401
    if not accounts.verify_mfa(account_type, account_id, code):
        return jsonify({"error": "Invalid MFA code", "mfa_required": True}), 401
    return None


_api_lockout: LockoutTracker | None = None


def _api_lockout_tracker() -> LockoutTracker:
    global _api_lockout
    if _api_lockout is None:
        cfg = current_app.config.get("SECURITY_CONFIG")
        if cfg is None:
            _api_lockout = LockoutTracker()
        else:
            _api_lockout = LockoutTracker(
                threshold=cfg.lockout_threshold,
                window_seconds=cfg.lockout_window_seconds,
                lockout_seconds=cfg.lockout_duration_seconds,
            )
    return _api_lockout


def _record_login_attempt(username: str, *, account_type: str,
                          successful: bool) -> None:
    if successful:
        return
    try:
        g.db_manager.record_failed_login(
            username=username, account_type=account_type,
            ip=request.remote_addr or "",
            user_agent=request.headers.get("User-Agent", "")[:255],
            reason="bad_credentials",
        )
    except Exception:
        pass


@api_bp.after_request
def audit_staff_changes(response):
    """Write every successful change a staff member makes through the API to
    the hash-chained audit log (db_manager.log_action)."""
    if (request.method in ("POST", "PUT", "PATCH", "DELETE")
            and response.status_code < 400
            and getattr(g, "current_user_type", None) == "staff"):
        try:
            args = request.view_args or {}
            entity_key = next(iter(args), "")
            g.db_manager.log_action(
                user_id=g.current_user_id,
                action="API: " + (request.endpoint or "").split(".")[-1].replace("_", " "),
                entity_type=entity_key.removesuffix("_id"),
                entity_id=args.get(entity_key),
                details={"method": request.method, "path": request.path},
                ip=request.remote_addr or "",
                user_agent=request.headers.get("User-Agent", "")[:255],
            )
        except Exception:
            current_app.logger.exception("Audit log write failed")
    return response


# ── Health Check ──────────────────────────────────────────────────────────────

@api_bp.route("/health", methods=["GET"])
def health_check():
    return jsonify({"status": "ok", "service": "MedPharm ERP API", "version": "1.7.6", "copyright": "\u00a9 2026 Enlightec Ltd."})


# ── Authentication ────────────────────────────────────────────────────────────

@api_bp.route("/auth/login/patient", methods=["POST"])
@_auth_rate_limit("api-login")
def patient_login():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body required"}), 400
    username = data.get("username", "").strip()
    password = data.get("password", "")
    if not username or not password:
        return jsonify({"error": "Username and password required"}), 400

    tracker = _api_lockout_tracker()
    key = f"api-patient:{username.lower()}"
    try:
        tracker.assert_not_locked(key)
    except AccountLockedError as exc:
        return jsonify({
            "error": "Account temporarily locked",
            "retry_after_seconds": exc.retry_after,
        }), 429

    account = g.db_manager.authenticate_portal(username, password)
    if not account:
        tracker.record_failure(key)
        _record_login_attempt(username, account_type="patient", successful=False)
        return jsonify({"error": "Invalid credentials"}), 401
    mfa_error = _mfa_failure("patient", account["id"], data)
    if mfa_error:
        if data.get("totp_code") or data.get("recovery_code"):
            tracker.record_failure(key)
        return mfa_error
    tracker.record_success(key)

    patient = g.db_manager.get_portal_patient(account["id"])
    patient_name = patient["full_name"] if patient else username

    access_token = create_token(
        user_type="patient", user_id=account["id"],
        patient_id=account["patient_id"], username=account["username"],
        name=patient_name
    )
    refresh_token = create_token(
        user_type="patient", user_id=account["id"],
        patient_id=account["patient_id"], username=account["username"],
        name=patient_name, is_refresh=True
    )
    return jsonify({
        "access_token": access_token,
        "refresh_token": refresh_token,
        "user": {
            "id": account["id"],
            "patient_id": account["patient_id"],
            "username": account["username"],
            "name": patient_name,
            "type": "patient",
        },
        "password_change_required": g.db_manager.must_change_password(
            "patient", account["id"]),
    })


@api_bp.route("/auth/login/staff", methods=["POST"])
@_auth_rate_limit("api-login")
def staff_login():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body required"}), 400
    username = data.get("username", "").strip()
    password = data.get("password", "")
    if not username or not password:
        return jsonify({"error": "Username and password required"}), 400

    tracker = _api_lockout_tracker()
    key = f"api-staff:{username.lower()}"
    try:
        tracker.assert_not_locked(key)
    except AccountLockedError as exc:
        return jsonify({
            "error": "Account temporarily locked",
            "retry_after_seconds": exc.retry_after,
        }), 429

    user = g.db_manager.authenticate_user(username, password)
    if not user:
        tracker.record_failure(key)
        _record_login_attempt(username, account_type="staff", successful=False)
        return jsonify({"error": "Invalid credentials"}), 401
    mfa_error = _mfa_failure("staff", user.id, data)
    if mfa_error:
        if data.get("totp_code") or data.get("recovery_code"):
            tracker.record_failure(key)
            _record_login_attempt(username, account_type="staff", successful=False)
        return mfa_error
    tracker.record_success(key)
    accounts = _accounts()
    if (accounts.mfa_required_for(user)
            and not accounts.mfa_status(STAFF, user.id)["enabled"]):
        return jsonify({
            "error": "This account needs two-step verification. Set it up by signing in "
                     "to the MedPharm desktop app first.",
            "mfa_enrollment_required": True,
        }), 403
    accounts.record_staff_login(user.id)

    access_token = create_token(
        user_type="staff", user_id=user.id,
        username=user.username, role=user.role.value,
        name=user.full_name
    )
    refresh_token = create_token(
        user_type="staff", user_id=user.id,
        username=user.username, role=user.role.value,
        name=user.full_name, is_refresh=True
    )
    return jsonify({
        "access_token": access_token,
        "refresh_token": refresh_token,
        "user": {
            "id": user.id,
            "username": user.username,
            "role": user.role.value,
            "name": user.full_name,
            "type": "staff",
        },
        "password_change_required": bool(user.must_change_password),
    })


# ── Own account: password and two-step verification ──────────────────────────

def _json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@api_bp.route("/auth/password", methods=["POST"])
@token_required
def change_own_password():
    """Change the signed-in account's password. Every other token for the
    account stops working; sign in again with the new password."""
    data = _json_body()
    current, new = data.get("current_password", ""), data.get("new_password", "")
    if not current or not new:
        return jsonify({"error": "current_password and new_password are required"}), 400
    try:
        if g.current_user_type == "staff":
            _accounts().change_own_password(g.current_user_id, current, new)
        else:
            _accounts().change_own_portal_password(g.current_user_id, current, new)
    except AccountError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"message": "Password changed. Sign in again with the new password."})


@api_bp.route("/auth/password/rules", methods=["GET"])
@token_required
def my_password_rules():
    """What a new password needs, in words the apps show beside the field.
    Readable while a clinic-set temporary password is still in place."""
    accounts = _accounts()
    return jsonify({"rules": accounts.password_rules(),
                    "min_length": accounts.policy.min_length})


@api_bp.route("/auth/mfa", methods=["GET"])
@staff_required
def my_mfa_status():
    return jsonify(_accounts().mfa_status(STAFF, g.current_user_id))


@api_bp.route("/auth/mfa/setup", methods=["POST"])
@staff_required
def my_mfa_setup():
    """Start setting up an authenticator app. Returns the secret and an
    otpauth:// link; nothing changes until /auth/mfa/confirm sees a code."""
    user = g.db_manager.get_user(g.current_user_id)
    setup = _accounts().begin_mfa_setup(STAFF, g.current_user_id, user["username"])
    return jsonify({"secret": setup.secret, "otpauth_uri": setup.uri})


@api_bp.route("/auth/mfa/confirm", methods=["POST"])
@staff_required
def my_mfa_confirm():
    code = str(_json_body().get("code", "") or "")
    try:
        codes = _accounts().confirm_mfa_setup(STAFF, g.current_user_id, code,
                                              actor_id=g.current_user_id)
    except AccountError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"enabled": True, "recovery_codes": codes})


def _reauth(data) -> bool:
    user = g.db_manager.get_user(g.current_user_id)
    return bool(user and g.db_manager.authenticate_user(user["username"],
                                                        data.get("password", "")))


@api_bp.route("/auth/mfa/recovery-codes", methods=["POST"])
@staff_required
def my_mfa_recovery_codes():
    data = _json_body()
    if not _reauth(data):
        return jsonify({"error": "Password required"}), 401
    try:
        codes = _accounts().regenerate_recovery_codes(STAFF, g.current_user_id,
                                                      actor_id=g.current_user_id)
    except AccountError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"recovery_codes": codes})


@api_bp.route("/auth/mfa", methods=["DELETE"])
@staff_required
def my_mfa_disable():
    data = _json_body()
    accounts = _accounts()
    if not _reauth(data):
        return jsonify({"error": "Password required"}), 401
    user = g.db_manager.get_user(g.current_user_id)
    if accounts.mfa_required_for(accounts.get_staff(g.current_user_id)):
        return jsonify({"error": "Two-step verification is required for this account"}), 403
    if not accounts.verify_mfa(STAFF, g.current_user_id, str(data.get("code", "") or "")):
        return jsonify({"error": "Invalid MFA code", "mfa_required": True}), 401
    accounts.disable_mfa(g.current_user_id, STAFF, user["id"])
    return jsonify({"enabled": False})


# ── Account manager (administrators) ─────────────────────────────────────────

_STAFF_FIELDS = ("username", "first_name", "last_name", "email", "phone", "role",
                 "license_number", "npi", "specialization", "mfa_required")


def _account_error(exc: AccountError):
    if isinstance(exc, AccountHasHistoryError):
        return jsonify({"error": str(exc), "references": exc.references}), 409
    message = str(exc)
    status = 404 if "no longer exists" in message else 400
    return jsonify({"error": message}), status


@api_bp.route("/admin/users", methods=["GET"])
@roles_required("admin")
def admin_list_users():
    include_inactive = request.args.get("include_inactive", "true").lower() != "false"
    return jsonify({"users": _accounts().list_staff(include_inactive=include_inactive)})


@api_bp.route("/admin/users", methods=["POST"])
@roles_required("admin")
def admin_create_user():
    data = _json_body()
    fields = {k: data[k] for k in _STAFF_FIELDS if k in data}
    for required in ("username", "first_name", "last_name", "email", "role"):
        fields.setdefault(required, "")
    try:
        user_id = _accounts().create_staff(
            g.current_user_id, password=str(data.get("password", "") or ""),
            must_change_password=bool(data.get("must_change_password", True)), **fields)
    except AccountError as exc:
        return _account_error(exc)
    return jsonify({"user": _accounts().get_staff(user_id)}), 201


@api_bp.route("/admin/users/<int:user_id>", methods=["GET"])
@roles_required("admin")
def admin_get_user(user_id):
    user = _accounts().get_staff(user_id)
    if not user:
        return jsonify({"error": "Not found"}), 404
    return jsonify({"user": user})


@api_bp.route("/admin/users/<int:user_id>", methods=["PUT", "PATCH"])
@roles_required("admin")
def admin_update_user(user_id):
    data = _json_body()
    if "password" in data:
        return jsonify({"error": "Use POST /admin/users/<id>/password to set a password"}), 400
    accounts = _accounts()
    try:
        fields = {k: data[k] for k in _STAFF_FIELDS if k in data}
        if fields:
            accounts.update_staff(g.current_user_id, user_id, **fields)
        if "is_active" in data:
            accounts.set_staff_active(g.current_user_id, user_id, bool(data["is_active"]))
        if not fields and "is_active" not in data and not accounts.get_staff(user_id):
            raise AccountError("That account no longer exists.")
    except AccountError as exc:
        return _account_error(exc)
    return jsonify({"user": accounts.get_staff(user_id)})


@api_bp.route("/admin/users/<int:user_id>", methods=["DELETE"])
@roles_required("admin")
def admin_delete_user(user_id):
    try:
        _accounts().delete_staff(g.current_user_id, user_id)
    except AccountError as exc:
        return _account_error(exc)
    return jsonify({"deleted": True})


@api_bp.route("/admin/users/<int:user_id>/password", methods=["POST"])
@roles_required("admin")
def admin_reset_password(user_id):
    data = _json_body()
    try:
        _accounts().reset_staff_password(
            g.current_user_id, user_id, str(data.get("password", "") or ""),
            must_change=bool(data.get("must_change_password", True)))
    except AccountError as exc:
        return _account_error(exc)
    return jsonify({"user": _accounts().get_staff(user_id)})


@api_bp.route("/admin/users/<int:user_id>/mfa", methods=["DELETE"])
@roles_required("admin")
def admin_remove_mfa(user_id):
    accounts = _accounts()
    if not accounts.get_staff(user_id):
        return jsonify({"error": "Not found"}), 404
    removed = accounts.disable_mfa(g.current_user_id, STAFF, user_id)
    return jsonify({"removed": removed, "user": accounts.get_staff(user_id)})


@api_bp.route("/admin/portal-accounts", methods=["GET"])
@roles_required("admin")
def admin_list_portal_accounts():
    include_inactive = request.args.get("include_inactive", "true").lower() != "false"
    return jsonify({"accounts": _accounts().list_portal_accounts(include_inactive)})


@api_bp.route("/admin/portal-accounts/<int:account_id>", methods=["PUT", "PATCH"])
@roles_required("admin")
def admin_update_portal_account(account_id):
    data = _json_body()
    if "is_active" not in data:
        return jsonify({"error": "Only is_active can be changed"}), 400
    try:
        _accounts().set_portal_active(g.current_user_id, account_id, bool(data["is_active"]))
    except AccountError as exc:
        return _account_error(exc)
    account = next((a for a in _accounts().list_portal_accounts() if a["id"] == account_id),
                   None)
    return jsonify({"account": account})


@api_bp.route("/admin/portal-accounts/<int:account_id>/password", methods=["POST"])
@roles_required("admin")
def admin_reset_portal_password(account_id):
    data = _json_body()
    try:
        _accounts().reset_portal_password(
            g.current_user_id, account_id, str(data.get("password", "") or ""),
            must_change=bool(data.get("must_change_password", True)))
    except AccountError as exc:
        return _account_error(exc)
    return jsonify({"reset": True})


@api_bp.route("/admin/portal-accounts/<int:account_id>", methods=["DELETE"])
@roles_required("admin")
def admin_delete_portal_account(account_id):
    try:
        _accounts().delete_portal_account(g.current_user_id, account_id)
    except AccountError as exc:
        return _account_error(exc)
    return jsonify({"deleted": True})


@api_bp.route("/auth/refresh", methods=["POST"])
def refresh_token():
    data = request.get_json(silent=True)
    if not data or "refresh_token" not in data:
        return jsonify({"error": "Refresh token required"}), 400

    payload = decode_token(data["refresh_token"])
    if not payload or payload.get("typ") != "refresh":
        return jsonify({"error": "Invalid or expired refresh token"}), 401
    if not account_is_active(payload):
        return jsonify({"error": "Invalid or expired refresh token"}), 401

    access_token = create_token(
        user_type=payload["user_type"], user_id=payload["user_id"],
        patient_id=payload.get("patient_id"), username=payload.get("username", ""),
        role=payload.get("role", ""), name=payload.get("name", "")
    )
    return jsonify({"access_token": access_token})


@api_bp.route("/auth/register", methods=["POST"])
@_auth_rate_limit("api-register")
def patient_register():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body required"}), 400

    required = ["first_name", "last_name", "dob", "ssn_last4", "username", "email", "password"]
    missing = [f for f in required if not data.get(f)]
    if missing:
        return jsonify({"error": f"Missing required fields: {', '.join(missing)}"}), 400

    from security.passwords import validate_password, PasswordPolicy, PasswordPolicyError
    cfg = current_app.config.get("SECURITY_CONFIG")
    policy = PasswordPolicy(min_length=cfg.password_min_length if cfg else 12)
    try:
        validate_password(data["password"], policy=policy, username=data.get("username", ""))
    except PasswordPolicyError as exc:
        return jsonify({"error": f"Password rejected: {exc}"}), 400

    from datetime import date
    try:
        dob = date.fromisoformat(data["dob"])
    except ValueError:
        return jsonify({"error": "Invalid date format. Use YYYY-MM-DD"}), 400

    patient_id = g.db_manager.verify_patient_identity(
        data["first_name"].strip(), data["last_name"].strip(),
        dob, data["ssn_last4"].strip()
    )
    if not patient_id:
        return jsonify({"error": "Identity verification failed. Contact the office."}), 400

    if g.db_manager.portal_username_taken(data["username"]):
        return jsonify({"error": "That username is taken. Please choose another."}), 400
    try:
        account_id = g.db_manager.create_portal_account(
            patient_id, data["username"].strip(),
            data["password"], data["email"].strip()
        )
        return jsonify({"message": "Account created successfully", "account_id": account_id}), 201
    except Exception:
        current_app.logger.exception("Portal registration failed")
        return jsonify({"error": "Registration failed. The username may already be taken."}), 400


# ── Patient Dashboard ─────────────────────────────────────────────────────────

@api_bp.route("/patient/dashboard", methods=["GET"])
@patient_required
def patient_dashboard():
    patient_id = g.current_patient_id
    prescriptions = g.db_manager.get_prescriptions_by_patient(patient_id)
    active_rx = [rx for rx in prescriptions if rx["status"] == "active"]
    invoices = g.db_manager.get_patient_invoices(patient_id)
    outstanding = sum(
        inv["balance_due"] for inv in invoices
        if inv["status"] in ("sent", "partial", "overdue")
    )
    appointments = g.db_manager.get_appointments(patient_id=patient_id)
    upcoming, _ = g.db_manager.split_upcoming(appointments)

    return jsonify({
        "active_prescriptions": len(active_rx),
        "upcoming_appointments": len(upcoming),
        "outstanding_balance": float(outstanding),
        "recent_prescriptions": active_rx[:5],
        "next_appointments": upcoming[:5],
        "recent_invoices": invoices[:5],
    })


# ── Patient Profile ───────────────────────────────────────────────────────────

@api_bp.route("/patient/profile", methods=["GET"])
@patient_required
def get_patient_profile():
    patient = g.db_manager.get_patient_full(g.current_patient_id)
    if not patient:
        return jsonify({"error": "Patient not found"}), 404
    insurance = g.db_manager.get_patient_insurance(g.current_patient_id)
    allergies = g.db_manager.get_patient_allergies(g.current_patient_id)
    return jsonify({
        "patient": patient,
        "insurance": insurance,
        "allergies": allergies,
    })


@api_bp.route("/patient/profile", methods=["PUT"])
@patient_required
def update_patient_profile():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body required"}), 400
    allowed = ["email", "phone", "address", "city", "state", "zip_code"]
    updates = {k: v.strip() for k, v in data.items() if k in allowed and isinstance(v, str)}
    if not updates:
        return jsonify({"error": "No valid fields to update"}), 400
    g.db_manager.update_patient(g.current_patient_id, **updates)
    return jsonify({"message": "Profile updated successfully"})


# ── Prescriptions ─────────────────────────────────────────────────────────────

@api_bp.route("/patient/prescriptions", methods=["GET"])
@patient_required
def patient_prescriptions():
    rxs = g.db_manager.get_prescriptions_by_patient(g.current_patient_id)
    status_filter = request.args.get("status")
    if status_filter:
        rxs = [r for r in rxs if r["status"] == status_filter]
    return jsonify({"prescriptions": rxs})


@api_bp.route("/patient/prescriptions/<int:rx_id>", methods=["GET"])
@patient_required
def patient_prescription_detail(rx_id):
    rx = g.db_manager.get_prescription(rx_id)
    if not rx or rx["patient_id"] != g.current_patient_id:
        return jsonify({"error": "Prescription not found"}), 404
    return jsonify({"prescription": rx})


@api_bp.route("/patient/prescriptions/<int:rx_id>/refill", methods=["POST"])
@patient_required
def patient_request_refill(rx_id):
    rx = g.db_manager.get_prescription(rx_id)
    if not rx or rx["patient_id"] != g.current_patient_id:
        return jsonify({"error": "Prescription not found"}), 404
    refilled = False
    for item in rx.get("items", []):
        if item["refills_remaining"] > 0 and g.db_manager.refill_prescription_item(item["id"]):
            refilled = True
    if refilled:
        return jsonify({"message": "Refill request submitted successfully"})
    return jsonify({"error": "This prescription can't be refilled. Please contact your pharmacy."}), 400


# ── Billing ───────────────────────────────────────────────────────────────────

@api_bp.route("/patient/billing", methods=["GET"])
@patient_required
def patient_billing():
    invoices = g.db_manager.get_patient_invoices(g.current_patient_id)
    payments = g.db_manager.get_payment_history(patient_id=g.current_patient_id)
    outstanding = sum(
        inv["balance_due"] for inv in invoices
        if inv["status"] in ("sent", "partial", "overdue")
    )
    return jsonify({
        "invoices": invoices,
        "payments": payments[:20],
        "outstanding_balance": float(outstanding),
    })


@api_bp.route("/patient/billing/<int:invoice_id>", methods=["GET"])
@patient_required
def patient_invoice_detail(invoice_id):
    inv = g.db_manager.get_invoice(invoice_id)
    if not inv or inv["patient_id"] != g.current_patient_id:
        return jsonify({"error": "Invoice not found"}), 404
    return jsonify({"invoice": inv})


@api_bp.route("/patient/billing/<int:invoice_id>/pay", methods=["POST"])
@patient_required
def patient_pay_invoice(invoice_id):
    inv = g.db_manager.get_invoice(invoice_id)
    if not inv or inv["patient_id"] != g.current_patient_id:
        return jsonify({"error": "Invoice not found"}), 404

    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body required"}), 400

    try:
        amount = float(data.get("amount", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid amount"}), 400

    method = g.db_manager.patient_payment_method(data.get("payment_method", "credit_card"))
    if not method:
        return jsonify({"error": "Pay by card or bank transfer. Insurance, cash and "
                                 "check payments are recorded by the office."}), 400
    if amount <= 0 or amount > inv["balance_due"]:
        return jsonify({"error": "Invalid payment amount"}), 400

    try:
        payment_id = g.db_manager.record_payment(
            invoice_id=invoice_id, amount=amount,
            payment_method=method,
            portal_account_id=g.current_user_id,
            notes="Payment via MedPharm Android app"
        )
        return jsonify({"message": "Payment processed successfully", "payment_id": payment_id})
    except Exception:
        current_app.logger.exception("Patient payment failed")
        return jsonify({"error": "Payment failed. Please try again or contact the office."}), 400


# ── Medical Records ───────────────────────────────────────────────────────────

@api_bp.route("/patient/records", methods=["GET"])
@patient_required
def patient_records():
    record_type = request.args.get("type")
    records = g.db_manager.get_patient_records(g.current_patient_id, record_type)
    return jsonify({"records": records})


# ── Appointments ──────────────────────────────────────────────────────────────

@api_bp.route("/patient/appointments", methods=["GET"])
@patient_required
def patient_appointments():
    appts = g.db_manager.get_appointments(patient_id=g.current_patient_id)
    status_filter = request.args.get("status")
    if status_filter:
        appts = [a for a in appts if a["status"] == status_filter]
    return jsonify({"appointments": appts})


# ── Medications ───────────────────────────────────────────────────────────────

@api_bp.route("/patient/medications", methods=["GET"])
@patient_required
def patient_medications():
    rxs = g.db_manager.get_prescriptions_by_patient(g.current_patient_id)
    active_meds = []
    for rx in rxs:
        if rx["status"] == "active":
            for item in rx.get("items", []):
                med = g.db_manager.get_medication(item["medication_id"])
                if med:
                    active_meds.append({
                        **med, **item,
                        "prescriber_name": rx["prescriber_name"]
                    })
    return jsonify({"medications": active_meds})


@api_bp.route("/medications/search", methods=["GET"])
@token_required
def search_medications():
    """Paginated medication search.

    Query params:
        q          — substring matched against brand_name / generic_name / NDC
        drug_class — substring against drug_class
        schedule   — DEA schedule (II, III, IV, V)
        form       — DrugForm enum value
        page       — 1-indexed page number (default 1)
        page_size  — page size, capped at 200 (default 50)

    Response includes pagination metadata so clients can page through the
    full result set rather than blowing up on the 300k-row catalogue
    after a full FDA NDC bulk load.
    """
    query = request.args.get("q", "")
    drug_class = request.args.get("drug_class", "")
    schedule = request.args.get("schedule", "")
    form = request.args.get("form", "")
    try:
        page = max(int(request.args.get("page", 1)), 1)
        page_size = min(max(int(request.args.get("page_size", 50)), 1), 200)
    except ValueError:
        return jsonify({"error": "page and page_size must be integers"}), 400
    offset = (page - 1) * page_size
    result = g.db_manager.search_medications(
        query=query, drug_class=drug_class, schedule=schedule, form=form,
        limit=page_size, offset=offset, include_total=True,
    )
    total = result.get("total", 0)
    return jsonify({
        "medications": result["medications"],
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": (total + page_size - 1) // page_size if page_size else 0,
    })


@api_bp.route("/medications/<int:med_id>", methods=["GET"])
@token_required
def get_medication(med_id):
    med = g.db_manager.get_medication(med_id)
    if not med:
        return jsonify({"error": "Medication not found"}), 404
    return jsonify({"medication": med})


# ── Notifications ─────────────────────────────────────────────────────────────

@api_bp.route("/patient/notifications", methods=["GET"])
@patient_required
def patient_notifications():
    patient_id = g.current_patient_id
    notifications = []

    invoices = g.db_manager.get_patient_invoices(patient_id)
    for inv in invoices:
        if inv["status"] == "overdue":
            notifications.append({
                "type": "danger",
                "title": "Overdue Invoice",
                "message": f"Invoice {inv['invoice_number']} is overdue",
                "invoice_id": inv["id"],
            })
        elif inv["status"] in ("sent", "partial"):
            notifications.append({
                "type": "warning",
                "title": "Outstanding Balance",
                "message": f"Invoice {inv['invoice_number']} has balance ${inv['balance_due']:.2f}",
                "invoice_id": inv["id"],
            })

    appts = g.db_manager.get_appointments(patient_id=patient_id)
    for a in appts:
        if a["status"] in ("scheduled", "confirmed"):
            notifications.append({
                "type": "info",
                "title": "Upcoming Appointment",
                "message": f"Appointment on {a['scheduled_datetime']}",
                "appointment_id": a["id"],
            })

    return jsonify({"count": len(notifications), "notifications": notifications[:20]})


# ── Staff Endpoints ───────────────────────────────────────────────────────────

@api_bp.route("/staff/dashboard", methods=["GET"])
@staff_required
def staff_dashboard():
    stats = g.db_manager.get_dashboard_stats()
    recent = g.db_manager.get_recent_activity(limit=10)
    return jsonify({"stats": stats, "recent_activity": recent})


@api_bp.route("/staff/patients", methods=["GET"])
@log_phi_access(entity_type="patient", reason=PHIAccessReason.TREATMENT)
@staff_required
def staff_patients():
    query = request.args.get("q", "")
    page = request.args.get("page", 1, type=int)
    if query:
        patients = g.db_manager.search_patients(query)
        return jsonify({"patients": patients, "total": len(patients)})
    patients, total = g.db_manager.get_all_patients(page=page)
    return jsonify({"patients": patients, "total": total, "page": page})


@api_bp.route("/staff/patients/<int:patient_id>", methods=["GET"])
@log_phi_access(entity_type="patient", reason=PHIAccessReason.TREATMENT)
@staff_required
def staff_patient_detail(patient_id):
    patient = g.db_manager.get_patient_full(patient_id)
    if not patient:
        return jsonify({"error": "Patient not found"}), 404
    vitals = g.db_manager.get_patient_vitals(patient_id)
    records = g.db_manager.get_patient_records(patient_id)
    return jsonify({"patient": patient, "vitals": vitals, "records": records})


@api_bp.route("/staff/appointments", methods=["GET"])
@log_phi_access(entity_type="appointment", reason=PHIAccessReason.TREATMENT)
@staff_required
def staff_appointments():
    date_str = request.args.get("date")
    provider_id = request.args.get("provider_id", type=int)
    if date_str:
        from datetime import date as dt_date
        try:
            target_date = dt_date.fromisoformat(date_str)
        except ValueError:
            return jsonify({"error": "Invalid date format"}), 400
        appts = g.db_manager.get_appointments(
            provider_id=provider_id, date_from=target_date, date_to=target_date)
    else:
        appts = g.db_manager.get_appointments(provider_id=provider_id)
    return jsonify({"appointments": appts})


@api_bp.route("/staff/prescriptions", methods=["GET"])
@log_phi_access(entity_type="prescription", reason=PHIAccessReason.TREATMENT)
@staff_required
def staff_prescriptions():
    patient_id = request.args.get("patient_id", type=int)
    if patient_id:
        rxs = g.db_manager.get_prescriptions_by_patient(patient_id)
    else:
        rxs = []
    return jsonify({"prescriptions": rxs})


@api_bp.route("/staff/analytics/revenue", methods=["GET"])
@staff_required
def staff_revenue():
    revenue = g.db_manager.get_revenue_by_month()
    return jsonify({"revenue": revenue})


@api_bp.route("/staff/analytics/top-medications", methods=["GET"])
@staff_required
def staff_top_medications():
    meds = g.db_manager.get_top_medications()
    return jsonify({"medications": meds})


@api_bp.route("/staff/analytics/demographics", methods=["GET"])
@staff_required
def staff_demographics():
    demographics = g.db_manager.get_patient_demographics()
    return jsonify({"demographics": demographics})


# ── Insurance Claims ──────────────────────────────────────────────────────

@api_bp.route("/patient/insurance/claims", methods=["GET"])
@patient_required
def patient_insurance_claims():
    claims = g.db_manager.get_insurance_claims(patient_id=g.current_patient_id)
    return jsonify({"claims": claims})


@api_bp.route("/patient/insurance/claims", methods=["POST"])
@patient_required
def patient_submit_claim():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body required"}), 400

    required = ["invoice_id", "insurance_id"]
    missing = [f for f in required if f not in data]
    if missing:
        return jsonify({"error": f"Missing fields: {', '.join(missing)}"}), 400

    inv = g.db_manager.get_invoice(data["invoice_id"])
    if not inv or inv["patient_id"] != g.current_patient_id:
        return jsonify({"error": "Invoice not found"}), 404

    insurance = g.db_manager.get_patient_insurance(g.current_patient_id)
    ins_ids = [i["id"] for i in insurance]
    if data["insurance_id"] not in ins_ids:
        return jsonify({"error": "Insurance not found for this patient"}), 404

    # Find copay for the selected insurance
    selected_ins = next((i for i in insurance if i["id"] == data["insurance_id"]), None)
    copay = selected_ins["copay_amount"] if selected_ins else 0

    try:
        claim_id = g.db_manager.submit_insurance_claim(
            invoice_id=data["invoice_id"],
            insurance_id=data["insurance_id"],
            patient_id=g.current_patient_id,
            claimed_amount=inv["balance_due"],
            copay_amount=copay,
            notes=data.get("notes", "Submitted via MedPharm mobile app")
        )
        return jsonify({"message": "Insurance claim submitted", "claim_id": claim_id}), 201
    except ClaimAlreadyOpenError as exc:
        return jsonify({"error": str(exc)}), 409
    except Exception:
        current_app.logger.exception("Insurance claim submission failed")
        return jsonify({"error": "Claim could not be submitted. Please contact the office."}), 400


@api_bp.route("/patient/insurance", methods=["GET"])
@patient_required
def patient_insurance():
    insurance = g.db_manager.get_patient_insurance(g.current_patient_id)
    return jsonify({"insurance": insurance})


@api_bp.route("/staff/insurance/claims", methods=["GET"])
@log_phi_access(entity_type="insurance_claim", reason=PHIAccessReason.TREATMENT)
@staff_required
def staff_insurance_claims():
    patient_id = request.args.get("patient_id", type=int)
    claims = g.db_manager.get_insurance_claims(patient_id=patient_id)
    return jsonify({"claims": claims})


@api_bp.route("/staff/insurance/claims/<int:claim_id>/process", methods=["POST"])
@roles_required(*CLAIM_ADJUDICATOR_ROLES)
def staff_process_claim(claim_id):
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Request body required"}), 400
    try:
        approved = float(data.get("approved_amount", 0))
        copay = float(data.get("copay_amount", 0))
        deductible = float(data.get("deductible", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "Amounts must be numbers"}), 400
    result = g.db_manager.process_insurance_payment(claim_id, approved, copay, deductible)
    if "error" in result:
        return jsonify(result), 404 if result["error"] == "Claim not found" else 409
    return jsonify(result)


# ── Symptoms & Conditions Reference ──────────────────────────────────────

@api_bp.route("/reference/symptoms", methods=["GET"])
@token_required
def search_symptoms():
    query = request.args.get("q", "")
    body_system = request.args.get("body_system", "")
    symptoms = g.db_manager.search_symptoms(query=query, body_system=body_system)
    return jsonify({"symptoms": symptoms})


@api_bp.route("/reference/symptoms/body-systems", methods=["GET"])
@token_required
def get_body_systems():
    systems = g.db_manager.get_all_body_systems()
    return jsonify({"body_systems": systems})


@api_bp.route("/reference/conditions", methods=["GET"])
@token_required
def search_conditions():
    query = request.args.get("q", "")
    category = request.args.get("category", "")
    conditions = g.db_manager.search_conditions(query=query, category=category)
    return jsonify({"conditions": conditions})


@api_bp.route("/reference/conditions/categories", methods=["GET"])
@token_required
def get_condition_categories():
    categories = g.db_manager.get_all_condition_categories()
    return jsonify({"categories": categories})


# ── Secure Messaging ─────────────────────────────────────────────────────
#
# Patients and clinical staff correspond through encrypted threads. The
# thread-level resource is shared; perspective (who is "me") is resolved
# from the bearer token. Message bodies are Fernet-encrypted at rest.

@api_bp.route("/patient/messages", methods=["GET"])
@patient_required
def patient_list_threads():
    threads = g.db_manager.get_message_threads(
        patient_id=g.current_patient_id, reader_type="patient")
    return jsonify({"threads": threads})


@api_bp.route("/patient/messages", methods=["POST"])
@patient_required
def patient_create_thread():
    data = request.get_json(silent=True) or {}
    subject = (data.get("subject") or "").strip()
    body = (data.get("body") or "").strip()
    provider_id = data.get("provider_id")
    if not subject or not body:
        return jsonify({"error": "Subject and body required"}), 400
    thread_id = g.db_manager.create_message_thread(
        patient_id=g.current_patient_id,
        provider_id=provider_id if provider_id else None,
        subject=subject)
    g.db_manager.post_secure_message(
        thread_id=thread_id, sender_type="patient",
        sender_id=g.current_user_id, body_plain=body)
    return jsonify({"thread_id": thread_id}), 201


@api_bp.route("/patient/messages/<int:thread_id>", methods=["GET"])
@patient_required
def patient_get_thread(thread_id):
    thread = g.db_manager.get_message_thread(thread_id)
    if not thread or thread["patient_id"] != g.current_patient_id:
        return jsonify({"error": "Thread not found"}), 404
    messages = g.db_manager.get_thread_messages(thread_id)
    g.db_manager.mark_messages_read(thread_id, reader_type="patient")
    return jsonify({"thread": thread, "messages": messages})


@api_bp.route("/patient/messages/<int:thread_id>/reply", methods=["POST"])
@patient_required
def patient_reply_thread(thread_id):
    thread = g.db_manager.get_message_thread(thread_id)
    if not thread or thread["patient_id"] != g.current_patient_id:
        return jsonify({"error": "Thread not found"}), 404
    if thread["is_closed"]:
        return jsonify({"error": "Thread is closed"}), 400
    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "Body required"}), 400
    msg_id = g.db_manager.post_secure_message(
        thread_id=thread_id, sender_type="patient",
        sender_id=g.current_user_id, body_plain=body)
    return jsonify({"message_id": msg_id}), 201


@api_bp.route("/patient/messages/providers", methods=["GET"])
@patient_required
def patient_available_providers():
    return jsonify({"providers": g.db_manager.get_providers()})


@api_bp.route("/staff/messages", methods=["GET"])
@log_phi_access(entity_type="message_thread", reason=PHIAccessReason.TREATMENT)
@staff_required
def staff_list_threads():
    patient_id = request.args.get("patient_id", type=int)
    threads = g.db_manager.get_message_threads(
        patient_id=patient_id, reader_type="staff")
    return jsonify({"threads": threads})


@api_bp.route("/staff/messages/<int:thread_id>", methods=["GET"])
@log_phi_access(entity_type="message_thread", reason=PHIAccessReason.TREATMENT,
                extract_entity_id=lambda kw, _r: kw.get("thread_id"))
@staff_required
def staff_get_thread(thread_id):
    thread = g.db_manager.get_message_thread(thread_id)
    if not thread:
        return jsonify({"error": "Thread not found"}), 404
    messages = g.db_manager.get_thread_messages(thread_id)
    g.db_manager.mark_messages_read(thread_id, reader_type="staff")
    return jsonify({"thread": thread, "messages": messages})


@api_bp.route("/staff/messages/<int:thread_id>/reply", methods=["POST"])
@staff_required
def staff_reply_thread(thread_id):
    thread = g.db_manager.get_message_thread(thread_id)
    if not thread:
        return jsonify({"error": "Thread not found"}), 404
    if thread["is_closed"]:
        return jsonify({"error": "Thread is closed"}), 400
    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "Body required"}), 400
    msg_id = g.db_manager.post_secure_message(
        thread_id=thread_id, sender_type="staff",
        sender_id=g.current_user_id, body_plain=body)
    return jsonify({"message_id": msg_id}), 201


@api_bp.route("/staff/messages/<int:thread_id>/close", methods=["POST"])
@staff_required
def staff_close_thread(thread_id):
    if not g.db_manager.close_message_thread(thread_id):
        return jsonify({"error": "Thread not found"}), 404
    return jsonify({"status": "closed"})


# ── Private provider notes ───────────────────────────────────────────────
#
# Only the authoring staff member can read, modify, or delete their own
# notes. No route here returns another provider's notes, and the DB layer
# enforces author_id match as a second line of defence.

@api_bp.route("/staff/patients/<int:patient_id>/notes", methods=["GET"])
@log_phi_access(entity_type="patient", reason=PHIAccessReason.TREATMENT)
@staff_required
def staff_list_notes(patient_id):
    notes = g.db_manager.list_provider_notes(
        patient_id=patient_id, author_id=g.current_user_id)
    return jsonify({"notes": notes})


@api_bp.route("/staff/patients/<int:patient_id>/notes", methods=["POST"])
@staff_required
def staff_create_note(patient_id):
    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"error": "Body required"}), 400
    if not g.db_manager.get_patient(patient_id):
        return jsonify({"error": "Patient not found"}), 404
    note_id = g.db_manager.create_provider_note(
        patient_id=patient_id, author_id=g.current_user_id,
        body_plain=body, is_pinned=bool(data.get("is_pinned")))
    return jsonify({"note_id": note_id}), 201


@api_bp.route("/staff/notes/<int:note_id>", methods=["GET"])
@log_phi_access(entity_type="clinical_note", reason=PHIAccessReason.TREATMENT,
                extract_entity_id=lambda kw, _r: kw.get("note_id"))
@staff_required
def staff_get_note(note_id):
    note = g.db_manager.get_provider_note(note_id, author_id=g.current_user_id)
    if not note:
        return jsonify({"error": "Note not found"}), 404
    return jsonify({"note": note})


@api_bp.route("/staff/notes/<int:note_id>", methods=["PUT"])
@staff_required
def staff_update_note(note_id):
    data = request.get_json(silent=True) or {}
    body = data.get("body")
    if body is not None:
        body = body.strip()
        if not body:
            return jsonify({"error": "Body cannot be empty"}), 400
    ok = g.db_manager.update_provider_note(
        note_id, author_id=g.current_user_id,
        body_plain=body, is_pinned=data.get("is_pinned"))
    if not ok:
        return jsonify({"error": "Note not found"}), 404
    return jsonify({"status": "updated"})


@api_bp.route("/staff/notes/<int:note_id>", methods=["DELETE"])
@staff_required
def staff_delete_note(note_id):
    if not g.db_manager.delete_provider_note(note_id, author_id=g.current_user_id):
        return jsonify({"error": "Note not found"}), 404
    return jsonify({"status": "deleted"})

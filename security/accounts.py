# MedPharm ERP - Medical & Pharmaceutical Management System
# Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
# Author: Robert Andrew Stillwell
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
Account manager: the rules for adding, editing, deactivating and deleting
staff and patient-portal accounts, setting passwords, and two-step
verification (TOTP authenticator apps with one-time recovery codes).

The desktop Accounts page and the /api/v1/admin/users endpoints both call
this module, so the two always apply the same rules:

* Passwords follow the password policy (MEDPHARM_PWD_MIN_LEN, upper, lower,
  digit, symbol, not one of the last MEDPHARM_PWD_HISTORY passwords).
* An administrator can't deactivate, delete or demote their own account,
  and the last active administrator can't be removed.
* An account that has clinical or audit history can't be deleted (the
  records must be kept); deactivate it instead.
* Setting or resetting a password, deactivating an account or removing its
  two-step verification cuts off every API token issued before.
* Every change is written to the hash-chained audit log. Passwords, TOTP
  secrets and recovery codes never are.

HIPAA: § 164.308(a)(3)(ii)(C) and (a)(4) (granting, changing and ending
workforce access), § 164.312(a)(1) (unique user identification and access
control) and § 164.312(d) (person or entity authentication).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import string
from dataclasses import dataclass

from sqlalchemy import func, select

from database.models import (
    Base, User, UserRole, PatientPortalAccount, Patient, PasswordHistory,
    MFASecret, PHIAccessLog, SecureMessage, PatientDocument, _naive_utc_now,
)
from security.config import load_security_config
from security.encryption import encrypt_field, decrypt_field
from security.passwords import (
    PasswordPolicy, PasswordPolicyError, validate_password, hash_password,
)
from security.totp import generate_totp_secret, generate_totp_uri, matching_totp_step
from werkzeug.security import check_password_hash

STAFF = "staff"
PATIENT = "patient"

ROLE_LABELS = {
    "admin": "Administrator",
    "doctor": "Doctor",
    "psychiatrist": "Psychiatrist",
    "pharmacist": "Pharmacist",
}

RECOVERY_CODE_COUNT = 10
_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,49}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_EDITABLE_STAFF_FIELDS = (
    "username", "first_name", "last_name", "email", "phone", "role",
    "license_number", "npi", "specialization", "mfa_required",
)


class AccountError(ValueError):
    """A change the rules refuse. The message is safe to show a user."""


class AccountHasHistoryError(AccountError):
    """Deleting would orphan records that must be kept."""

    def __init__(self, message: str, references: dict[str, int]):
        super().__init__(message)
        self.references = references


# ── helpers ──────────────────────────────────────────────────────────────────

def generate_password(length: int = 16) -> str:
    """A random password that satisfies the default policy."""
    length = max(length, 12)
    symbols = "!@#$%^&*-_=+?"
    alphabet = string.ascii_letters + string.digits + symbols
    while True:
        pw = [secrets.choice(string.ascii_uppercase), secrets.choice(string.ascii_lowercase),
              secrets.choice(string.digits), secrets.choice(symbols)]
        pw += [secrets.choice(alphabet) for _ in range(length - 4)]
        secrets.SystemRandom().shuffle(pw)
        candidate = "".join(pw)
        if not re.search(r"(.)\1{3,}", candidate):
            return candidate


def _normalize_recovery_code(code: str) -> str:
    return re.sub(r"[\s-]", "", code or "").lower()


def _hash_recovery_code(code: str) -> str:
    return hashlib.sha256(_normalize_recovery_code(code).encode("utf-8")).hexdigest()


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """Ten one-time codes like ``k7m2p-x9q4r`` (about 50 bits each)."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"   # no 0/o, 1/l/i
    codes = set()
    while len(codes) < count:
        raw = "".join(secrets.choice(alphabet) for _ in range(10))
        codes.add(f"{raw[:5]}-{raw[5:]}")
    return sorted(codes)


def format_secret(secret: str) -> str:
    """Group a base32 secret in fours for typing into an authenticator app."""
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


def _iso(dt):
    return dt.isoformat() if dt else None


@dataclass
class MfaSetup:
    secret: str
    uri: str

    @property
    def secret_display(self) -> str:
        return format_secret(self.secret)


# ── the service ──────────────────────────────────────────────────────────────

class AccountManager:
    def __init__(self, db_manager, config=None):
        self.db = db_manager
        self.cfg = config or load_security_config()

    # policy ---------------------------------------------------------------
    @property
    def policy(self) -> PasswordPolicy:
        return PasswordPolicy(min_length=self.cfg.password_min_length,
                              history_size=self.cfg.password_history)

    def password_rules(self) -> str:
        p = self.policy
        return (f"At least {p.min_length} characters with an uppercase letter, a lowercase "
                f"letter, a digit and a symbol. Not one of the last {p.history_size} passwords.")

    def mfa_required_for(self, user: User | dict) -> bool:
        flag = user.get("mfa_required") if isinstance(user, dict) else user.mfa_required
        return bool(flag) or bool(self.cfg.require_mfa_for_staff)

    def _audit(self, actor_id, action, entity_type, entity_id, details=None):
        try:
            self.db.log_action(actor_id, action, entity_type, entity_id, details=details or {})
        except Exception:   # never lose the change because the audit write failed
            import logging
            logging.getLogger(__name__).exception("audit write failed")

    # listing --------------------------------------------------------------
    def _mfa_rows(self, session, account_type):
        rows = session.query(MFASecret).filter(
            MFASecret.account_type == account_type,
            MFASecret.confirmed_at.isnot(None)).all()
        return {r.account_id: r for r in rows}

    def _recovery_hashes(self, row: MFASecret | None) -> list[str]:
        if not row or not row.backup_codes_json:
            return []
        try:
            data = json.loads(decrypt_field(row.backup_codes_json) or "[]")
        except Exception:
            return []
        return [h for h in data if isinstance(h, str) and len(h) == 64]

    def _staff_dict(self, user: User, mfa: MFASecret | None) -> dict:
        return {
            "id": user.id, "username": user.username, "role": user.role.value,
            "role_label": ROLE_LABELS.get(user.role.value, user.role.value.title()),
            "first_name": user.first_name, "last_name": user.last_name,
            "full_name": user.full_name, "email": user.email, "phone": user.phone,
            "license_number": user.license_number, "npi": user.npi,
            "specialization": user.specialization,
            "is_active": bool(user.is_active),
            "must_change_password": bool(user.must_change_password),
            "mfa_required": bool(user.mfa_required),
            "mfa_enabled": mfa is not None,
            "mfa_enrolled_at": _iso(mfa.confirmed_at) if mfa else None,
            "recovery_codes_left": len(self._recovery_hashes(mfa)) if mfa else 0,
            "created_at": _iso(user.created_at),
            "last_login_at": _iso(user.last_login_at),
            "password_changed_at": _iso(user.password_changed_at),
        }

    def list_staff(self, include_inactive: bool = True) -> list[dict]:
        with self.db.get_session() as s:
            q = s.query(User)
            if not include_inactive:
                q = q.filter(User.is_active == True)  # noqa: E712
            mfa = self._mfa_rows(s, STAFF)
            users = q.order_by(func.lower(User.last_name), func.lower(User.first_name)).all()
            return [self._staff_dict(u, mfa.get(u.id)) for u in users]

    def get_staff(self, user_id: int) -> dict | None:
        with self.db.get_session() as s:
            u = s.get(User, user_id)
            if not u:
                return None
            return self._staff_dict(u, self._mfa_rows(s, STAFF).get(u.id))

    def list_portal_accounts(self, include_inactive: bool = True) -> list[dict]:
        with self.db.get_session() as s:
            q = s.query(PatientPortalAccount, Patient).join(
                Patient, Patient.id == PatientPortalAccount.patient_id)
            if not include_inactive:
                q = q.filter(PatientPortalAccount.is_active == True)  # noqa: E712
            mfa = self._mfa_rows(s, PATIENT)
            out = []
            for acct, pat in q.order_by(func.lower(Patient.last_name)).all():
                out.append({
                    "id": acct.id, "username": acct.username, "email": acct.email,
                    "patient_id": pat.id, "patient_name": pat.full_name,
                    "is_active": bool(acct.is_active),
                    "must_change_password": bool(acct.must_change_password),
                    "mfa_enabled": acct.id in mfa,
                    "last_login_at": _iso(acct.last_login),
                    "created_at": _iso(acct.created_at),
                    "password_changed_at": _iso(acct.password_changed_at),
                })
            return out

    # validation -------------------------------------------------------------
    def _check_username(self, s, username: str, model, exclude_id=None) -> str:
        username = (username or "").strip()
        if not _USERNAME_RE.match(username):
            raise AccountError("Usernames are 3-50 characters: letters, digits, dot, dash or "
                               "underscore, starting with a letter or digit.")
        q = s.query(model.id).filter(func.lower(model.username) == username.lower())
        if exclude_id is not None:
            q = q.filter(model.id != exclude_id)
        if q.first():
            raise AccountError(f"The username {username} is already taken.")
        return username

    def _check_email(self, s, email: str, exclude_id=None) -> str:
        email = (email or "").strip()
        if not _EMAIL_RE.match(email):
            raise AccountError("Enter a valid email address.")
        q = s.query(User.id).filter(func.lower(User.email) == email.lower())
        if exclude_id is not None:
            q = q.filter(User.id != exclude_id)
        if q.first():
            raise AccountError(f"Another account already uses {email}.")
        return email

    @staticmethod
    def _check_role(role) -> UserRole:
        value = role.value if isinstance(role, UserRole) else str(role or "").strip().lower()
        try:
            return UserRole(value)
        except ValueError:
            raise AccountError(f"Unknown role {role!r}. Choose admin, doctor, "
                               "psychiatrist or pharmacist.") from None

    @staticmethod
    def _check_npi(s, npi, exclude_id=None):
        from database.db_manager import DatabaseManager
        if npi in (None, ""):
            return None
        if not DatabaseManager.validate_npi(npi):
            raise AccountError("That NPI isn't valid (10 digits that pass the CMS check).")
        npi = DatabaseManager.normalize_npi(npi)
        q = s.query(User.id).filter(User.npi == npi)
        if exclude_id is not None:
            q = q.filter(User.id != exclude_id)
        if q.first():
            raise AccountError("Another account already has that NPI.")
        return npi

    @staticmethod
    def _active_admins(s, exclude_id=None) -> int:
        q = s.query(func.count(User.id)).filter(User.role == UserRole.ADMIN,
                                                User.is_active == True)  # noqa: E712
        if exclude_id is not None:
            q = q.filter(User.id != exclude_id)
        return q.scalar() or 0

    def _validate_new_password(self, password: str, username: str,
                               history: list[str]) -> None:
        try:
            validate_password(password, self.policy, username=username,
                              history_hashes=history)
        except PasswordPolicyError as exc:
            raise AccountError(str(exc)) from None

    @staticmethod
    def _history(s, account_type, account_id, current_hash, keep) -> list[str]:
        rows = (s.query(PasswordHistory.password_hash)
                 .filter_by(account_type=account_type, account_id=account_id)
                 .order_by(PasswordHistory.changed_at.desc(), PasswordHistory.id.desc())
                 .limit(keep).all())
        hashes = [r[0] for r in rows]
        if current_hash and current_hash not in hashes:
            hashes.insert(0, current_hash)
        return hashes[:max(keep, 1)]

    def _store_password(self, s, account, account_type, password, must_change):
        now = _naive_utc_now()
        account.password_hash = hash_password(password)
        account.password_changed_at = now
        account.must_change_password = bool(must_change)
        account.tokens_valid_after = now
        s.add(PasswordHistory(account_type=account_type, account_id=account.id,
                              password_hash=account.password_hash, changed_at=now))
        s.flush()
        stale = (s.query(PasswordHistory)
                  .filter_by(account_type=account_type, account_id=account.id)
                  .order_by(PasswordHistory.changed_at.desc(), PasswordHistory.id.desc())
                  .offset(max(self.policy.history_size, 1)).all())
        for row in stale:
            s.delete(row)

    # staff accounts -------------------------------------------------------
    def create_staff(self, actor_id: int | None, *, username: str, password: str,
                     role, first_name: str, last_name: str, email: str,
                     phone: str = "", license_number: str = "", npi: str = "",
                     specialization: str = "", must_change_password: bool = True,
                     mfa_required: bool = False) -> int:
        first_name, last_name = (first_name or "").strip(), (last_name or "").strip()
        if not first_name or not last_name:
            raise AccountError("First and last name are required.")
        with self.db.get_session() as s:
            username = self._check_username(s, username, User)
            email = self._check_email(s, email)
            role = self._check_role(role)
            npi = self._check_npi(s, npi)
            self._validate_new_password(password, username, [])
            user = User(username=username, password_hash="!", role=role,
                        first_name=first_name, last_name=last_name, email=email,
                        phone=(phone or "").strip() or None,
                        license_number=(license_number or "").strip() or None,
                        npi=npi, specialization=(specialization or "").strip() or None,
                        is_active=True, mfa_required=bool(mfa_required))
            s.add(user)
            s.flush()
            self._store_password(s, user, STAFF, password, must_change_password)
            user_id = user.id
        self._audit(actor_id, "Account: created staff account", "user", user_id,
                    {"username": username, "role": role.value,
                     "must_change_password": bool(must_change_password),
                     "mfa_required": bool(mfa_required)})
        return user_id

    def update_staff(self, actor_id: int | None, user_id: int, **fields) -> dict:
        unknown = set(fields) - set(_EDITABLE_STAFF_FIELDS)
        if unknown:
            raise AccountError(f"These fields can't be changed here: {', '.join(sorted(unknown))}.")
        changed = {}
        with self.db.get_session() as s:
            user = s.get(User, user_id)
            if not user:
                raise AccountError("That account no longer exists.")
            if "username" in fields and fields["username"] != user.username:
                changed["username"] = self._check_username(s, fields["username"], User, user_id)
            if "email" in fields and (fields["email"] or "").strip() != user.email:
                changed["email"] = self._check_email(s, fields["email"], user_id)
            for name in ("first_name", "last_name"):
                if name in fields:
                    value = (fields[name] or "").strip()
                    if not value:
                        raise AccountError("First and last name are required.")
                    if value != getattr(user, name):
                        changed[name] = value
            for name in ("phone", "license_number", "specialization"):
                if name in fields:
                    value = (fields[name] or "").strip() or None
                    if value != getattr(user, name):
                        changed[name] = value
            if "npi" in fields:
                npi = self._check_npi(s, fields["npi"], user_id)
                if npi != user.npi:
                    changed["npi"] = npi
            if "role" in fields:
                role = self._check_role(fields["role"])
                if role != user.role:
                    if actor_id == user_id:
                        raise AccountError("You can't change your own role. Ask another "
                                           "administrator.")
                    if (user.role == UserRole.ADMIN and user.is_active
                            and self._active_admins(s, exclude_id=user_id) == 0):
                        raise AccountError("This is the last active administrator. Make another "
                                           "account an administrator first.")
                    changed["role"] = role
            if "mfa_required" in fields and bool(fields["mfa_required"]) != bool(user.mfa_required):
                changed["mfa_required"] = bool(fields["mfa_required"])
            for name, value in changed.items():
                setattr(user, name, value)
        if changed:
            details = {k: (v.value if isinstance(v, UserRole) else v) for k, v in changed.items()}
            self._audit(actor_id, "Account: edited staff account", "user", user_id,
                        {"changed": sorted(details), **{k: details[k] for k in
                         ("username", "role", "mfa_required") if k in details}})
        return self.get_staff(user_id)

    def set_staff_active(self, actor_id: int | None, user_id: int, active: bool) -> None:
        with self.db.get_session() as s:
            user = s.get(User, user_id)
            if not user:
                raise AccountError("That account no longer exists.")
            if bool(user.is_active) == bool(active):
                return
            if not active:
                if actor_id == user_id:
                    raise AccountError("You can't deactivate your own account.")
                if user.role == UserRole.ADMIN and self._active_admins(s, exclude_id=user_id) == 0:
                    raise AccountError("This is the last active administrator and can't be "
                                       "deactivated.")
                user.tokens_valid_after = _naive_utc_now()
            user.is_active = bool(active)
            username = user.username
        self._audit(actor_id, "Account: reactivated staff account" if active
                    else "Account: deactivated staff account", "user", user_id,
                    {"username": username})

    @staticmethod
    def _references(s, table: str, row_id: int) -> dict[str, int]:
        """Rows in other tables that point at ``table.id == row_id``."""
        counts: dict[str, int] = {}
        for t in Base.metadata.sorted_tables:
            for fk in t.foreign_keys:
                if fk.column.table.name == table and fk.column.name == "id":
                    n = s.execute(select(func.count()).select_from(t)
                                  .where(fk.parent == row_id)).scalar() or 0
                    if n:
                        counts[t.name] = counts.get(t.name, 0) + n
        return counts

    @staticmethod
    def _describe(references: dict[str, int]) -> str:
        names = {
            "audit_log": "audit entries", "prescriptions": "prescriptions",
            "diagnoses": "diagnoses", "medical_records": "medical records",
            "appointments": "appointments", "vitals": "vitals",
            "provider_notes": "private notes", "message_threads": "message threads",
            "secure_messages": "messages", "phi_access_log": "record views",
            "payments": "payments", "patient_documents": "documents",
        }
        parts = [f"{n} {names.get(t, t.replace('_', ' '))}" for t, n in sorted(references.items())]
        return ", ".join(parts)

    def delete_staff(self, actor_id: int | None, user_id: int) -> None:
        with self.db.get_session() as s:
            user = s.get(User, user_id)
            if not user:
                raise AccountError("That account no longer exists.")
            if actor_id == user_id:
                raise AccountError("You can't delete your own account.")
            if (user.role == UserRole.ADMIN and user.is_active
                    and self._active_admins(s, exclude_id=user_id) == 0):
                raise AccountError("This is the last active administrator and can't be deleted.")
            refs = self._references(s, "users", user_id)
            views = s.query(func.count(PHIAccessLog.id)).filter(
                PHIAccessLog.actor_type == STAFF, PHIAccessLog.actor_id == user_id).scalar()
            if views:
                refs["phi_access_log"] = views
            sent = s.query(func.count(SecureMessage.id)).filter(
                SecureMessage.sender_type == STAFF, SecureMessage.sender_id == user_id).scalar()
            if sent:
                refs["secure_messages"] = sent
            docs = s.query(func.count(PatientDocument.id)).filter(
                PatientDocument.uploaded_by_id == user_id).scalar()
            if docs:
                refs["patient_documents"] = docs
            if refs:
                raise AccountHasHistoryError(
                    f"{user.username} has history that must be kept ({self._describe(refs)}), "
                    "so the account can't be deleted. Deactivate it instead.", refs)
            username = user.username
            s.query(MFASecret).filter_by(account_type=STAFF, account_id=user_id).delete()
            s.query(PasswordHistory).filter_by(account_type=STAFF, account_id=user_id).delete()
            s.delete(user)
        self._audit(actor_id, "Account: deleted staff account", "user", user_id,
                    {"username": username})

    def reset_staff_password(self, actor_id: int | None, user_id: int, new_password: str,
                             must_change: bool = True) -> None:
        with self.db.get_session() as s:
            user = s.get(User, user_id)
            if not user:
                raise AccountError("That account no longer exists.")
            history = self._history(s, STAFF, user_id, user.password_hash,
                                    self.policy.history_size)
            self._validate_new_password(new_password, user.username, history)
            self._store_password(s, user, STAFF, new_password, must_change)
            username = user.username
        self._audit(actor_id, "Account: reset staff password", "user", user_id,
                    {"username": username, "must_change_password": bool(must_change)})

    def change_own_password(self, user_id: int, current_password: str,
                            new_password: str) -> None:
        with self.db.get_session() as s:
            user = s.get(User, user_id)
            if not user or not user.is_active:
                raise AccountError("That account no longer exists.")
            if not check_password_hash(user.password_hash, current_password or ""):
                raise AccountError("Your current password isn't right.")
            if new_password == current_password:
                raise AccountError("Choose a password you haven't used before.")
            history = self._history(s, STAFF, user_id, user.password_hash,
                                    self.policy.history_size)
            self._validate_new_password(new_password, user.username, history)
            self._store_password(s, user, STAFF, new_password, must_change=False)
        self._audit(user_id, "Account: changed own password", "user", user_id)

    def record_staff_login(self, user_id: int) -> None:
        with self.db.get_session() as s:
            user = s.get(User, user_id)
            if user:
                user.last_login_at = _naive_utc_now()

    # patient portal accounts ------------------------------------------------
    def set_portal_active(self, actor_id: int | None, account_id: int, active: bool) -> None:
        with self.db.get_session() as s:
            acct = s.get(PatientPortalAccount, account_id)
            if not acct:
                raise AccountError("That portal account no longer exists.")
            if bool(acct.is_active) == bool(active):
                return
            acct.is_active = bool(active)
            if not active:
                acct.tokens_valid_after = _naive_utc_now()
            username = acct.username
        self._audit(actor_id, "Account: reactivated portal account" if active
                    else "Account: deactivated portal account", "portal_account", account_id,
                    {"username": username})

    def reset_portal_password(self, actor_id: int | None, account_id: int, new_password: str,
                              must_change: bool = True) -> None:
        with self.db.get_session() as s:
            acct = s.get(PatientPortalAccount, account_id)
            if not acct:
                raise AccountError("That portal account no longer exists.")
            history = self._history(s, PATIENT, account_id, acct.password_hash,
                                    self.policy.history_size)
            self._validate_new_password(new_password, acct.username, history)
            self._store_password(s, acct, PATIENT, new_password, must_change)
            username = acct.username
        self._audit(actor_id, "Account: reset portal password", "portal_account", account_id,
                    {"username": username, "must_change_password": bool(must_change)})

    def change_own_portal_password(self, account_id: int, current_password: str,
                                   new_password: str) -> None:
        with self.db.get_session() as s:
            acct = s.get(PatientPortalAccount, account_id)
            if not acct or not acct.is_active:
                raise AccountError("That account no longer exists.")
            if not check_password_hash(acct.password_hash, current_password or ""):
                raise AccountError("Your current password isn't right.")
            if new_password == current_password:
                raise AccountError("Choose a password you haven't used before.")
            history = self._history(s, PATIENT, account_id, acct.password_hash,
                                    self.policy.history_size)
            self._validate_new_password(new_password, acct.username, history)
            self._store_password(s, acct, PATIENT, new_password, must_change=False)
            username = acct.username
        self._audit(None, "Account: portal user changed own password", "portal_account",
                    account_id, {"username": username})

    def portal_must_change_password(self, account_id: int) -> bool:
        with self.db.get_session() as s:
            acct = s.get(PatientPortalAccount, account_id)
            return bool(acct and acct.must_change_password)

    def delete_portal_account(self, actor_id: int | None, account_id: int) -> None:
        """Delete a portal sign-in. The patient's chart is never touched."""
        with self.db.get_session() as s:
            acct = s.get(PatientPortalAccount, account_id)
            if not acct:
                raise AccountError("That portal account no longer exists.")
            refs = self._references(s, "patient_portal_accounts", account_id)
            # Messages a patient sent and PHI they viewed point back at the
            # portal account by (type, id) rather than by foreign key.
            sent = s.query(func.count(SecureMessage.id)).filter(
                SecureMessage.sender_type == PATIENT,
                SecureMessage.sender_id == account_id).scalar()
            if sent:
                refs["secure_messages"] = sent
            views = s.query(func.count(PHIAccessLog.id)).filter(
                PHIAccessLog.actor_type == PATIENT, PHIAccessLog.actor_id == account_id).scalar()
            if views:
                refs["phi_access_log"] = views
            if refs:
                raise AccountHasHistoryError(
                    f"{acct.username} has history that must be kept ({self._describe(refs)}), "
                    "so the portal account can't be deleted. Deactivate it instead.", refs)
            username, patient_id = acct.username, acct.patient_id
            s.query(MFASecret).filter_by(account_type=PATIENT, account_id=account_id).delete()
            s.query(PasswordHistory).filter_by(account_type=PATIENT,
                                               account_id=account_id).delete()
            s.delete(acct)
        self._audit(actor_id, "Account: deleted portal account", "portal_account", account_id,
                    {"username": username, "patient_id": patient_id})

    # two-step verification --------------------------------------------------
    def mfa_status(self, account_type: str, account_id: int) -> dict:
        with self.db.get_session() as s:
            row = s.query(MFASecret).filter(
                MFASecret.account_type == account_type, MFASecret.account_id == account_id,
                MFASecret.confirmed_at.isnot(None)).first()
            if not row:
                return {"enabled": False, "recovery_codes_left": 0,
                        "enrolled_at": None, "last_used_at": None}
            return {"enabled": True, "recovery_codes_left": len(self._recovery_hashes(row)),
                    "enrolled_at": _iso(row.confirmed_at), "last_used_at": _iso(row.last_used_at)}

    def begin_mfa_setup(self, account_type: str, account_id: int,
                        account_name: str) -> MfaSetup:
        """Start (or restart) a set-up. The new secret only takes effect once
        confirm_mfa_setup sees a code from it; any existing one keeps working
        until then."""
        secret = generate_totp_secret()
        with self.db.get_session() as s:
            s.query(MFASecret).filter(
                MFASecret.account_type == account_type, MFASecret.account_id == account_id,
                MFASecret.confirmed_at.is_(None)).delete(synchronize_session=False)
            s.add(MFASecret(account_type=account_type, account_id=account_id,
                            secret_encrypted=encrypt_field(secret)))
        return MfaSetup(secret=secret, uri=generate_totp_uri(secret, account_name))

    def confirm_mfa_setup(self, account_type: str, account_id: int, code: str,
                          actor_id: int | None = None, now: float | None = None) -> list[str]:
        """Check a code from the pending secret; on success it replaces any
        earlier secret and the new recovery codes are returned (once)."""
        with self.db.get_session() as s:
            pending = s.query(MFASecret).filter(
                MFASecret.account_type == account_type, MFASecret.account_id == account_id,
                MFASecret.confirmed_at.is_(None)).order_by(MFASecret.id.desc()).first()
            if not pending:
                raise AccountError("Start the set-up again; there is no pending secret.")
            step = matching_totp_step(decrypt_field(pending.secret_encrypted) or "", code,
                                      now=now)
            if step is None:
                raise AccountError("That code doesn't match. Check the time on the phone and "
                                   "enter the current 6-digit code.")
            s.query(MFASecret).filter(
                MFASecret.account_type == account_type, MFASecret.account_id == account_id,
                MFASecret.id != pending.id).delete(synchronize_session=False)
            codes = generate_recovery_codes()
            pending.backup_codes_json = encrypt_field(
                json.dumps([_hash_recovery_code(c) for c in codes]))
            pending.confirmed_at = _naive_utc_now()
            pending.enrolled_at = pending.confirmed_at
            pending.last_totp_step = step
        self._audit(actor_id if actor_id is not None else
                    (account_id if account_type == STAFF else None),
                    "Account: two-step verification turned on",
                    "user" if account_type == STAFF else "portal_account", account_id)
        return codes

    def cancel_mfa_setup(self, account_type: str, account_id: int) -> None:
        with self.db.get_session() as s:
            s.query(MFASecret).filter(
                MFASecret.account_type == account_type, MFASecret.account_id == account_id,
                MFASecret.confirmed_at.is_(None)).delete(synchronize_session=False)

    def disable_mfa(self, actor_id: int | None, account_type: str, account_id: int) -> bool:
        model = User if account_type == STAFF else PatientPortalAccount
        with self.db.get_session() as s:
            n = s.query(MFASecret).filter_by(account_type=account_type,
                                             account_id=account_id).delete()
            acct = s.get(model, account_id)
            if acct is not None and n:
                acct.tokens_valid_after = _naive_utc_now()
        if n:
            self._audit(actor_id, "Account: two-step verification removed",
                        "user" if account_type == STAFF else "portal_account", account_id)
        return bool(n)

    def regenerate_recovery_codes(self, account_type: str, account_id: int,
                                  actor_id: int | None = None) -> list[str]:
        with self.db.get_session() as s:
            row = s.query(MFASecret).filter(
                MFASecret.account_type == account_type, MFASecret.account_id == account_id,
                MFASecret.confirmed_at.isnot(None)).first()
            if not row:
                raise AccountError("Two-step verification isn't on for this account.")
            codes = generate_recovery_codes()
            row.backup_codes_json = encrypt_field(
                json.dumps([_hash_recovery_code(c) for c in codes]))
        self._audit(actor_id if actor_id is not None else account_id,
                    "Account: new recovery codes",
                    "user" if account_type == STAFF else "portal_account", account_id)
        return codes

    def verify_mfa(self, account_type: str, account_id: int, code: str,
                   now: float | None = None) -> str | None:
        """Check a sign-in code. Returns "totp" or "recovery" when it's good
        (a recovery code is used up), None otherwise. A TOTP code that was
        already accepted is refused, so an overheard code can't be replayed."""
        code = (code or "").strip()
        if not code:
            return None
        with self.db.get_session() as s:
            row = s.query(MFASecret).filter(
                MFASecret.account_type == account_type, MFASecret.account_id == account_id,
                MFASecret.confirmed_at.isnot(None)).with_for_update().first()
            if not row:
                return None
            digits = code.replace(" ", "")
            if digits.isdigit():
                step = matching_totp_step(decrypt_field(row.secret_encrypted) or "", digits,
                                          now=now)
                if step is None or (row.last_totp_step is not None
                                    and step <= row.last_totp_step):
                    return None
                row.last_totp_step = step
                row.last_used_at = _naive_utc_now()
                return "totp"
            hashes = self._recovery_hashes(row)
            wanted = _hash_recovery_code(code)
            match = next((h for h in hashes if hmac.compare_digest(h, wanted)), None)
            if match is None:
                return None
            hashes.remove(match)
            row.backup_codes_json = encrypt_field(json.dumps(hashes))
            row.last_used_at = _naive_utc_now()
            result = "recovery"
        self._audit(account_id if account_type == STAFF else None,
                    "Account: signed in with a recovery code",
                    "user" if account_type == STAFF else "portal_account", account_id,
                    {"recovery_codes_left": len(hashes)})
        return result

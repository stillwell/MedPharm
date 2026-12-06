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
MedPharm ERP - Database Manager
Provides all CRUD operations and business logic for the database layer.
"""

import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, date, timedelta, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import create_engine, event, func, or_, and_, desc
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker, Session

from werkzeug.security import generate_password_hash, check_password_hash

from database.models import (
    Base, User, Patient, PatientPortalAccount, Insurance, Medication,
    MedicationInteraction, Allergy, Vital, Diagnosis, MedicalRecord,
    Prescription, PrescriptionItem, Appointment, Invoice, InvoiceItem,
    Payment, AuditLog, InsuranceClaim, Symptom, Condition,
    UserRole, PrescriptionStatus, AppointmentStatus,
    InvoiceStatus, PaymentStatus, PaymentMethod, InteractionSeverity,
    InsuranceClaimStatus, DrugSchedule, bmi_from_lb_cm,
    PHIAccessLog, FailedLogin, PasswordHistory, MFASecret,
    EmergencyAccessGrantRec, PatientConsent, ConsentType, ConsentStatus,
    MessageThread, SecureMessage, ProviderNote,
    LabOrder, LabResult, LabOrderStatus,
    LabResultFlag, CarePlan, CarePlanStatus, Immunization, Referral,
    ReferralStatus, PatientDocument,
    _naive_utc_now,
)


def _sqlite_enable_foreign_keys(dbapi_connection, _record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


class ClaimAlreadyOpenError(ValueError):
    """An invoice may have only one open insurance claim at a time."""


class DatabaseManager:
    def __init__(self, db_path: str = None, database_url: str = None):
        self.db_path = db_path
        self._database_url = database_url
        self.engine = None
        self._session_factory = None

    def _resolve_database_url(self):
        """Resolve the SQLAlchemy URL this manager connects with.

        Precedence:
          1. an explicit ``database_url`` passed to the constructor
          2. the ``MEDPHARM_DATABASE_URL`` environment variable
          3. ``sqlite:///<db_path>`` — the legacy single-file default

        A shared deployment points MEDPHARM_DATABASE_URL at a networked
        database (e.g. ``postgresql+psycopg://user:pw@host:5432/medpharm``)
        so the Qt desktop, web portal, REST API, Docker, and k8s all read
        and write one database. With nothing set, behaviour is unchanged:
        a private SQLite file at ``db_path``.
        """
        url = self._database_url or os.environ.get("MEDPHARM_DATABASE_URL")
        if url:
            return make_url(url)
        if not self.db_path:
            raise ValueError(
                "DatabaseManager needs a database_url / MEDPHARM_DATABASE_URL "
                "or a SQLite db_path")
        return make_url(f"sqlite:///{self.db_path}")

    def init_db(self):
        """Connect, create any missing tables and upgrade older schemas."""
        self.connect()
        Base.metadata.create_all(self.engine)
        self._upgrade_schema_in_place()

    def connect(self):
        """Open the engine and session factory without touching the schema.

        init_db() calls this first. Read-only callers, such as the
        installer's --verify-only check, use it alone so that a database
        with missing tables is reported as broken rather than silently
        repaired.
        """
        url = self._resolve_database_url()
        if url.get_backend_name() == "sqlite":
            # check_same_thread=False: both the Qt app and Flask hand a
            # session to a worker thread; our sessions are short-lived and
            # the GIL serialises the actual writes, so this stays safe.
            self.engine = create_engine(
                url, echo=False,
                connect_args={"check_same_thread": False},
            )
            # SQLite leaves foreign keys unenforced unless asked, per
            # connection; without this a note or claim can point at a
            # patient that doesn't exist.
            event.listen(self.engine, "connect", _sqlite_enable_foreign_keys)
        else:
            # Networked backend (PostgreSQL). pool_pre_ping transparently
            # discards connections the server has dropped (idle timeout,
            # restart, failover); pool_recycle caps connection age so a
            # long-running desktop client never sits on a stale socket.
            self.engine = create_engine(
                url, echo=False,
                pool_pre_ping=True, pool_recycle=1800,
            )
        self._session_factory = sessionmaker(bind=self.engine)

    @property
    def backend(self) -> str:
        """Dialect name of the live engine ('sqlite', 'postgresql', ...)."""
        return self.engine.dialect.name if self.engine is not None else "uninitialized"

    @property
    def safe_target(self) -> str:
        """Human-readable connection target with the password masked, for
        logging on startup so operators can see which database a client
        actually attached to."""
        try:
            url = self._resolve_database_url()
        except ValueError:
            return "unconfigured"
        if url.get_backend_name() == "sqlite":
            return f"SQLite {url.database}"
        host = url.host or "?"
        port = f":{url.port}" if url.port else ""
        return f"{url.get_backend_name()} @ {host}{port}/{url.database}"

    def _upgrade_schema_in_place(self):
        """Add columns + indexes that newer code expects without dropping data.

        SQLite cannot ALTER COLUMN, but ALTER TABLE ADD COLUMN is safe and
        non-destructive across SQLite, Postgres, and MySQL. We iterate the
        desired column list and add only the ones that are missing, so this
        is idempotent across upgrades.

        Functional indexes on `lower(col)` work natively on SQLite and
        Postgres but not on MySQL — for MySQL or any other dialect we
        fall back to a plain index on the column itself (case-sensitive
        but not broken; ILIKE-style queries will simply do a full scan).

        Added in 1.7.6-E for the FDA / DailyMed bulk-load work.
        """
        import warnings as _warnings
        from sqlalchemy import text, inspect
        from sqlalchemy.exc import SAWarning

        # SQLAlchemy can't reflect expression-based indexes ("lower(brand_name)")
        # via the abstract inspector and emits an SAWarning every time. The
        # indexes themselves are correctly created and used by SQLite for
        # query planning — the warning is purely about introspection. Suppress
        # so init_db()'s startup output stays clean.
        with _warnings.catch_warnings():
            _warnings.simplefilter("ignore", SAWarning)
            insp = inspect(self.engine)
            if "medications" not in insp.get_table_names():
                return
            existing_cols = {c["name"] for c in insp.get_columns("medications")}
            existing_idx = {i["name"] for i in insp.get_indexes("medications")}

        new_cols = [
            ("data_source",           "VARCHAR(32) DEFAULT 'seed'"),
            ("product_type",          "VARCHAR(64)"),
            ("marketing_category",    "VARCHAR(64)"),
            ("dosage_form_raw",       "VARCHAR(200)"),
            ("route_raw",             "VARCHAR(200)"),
            ("pharm_classes",         "TEXT"),
            ("start_marketing_date",  "VARCHAR(10)"),
            ("end_marketing_date",    "VARCHAR(10)"),
            ("application_number",    "VARCHAR(16)"),
        ]

        # Engine-specific index expressions. MySQL doesn't support
        # function-based indexes in pre-8.0 versions and uses a different
        # syntax in 8.0+; rather than branch by version we just degrade to
        # a plain index there.
        dialect = self.engine.dialect.name
        if dialect in ("sqlite", "postgresql"):
            wanted_idx = {
                "ix_medications_data_source":        "data_source",
                "ix_medications_brand_name_lower":   "lower(brand_name)",
                "ix_medications_generic_name_lower": "lower(generic_name)",
                "ix_medications_application_number": "application_number",
            }
        else:
            wanted_idx = {
                "ix_medications_data_source": "data_source",
                "ix_medications_brand_name":  "brand_name",
                "ix_medications_generic_name": "generic_name",
                "ix_medications_application_number": "application_number",
            }

        # users.npi was added to support assigning prescriber NPI on
        # prescriptions/diagnoses. Reflect the column list once and only ADD
        # what's missing — same idempotent pattern as the medications block.
        with _warnings.catch_warnings():
            _warnings.simplefilter("ignore", SAWarning)
            users_cols = (
                {c["name"] for c in insp.get_columns("users")}
                if "users" in insp.get_table_names() else set()
            )
            users_idx = (
                {i["name"] for i in insp.get_indexes("users")}
                if "users" in insp.get_table_names() else set()
            )

        with self.engine.begin() as conn:
            for col_name, col_type in new_cols:
                if col_name not in existing_cols:
                    conn.execute(text(
                        f"ALTER TABLE medications ADD COLUMN {col_name} {col_type}"))
            for idx_name, idx_expr in wanted_idx.items():
                if idx_name not in existing_idx:
                    conn.execute(text(
                        f"CREATE INDEX IF NOT EXISTS {idx_name} "
                        f"ON medications ({idx_expr})"))

            if users_cols and "npi" not in users_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN npi VARCHAR(10)"))
            if users_cols and "ix_users_npi" not in users_idx:
                # Plain (non-unique) index — uniqueness on a nullable column
                # behaves inconsistently when retrofitted via ALTER TABLE
                # across SQLite/Postgres/MySQL, and the application enforces
                # the format check before insert anyway.
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_users_npi ON users (npi)"))

        self._upgrade_account_columns()

    # Columns the account manager added. Same add-only pattern as above.
    _ACCOUNT_COLUMNS = {
        "users": [
            ("must_change_password", "BOOLEAN DEFAULT FALSE"),
            ("mfa_required", "BOOLEAN DEFAULT FALSE"),
            ("password_changed_at", "TIMESTAMP"),
            ("last_login_at", "TIMESTAMP"),
            ("tokens_valid_after", "TIMESTAMP"),
        ],
        "patient_portal_accounts": [
            ("must_change_password", "BOOLEAN DEFAULT FALSE"),
            ("password_changed_at", "TIMESTAMP"),
            ("tokens_valid_after", "TIMESTAMP"),
        ],
        "mfa_secrets": [
            ("confirmed_at", "TIMESTAMP"),
            ("last_totp_step", "INTEGER"),
        ],
    }

    def _upgrade_account_columns(self):
        import warnings as _warnings
        from sqlalchemy import text, inspect
        from sqlalchemy.exc import SAWarning

        with _warnings.catch_warnings():
            _warnings.simplefilter("ignore", SAWarning)
            insp = inspect(self.engine)
            tables = set(insp.get_table_names())
            existing = {t: {c["name"] for c in insp.get_columns(t)}
                        for t in self._ACCOUNT_COLUMNS if t in tables}
        with self.engine.begin() as conn:
            for table, cols in self._ACCOUNT_COLUMNS.items():
                if table not in existing:
                    continue
                for name, ddl in cols:
                    if name in existing[table]:
                        continue
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                    if (table, name) == ("mfa_secrets", "confirmed_at"):
                        # Secrets enrolled before this column existed were
                        # already enforced at API sign-in: keep them active.
                        conn.execute(text(
                            "UPDATE mfa_secrets SET confirmed_at = "
                            "COALESCE(enrolled_at, CURRENT_TIMESTAMP)"))

    @contextmanager
    def get_session(self):
        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    # ── Authentication ─────────────────────────────────────────────────────

    @staticmethod
    def hash_password(password: str) -> str:
        return generate_password_hash(password)

    @staticmethod
    def verify_password(password_hash: str, password: str) -> bool:
        return check_password_hash(password_hash, password)

    def authenticate_user(self, username: str, password: str) -> User | None:
        with self.get_session() as session:
            user = session.query(User).filter_by(username=username, is_active=True).first()
            if user and self.verify_password(user.password_hash, password):
                session.expunge(user)
                return user
        return None

    def authenticate_portal(self, username: str, password: str) -> dict | None:
        with self.get_session() as session:
            # Usernames are case-insensitive (the portal help says so).
            account = session.query(PatientPortalAccount).filter(
                func.lower(PatientPortalAccount.username) == username.strip().lower(),
                PatientPortalAccount.is_active == True,
            ).first()
            if account and self.verify_password(account.password_hash, password):
                account.last_login = _naive_utc_now()
                result = {
                    "id": account.id,
                    "patient_id": account.patient_id,
                    "username": account.username,
                    "email": account.email,
                }
                session.commit()
                return result
        return None

    def is_account_active(self, user_type: str, account_id: int,
                          issued_at: int | float | None = None) -> bool:
        """True when the staff user or portal account behind a token still
        exists and is active, so deactivating an account cuts off its tokens.

        With ``issued_at`` (when the token was issued, in epoch seconds, with
        fractions where known), a token
        issued before the account's ``tokens_valid_after`` (set when a
        password is reset or changed, the account is deactivated or its MFA
        is removed) is refused too."""
        model = User if user_type == "staff" else PatientPortalAccount
        with self.get_session() as session:
            account = session.get(model, account_id)
            if not (account and account.is_active):
                return False
            cutoff = getattr(account, "tokens_valid_after", None)
            if cutoff is not None and issued_at is not None:
                cutoff_epoch = cutoff.replace(tzinfo=timezone.utc).timestamp()
                if float(issued_at) < cutoff_epoch:
                    return False
            return True

    def must_change_password(self, user_type: str, account_id: int) -> bool:
        """True when an administrator set a temporary password that the
        account hasn't replaced yet."""
        model = User if user_type == "staff" else PatientPortalAccount
        with self.get_session() as session:
            account = session.get(model, account_id)
            return bool(account and account.must_change_password)

    # ── User CRUD ──────────────────────────────────────────────────────────

    def create_user(self, **kwargs) -> int:
        kwargs["password_hash"] = self.hash_password(kwargs.pop("password"))
        with self.get_session() as session:
            user = User(**kwargs)
            session.add(user)
            session.flush()
            return user.id

    def get_user(self, user_id: int) -> dict | None:
        with self.get_session() as session:
            user = session.get(User, user_id)
            if user:
                return self._user_to_dict(user)
        return None

    def get_all_users(self) -> list[dict]:
        with self.get_session() as session:
            users = session.query(User).filter_by(is_active=True).all()
            return [self._user_to_dict(u) for u in users]

    def get_providers(self) -> list[dict]:
        with self.get_session() as session:
            users = session.query(User).filter(
                User.role.in_([UserRole.DOCTOR, UserRole.PSYCHIATRIST]),
                User.is_active == True
            ).all()
            return [self._user_to_dict(u) for u in users]

    @staticmethod
    def _user_to_dict(user: User) -> dict:
        return {
            "id": user.id, "username": user.username, "role": user.role.value,
            "first_name": user.first_name, "last_name": user.last_name,
            "full_name": user.full_name, "display_title": user.display_title,
            "email": user.email, "phone": user.phone,
            "license_number": user.license_number,
            "npi": user.npi,
            "specialization": user.specialization,
            "is_active": user.is_active,
            "created_at": user.created_at.isoformat() if user.created_at else None
        }

    @staticmethod
    def normalize_npi(npi: str | None) -> str | None:
        """Strip whitespace/dashes and return the digits-only form, or None."""
        if not npi:
            return None
        digits = "".join(ch for ch in str(npi) if ch.isdigit())
        return digits or None

    @staticmethod
    def validate_npi(npi: str | None) -> bool:
        """Validate a CMS NPI: 10 digits passing the Luhn-mod-10 check with
        the constant prefix '80840' (per the NPPES check-digit specification).
        Empty/None is treated as 'not provided' and returns True so callers
        can keep NPI optional without branching."""
        if npi in (None, ""):
            return True
        digits = DatabaseManager.normalize_npi(npi)
        if not digits or len(digits) != 10:
            return False
        # Per CMS: prepend '80840' before applying Luhn to the first 9 digits,
        # then compare against digit 10.
        body = "80840" + digits[:9]
        total = 0
        # Walk right-to-left, doubling every second digit (the rightmost is
        # position 1 — i.e. the last char of `body`).
        for i, ch in enumerate(reversed(body)):
            d = int(ch)
            if i % 2 == 0:  # rightmost is position 1, doubled
                d *= 2
                if d > 9:
                    d -= 9
            total += d
        check = (10 - (total % 10)) % 10
        return check == int(digits[9])

    def get_user_by_npi(self, npi: str) -> dict | None:
        digits = self.normalize_npi(npi)
        if not digits:
            return None
        with self.get_session() as session:
            user = session.query(User).filter_by(npi=digits, is_active=True).first()
            if user:
                return self._user_to_dict(user)
        return None

    # ── Patient CRUD ───────────────────────────────────────────────────────

    def create_patient(self, **kwargs) -> int:
        with self.get_session() as session:
            patient = Patient(**kwargs)
            session.add(patient)
            session.flush()
            return patient.id

    def get_patient(self, patient_id: int) -> dict | None:
        with self.get_session() as session:
            patient = session.get(Patient, patient_id)
            if patient:
                return self._patient_to_dict(patient)
        return None

    def get_patient_full(self, patient_id: int) -> dict | None:
        with self.get_session() as session:
            patient = session.get(Patient, patient_id)
            if not patient:
                return None
            d = self._patient_to_dict(patient)
            d["allergies"] = [
                {"id": a.id, "allergen": a.allergen, "reaction": a.reaction,
                 "severity": a.severity.value if a.severity else None,
                 "noted_date": a.noted_date.isoformat() if a.noted_date else None}
                for a in patient.allergies
            ]
            d["insurance_records"] = [
                {"id": i.id, "provider_name": i.provider_name,
                 "policy_number": i.policy_number, "group_number": i.group_number,
                 "copay_amount": float(i.copay_amount) if i.copay_amount else 0,
                 "coverage_type": i.coverage_type.value if i.coverage_type else None,
                 "is_active": i.is_active}
                for i in patient.insurance_records
            ]
            d["diagnoses"] = [
                {"id": dx.id, "icd10_code": dx.icd10_code,
                 "description": dx.description, "status": dx.status.value,
                 "diagnosis_date": dx.diagnosis_date.isoformat() if dx.diagnosis_date else None,
                 "diagnosed_by": dx.diagnosed_by.display_title if dx.diagnosed_by else None}
                for dx in patient.diagnoses
            ]
            return d

    def search_patients(self, query: str) -> list[dict]:
        with self.get_session() as session:
            q = session.query(Patient).filter(Patient.is_active == True)
            if query:
                like = f"%{query}%"
                q = q.filter(or_(
                    Patient.first_name.ilike(like),
                    Patient.last_name.ilike(like),
                    Patient.email.ilike(like),
                    Patient.phone.ilike(like)
                ))
            patients = q.order_by(Patient.last_name, Patient.first_name).limit(100).all()
            return [self._patient_to_dict(p) for p in patients]

    def get_all_patients(self, page: int = 1, per_page: int = 50) -> tuple[list[dict], int]:
        with self.get_session() as session:
            total = session.query(func.count(Patient.id)).filter_by(is_active=True).scalar()
            patients = session.query(Patient).filter_by(is_active=True)\
                .order_by(Patient.last_name, Patient.first_name)\
                .offset((page - 1) * per_page).limit(per_page).all()
            return [self._patient_to_dict(p) for p in patients], total

    def update_patient(self, patient_id: int, **kwargs) -> bool:
        with self.get_session() as session:
            patient = session.get(Patient, patient_id)
            if not patient:
                return False
            for k, v in kwargs.items():
                if hasattr(patient, k):
                    setattr(patient, k, v)
            return True

    def deactivate_patient(self, patient_id: int) -> bool:
        return self.update_patient(patient_id, is_active=False)

    @staticmethod
    def _patient_to_dict(patient: Patient) -> dict:
        return {
            "id": patient.id, "first_name": patient.first_name,
            "last_name": patient.last_name, "full_name": patient.full_name,
            "dob": patient.dob.isoformat() if patient.dob else None,
            "age": patient.age, "gender": patient.gender.value if patient.gender else None,
            "ssn_last4": patient.ssn_last4, "email": patient.email, "phone": patient.phone,
            "address": patient.address, "city": patient.city, "state": patient.state,
            "zip_code": patient.zip_code,
            "emergency_contact_name": patient.emergency_contact_name,
            "emergency_contact_phone": patient.emergency_contact_phone,
            "blood_type": patient.blood_type.value if patient.blood_type else None,
            "is_active": patient.is_active,
            "created_at": patient.created_at.isoformat() if patient.created_at else None
        }

    # ── Portal Account ─────────────────────────────────────────────────────

    def portal_username_taken(self, username: str) -> bool:
        with self.get_session() as session:
            return session.query(PatientPortalAccount.id).filter(
                func.lower(PatientPortalAccount.username) == username.strip().lower()
            ).first() is not None

    def create_portal_account(self, patient_id: int, username: str, password: str, email: str) -> int:
        with self.get_session() as session:
            account = PatientPortalAccount(
                patient_id=patient_id, username=username,
                password_hash=self.hash_password(password), email=email
            )
            session.add(account)
            session.flush()
            return account.id

    def get_portal_patient(self, account_id: int) -> dict | None:
        with self.get_session() as session:
            account = session.get(PatientPortalAccount, account_id)
            if account and account.patient:
                return self._patient_to_dict(account.patient)
        return None

    def verify_patient_identity(self, first_name: str, last_name: str, dob: date, ssn_last4: str) -> int | None:
        with self.get_session() as session:
            patient = session.query(Patient).filter(
                func.lower(Patient.first_name) == first_name.lower(),
                func.lower(Patient.last_name) == last_name.lower(),
                Patient.dob == dob,
                Patient.ssn_last4 == ssn_last4,
                Patient.is_active == True
            ).first()
            if patient and not patient.portal_account:
                return patient.id
        return None

    # ── Medication CRUD ────────────────────────────────────────────────────

    def get_medication(self, med_id: int) -> dict | None:
        with self.get_session() as session:
            med = session.get(Medication, med_id)
            if med:
                return self._medication_to_dict(med)
        return None

    # Page-size cap for callers that pass `limit=None` against a table with
    # potentially 300k+ rows (post-FDA bulk load). The Qt MedicationWidget
    # used to fetch all rows at once; that pattern is no longer safe and
    # callers should paginate. We log a warning and clamp at this value
    # rather than letting an inadvertent unbounded query OOM the process.
    _DEFAULT_MED_PAGE_SIZE = 100
    _UNBOUNDED_MED_LIMIT_CAP = 5000

    def search_medications(self, query: str = "", drug_class: str = "",
                           schedule: str = "", form: str = "",
                           limit: Optional[int] = _DEFAULT_MED_PAGE_SIZE,
                           offset: int = 0,
                           include_total: bool = False
                           ) -> list[dict] | dict:
        """Filtered + paginated medication search.

        `limit=None` means "give me everything matching" but is silently
        clamped to _UNBOUNDED_MED_LIMIT_CAP to protect against accidental
        full-table scans now that the table can hold 300k+ rows.

        When `include_total=True` returns
            {"medications": [...], "total": <int>, "limit": <int>, "offset": <int>}
        otherwise returns the list (preserving the historical signature
        for callers that don't care about pagination metadata).
        """
        with self.get_session() as session:
            q = session.query(Medication).filter(Medication.is_active == True)
            if query:
                like = f"%{query}%"
                q = q.filter(or_(
                    Medication.brand_name.ilike(like),
                    Medication.generic_name.ilike(like),
                    Medication.ndc_code.ilike(like)
                ))
            if drug_class:
                q = q.filter(Medication.drug_class.ilike(f"%{drug_class}%"))
            if schedule:
                from database.models import DrugSchedule
                try:
                    q = q.filter(Medication.schedule == DrugSchedule(schedule))
                except ValueError:
                    pass
            if form:
                from database.models import DrugForm
                try:
                    q = q.filter(Medication.form == DrugForm(form))
                except ValueError:
                    pass

            total = q.count() if include_total else None

            if limit is None:
                import logging
                logging.getLogger("medpharm.db").warning(
                    "search_medications: unbounded query clamped to %s rows "
                    "(callers should paginate)", self._UNBOUNDED_MED_LIMIT_CAP)
                limit = self._UNBOUNDED_MED_LIMIT_CAP

            q = q.order_by(Medication.brand_name).offset(offset).limit(limit)
            meds = [self._medication_to_dict(m) for m in q.all()]

        if include_total:
            return {
                "medications": meds, "total": total,
                "limit": limit, "offset": offset,
            }
        return meds

    def get_all_medications(self, limit: Optional[int] = _DEFAULT_MED_PAGE_SIZE,
                            offset: int = 0) -> list[dict]:
        """Paginated. Callers wanting pagination metadata should use
        `search_medications(include_total=True)` directly."""
        return self.search_medications(limit=limit, offset=offset)

    def get_drug_class_options(self, limit: int = 200) -> list[str]:
        """Return DISTINCT drug_class values, sorted, capped. Cheap because
        of the index on drug_class. Used to populate filter dropdowns
        without scanning the whole medications table."""
        with self.get_session() as session:
            rows = session.query(Medication.drug_class).distinct().order_by(
                Medication.drug_class).limit(limit).all()
            return [r[0] for r in rows if r[0]]

    # ── Interaction rules, matched by active ingredient ─────────────────
    # A rule is stored between two hand-curated rows, but the same drug is
    # in the catalogue under other rows too (other strengths and brands,
    # every FDA NDC package). Rules therefore apply to every row that shares
    # an active ingredient with either side (database/ingredients.py).

    @staticmethod
    def _interaction_rules(session) -> list[dict]:
        from sqlalchemy.orm import aliased
        from database.ingredients import ingredient_key
        ma, mb = aliased(Medication), aliased(Medication)
        rows = (session.query(MedicationInteraction, ma, mb)
                .join(ma, ma.id == MedicationInteraction.medication_a_id)
                .join(mb, mb.id == MedicationInteraction.medication_b_id)
                .all())
        return [{
            "rule": inter, "a": a, "b": b,
            "key_a": ingredient_key(a.generic_name) or frozenset({f"#{a.id}"}),
            "key_b": ingredient_key(b.generic_name) or frozenset({f"#{b.id}"}),
        } for inter, a, b in rows]

    @staticmethod
    def _med_key(med) -> frozenset:
        from database.ingredients import ingredient_key
        # A row with no usable generic name still matches its own rules.
        return ingredient_key(med.generic_name) or frozenset({f"#{med.id}"})

    @staticmethod
    def _rules_between(rules: list[dict], key_x: frozenset,
                       key_y: frozenset) -> list[dict]:
        return [r for r in rules
                if (not r["key_a"].isdisjoint(key_x) and not r["key_b"].isdisjoint(key_y))
                or (not r["key_a"].isdisjoint(key_y) and not r["key_b"].isdisjoint(key_x))]

    def get_medication_interactions(self, med_id: int) -> list[dict]:
        with self.get_session() as session:
            med = session.get(Medication, med_id)
            if not med:
                return []
            key = self._med_key(med)
            result = []
            for r in self._interaction_rules(session):
                if not r["key_a"].isdisjoint(key):
                    other = r["b"]
                elif not r["key_b"].isdisjoint(key):
                    other = r["a"]
                else:
                    continue
                inter = r["rule"]
                result.append({
                    "id": inter.id,
                    "other_medication": other.brand_name if other else "Unknown",
                    "other_medication_id": other.id,
                    "severity": inter.severity.value,
                    "description": inter.description
                })
            return result

    def check_interactions(self, medication_ids: list[int]) -> list[dict]:
        with self.get_session() as session:
            meds = {m.id: m for m in session.query(Medication)
                    .filter(Medication.id.in_(list(medication_ids))).all()}
            rules = self._interaction_rules(session)
            results = []
            for i, mid_a in enumerate(medication_ids):
                for mid_b in medication_ids[i + 1:]:
                    med_a, med_b = meds.get(mid_a), meds.get(mid_b)
                    if not (med_a and med_b) or mid_a == mid_b:
                        continue
                    seen = set()
                    for r in self._rules_between(rules, self._med_key(med_a),
                                                 self._med_key(med_b)):
                        inter = r["rule"]
                        if inter.id in seen:
                            continue
                        seen.add(inter.id)
                        results.append({
                            "medication_a": med_a.brand_name,
                            "medication_b": med_b.brand_name,
                            "severity": inter.severity.value,
                            "description": inter.description
                        })
            return results

    def update_medication_prices(self, med_id: int, awp: float, retail: float):
        with self.get_session() as session:
            med = session.get(Medication, med_id)
            if med:
                med.avg_wholesale_price = awp
                med.retail_price = retail
                med.last_price_update = _naive_utc_now()

    @staticmethod
    def _medication_to_dict(med: Medication) -> dict:
        return {
            "id": med.id, "ndc_code": med.ndc_code,
            "brand_name": med.brand_name, "generic_name": med.generic_name,
            "manufacturer": med.manufacturer, "drug_class": med.drug_class,
            "schedule": med.schedule.value if med.schedule else "none",
            "route": med.route.value if med.route else None,
            "form": med.form.value if med.form else None,
            "strength": med.strength, "unit": med.unit,
            "description": med.description, "indications": med.indications,
            "contraindications": med.contraindications,
            "side_effects": med.side_effects,
            "avg_wholesale_price": float(med.avg_wholesale_price) if med.avg_wholesale_price else 0,
            "retail_price": float(med.retail_price) if med.retail_price else 0,
            "last_price_update": med.last_price_update.isoformat() if med.last_price_update else None,
            "is_controlled": med.is_controlled, "is_active": med.is_active
        }

    # ── Prescription CRUD ──────────────────────────────────────────────────

    def create_prescription(self, patient_id: int, prescriber_id: int,
                            items: list[dict], diagnosis_id: int = None,
                            notes: str = "") -> int:
        with self.get_session() as session:
            rx_number = f"RX-{uuid.uuid4().hex[:8].upper()}"
            rx = Prescription(
                patient_id=patient_id, prescriber_id=prescriber_id,
                rx_number=rx_number, status=PrescriptionStatus.ACTIVE,
                diagnosis_id=diagnosis_id, notes=notes,
                prescribed_date=date.today(),
                expiry_date=date.today() + timedelta(days=365)
            )
            session.add(rx)
            session.flush()
            for item_data in items:
                med = session.get(Medication, item_data["medication_id"])
                unit_price = float(med.retail_price) if med and med.retail_price else 0
                qty = item_data.get("quantity", 1)
                refills = item_data.get("refills_allowed", 0)
                # 21 CFR 1306.12: Schedule II prescriptions may not be refilled.
                if med and med.schedule == DrugSchedule.II:
                    refills = 0
                pi = PrescriptionItem(
                    prescription_id=rx.id,
                    medication_id=item_data["medication_id"],
                    dosage=item_data.get("dosage", ""),
                    frequency=item_data.get("frequency", ""),
                    duration=item_data.get("duration", ""),
                    quantity=qty,
                    refills_allowed=refills,
                    instructions=item_data.get("instructions", ""),
                    is_substitution_allowed=item_data.get("is_substitution_allowed", True),
                    unit_price=unit_price,
                    total_price=unit_price * qty
                )
                session.add(pi)
            return rx.id

    def get_prescription(self, rx_id: int) -> dict | None:
        with self.get_session() as session:
            rx = session.get(Prescription, rx_id)
            if rx:
                return self._prescription_to_dict(rx, session)
        return None

    def get_prescriptions_by_patient(self, patient_id: int) -> list[dict]:
        with self.get_session() as session:
            rxs = session.query(Prescription).filter_by(patient_id=patient_id)\
                .order_by(desc(Prescription.prescribed_date)).all()
            return [self._prescription_to_dict(rx, session) for rx in rxs]

    def get_prescriptions_by_prescriber(self, prescriber_id: int) -> list[dict]:
        with self.get_session() as session:
            rxs = session.query(Prescription).filter_by(prescriber_id=prescriber_id)\
                .order_by(desc(Prescription.prescribed_date)).all()
            return [self._prescription_to_dict(rx, session) for rx in rxs]

    def get_all_prescriptions(self, status: str = None) -> list[dict]:
        with self.get_session() as session:
            q = session.query(Prescription).order_by(desc(Prescription.prescribed_date))
            if status:
                try:
                    q = q.filter(Prescription.status == PrescriptionStatus(status))
                except ValueError:
                    pass
            rxs = q.limit(500).all()
            return [self._prescription_to_dict(rx, session) for rx in rxs]

    def update_prescription_status(self, rx_id: int, status: str) -> bool:
        with self.get_session() as session:
            rx = session.get(Prescription, rx_id)
            if rx:
                rx.status = PrescriptionStatus(status)
                return True
        return False

    def refill_prescription_item(self, item_id: int) -> bool:
        """Use one refill. Returns False when the item may not be refilled:
        the prescription isn't active, is past its expiry date, the drug is
        Schedule II (never refillable, 21 CFR 1306.12), or no refills remain."""
        with self.get_session() as session:
            item = session.get(PrescriptionItem, item_id)
            if not item:
                return False
            rx = item.prescription
            if not rx or rx.status != PrescriptionStatus.ACTIVE:
                return False
            if rx.expiry_date and rx.expiry_date < date.today():
                return False
            if item.medication and item.medication.schedule == DrugSchedule.II:
                return False
            if item.refills_used < item.refills_allowed:
                item.refills_used += 1
                return True
        return False

    def _prescription_to_dict(self, rx: Prescription, session: Session) -> dict:
        items = []
        total = 0
        for item in rx.items:
            med = session.get(Medication, item.medication_id)
            price = float(item.total_price) if item.total_price else 0
            total += price
            items.append({
                "id": item.id,
                "medication_id": item.medication_id,
                "medication_name": med.brand_name if med else "Unknown",
                "generic_name": med.generic_name if med else "",
                "dosage": item.dosage, "frequency": item.frequency,
                "duration": item.duration, "quantity": item.quantity,
                "refills_allowed": item.refills_allowed,
                "refills_used": item.refills_used,
                "refills_remaining": item.refills_allowed - item.refills_used,
                "instructions": item.instructions,
                "is_substitution_allowed": item.is_substitution_allowed,
                "unit_price": float(item.unit_price) if item.unit_price else 0,
                "total_price": price
            })
        diagnosis_label = ""
        if rx.diagnosis:
            if rx.diagnosis.icd10_code:
                diagnosis_label = f"{rx.diagnosis.icd10_code} — {rx.diagnosis.description}"
            else:
                diagnosis_label = rx.diagnosis.description
        return {
            "id": rx.id, "rx_number": rx.rx_number,
            "patient_id": rx.patient_id,
            "patient_name": rx.patient.full_name if rx.patient else "",
            "prescriber_id": rx.prescriber_id,
            "prescriber_name": rx.prescriber.display_title if rx.prescriber else "",
            "prescriber_npi": rx.prescriber.npi if rx.prescriber else None,
            "status": rx.status.value,
            "diagnosis_id": rx.diagnosis_id,
            "diagnosis": diagnosis_label,
            "diagnosis_icd10": rx.diagnosis.icd10_code if rx.diagnosis else None,
            "diagnosis_description": rx.diagnosis.description if rx.diagnosis else None,
            "notes": rx.notes,
            "prescribed_date": rx.prescribed_date.isoformat() if rx.prescribed_date else None,
            "expiry_date": rx.expiry_date.isoformat() if rx.expiry_date else None,
            "items": items, "total": total
        }

    # ── Appointment CRUD ───────────────────────────────────────────────────

    def create_appointment(self, **kwargs) -> int:
        with self.get_session() as session:
            appt = Appointment(**kwargs)
            session.add(appt)
            session.flush()
            return appt.id

    def get_appointments(self, provider_id: int = None, patient_id: int = None,
                         date_from: date = None, date_to: date = None,
                         status: str = None) -> list[dict]:
        with self.get_session() as session:
            q = session.query(Appointment)
            if provider_id:
                q = q.filter_by(provider_id=provider_id)
            if patient_id:
                q = q.filter_by(patient_id=patient_id)
            if date_from:
                q = q.filter(Appointment.scheduled_datetime >= datetime.combine(date_from, datetime.min.time()))
            if date_to:
                q = q.filter(Appointment.scheduled_datetime <= datetime.combine(date_to, datetime.max.time()))
            if status:
                try:
                    q = q.filter(Appointment.status == AppointmentStatus(status))
                except ValueError:
                    pass
            appts = q.order_by(Appointment.scheduled_datetime).all()
            return [self._appointment_to_dict(a) for a in appts]

    @staticmethod
    def split_upcoming(appointments: list[dict], now: datetime = None) -> tuple[list[dict], list[dict]]:
        """Split appointment dicts into (upcoming, past). Upcoming means still
        scheduled or confirmed and not yet started, soonest first."""
        now_iso = (now or datetime.now()).isoformat()
        upcoming, past = [], []
        for a in appointments:
            if (a["status"] in ("scheduled", "confirmed")
                    and (a.get("scheduled_datetime") or "") >= now_iso):
                upcoming.append(a)
            else:
                past.append(a)
        upcoming.sort(key=lambda a: a["scheduled_datetime"])
        past.sort(key=lambda a: a.get("scheduled_datetime") or "", reverse=True)
        return upcoming, past

    def get_todays_appointments(self, provider_id: int = None) -> list[dict]:
        today = date.today()
        return self.get_appointments(provider_id=provider_id, date_from=today, date_to=today)

    def update_appointment_status(self, appt_id: int, status: str) -> bool:
        with self.get_session() as session:
            appt = session.get(Appointment, appt_id)
            if appt:
                appt.status = AppointmentStatus(status)
                return True
        return False

    @staticmethod
    def _appointment_to_dict(appt: Appointment) -> dict:
        return {
            "id": appt.id, "patient_id": appt.patient_id,
            "patient_name": appt.patient.full_name if appt.patient else "",
            "provider_id": appt.provider_id,
            "provider_name": appt.provider.display_title if appt.provider else "",
            "appointment_type": appt.appointment_type.value if appt.appointment_type else "",
            "scheduled_datetime": appt.scheduled_datetime.isoformat() if appt.scheduled_datetime else None,
            "duration_minutes": appt.duration_minutes,
            "status": appt.status.value if appt.status else "",
            "reason": appt.reason, "notes": appt.notes
        }

    # ── Vitals CRUD ────────────────────────────────────────────────────────

    def add_vitals(self, **kwargs) -> int:
        with self.get_session() as session:
            vital = Vital(**kwargs)
            # weight is stored in lb and height in cm (see models.Vital)
            bmi = bmi_from_lb_cm(vital.weight, vital.height)
            if bmi is not None:
                vital.bmi = bmi
            session.add(vital)
            session.flush()
            return vital.id

    def get_patient_vitals(self, patient_id: int, limit: int = 20) -> list[dict]:
        with self.get_session() as session:
            vitals = session.query(Vital).filter_by(patient_id=patient_id)\
                .order_by(desc(Vital.recorded_at)).limit(limit).all()
            return [{
                "id": v.id, "bp_systolic": v.bp_systolic, "bp_diastolic": v.bp_diastolic,
                "heart_rate": v.heart_rate,
                "temperature": float(v.temperature) if v.temperature else None,
                "respiratory_rate": v.respiratory_rate,
                "oxygen_saturation": float(v.oxygen_saturation) if v.oxygen_saturation else None,
                "weight": float(v.weight) if v.weight else None,
                "height": float(v.height) if v.height else None,
                "bmi": float(v.bmi) if v.bmi else None,
                "recorded_at": v.recorded_at.isoformat() if v.recorded_at else None,
                "recorded_by": v.recorded_by.display_title if v.recorded_by else ""
            } for v in vitals]

    # ── Diagnosis CRUD ─────────────────────────────────────────────────────

    def add_diagnosis(self, **kwargs) -> int:
        with self.get_session() as session:
            dx = Diagnosis(**kwargs)
            session.add(dx)
            session.flush()
            return dx.id

    def create_diagnosis(self, patient_id: int, diagnosed_by_id: int,
                         description: str, icd10_code: str = "",
                         status: str = "active", notes: str = "",
                         diagnosis_date: date = None) -> int:
        """UI-facing wrapper that takes plain strings (matching what the Qt
        form collects), normalizes them into model values, and returns the
        new diagnosis id."""
        from database.models import DiagnosisStatus
        try:
            status_enum = DiagnosisStatus(status.lower()) if status else DiagnosisStatus.ACTIVE
        except ValueError:
            status_enum = DiagnosisStatus.ACTIVE
        with self.get_session() as session:
            dx = Diagnosis(
                patient_id=patient_id,
                diagnosed_by_id=diagnosed_by_id,
                description=description.strip(),
                icd10_code=(icd10_code or "").strip().upper() or None,
                status=status_enum,
                notes=notes.strip() if notes else None,
                diagnosis_date=diagnosis_date or date.today(),
            )
            session.add(dx)
            session.flush()
            return dx.id

    def get_diagnosis(self, diagnosis_id: int) -> dict | None:
        with self.get_session() as session:
            d = session.get(Diagnosis, diagnosis_id)
            if d:
                return self._diagnosis_to_dict(d)
        return None

    def get_patient_diagnoses(self, patient_id: int,
                              active_only: bool = False) -> list[dict]:
        with self.get_session() as session:
            from database.models import DiagnosisStatus
            q = session.query(Diagnosis).filter_by(patient_id=patient_id)
            if active_only:
                q = q.filter(Diagnosis.status != DiagnosisStatus.RESOLVED)
            dxs = q.order_by(desc(Diagnosis.diagnosis_date)).all()
            return [self._diagnosis_to_dict(d) for d in dxs]

    @staticmethod
    def _diagnosis_to_dict(d: Diagnosis) -> dict:
        return {
            "id": d.id,
            "patient_id": d.patient_id,
            "icd10_code": d.icd10_code,
            "description": d.description,
            "status": d.status.value if d.status else None,
            "diagnosis_date": d.diagnosis_date.isoformat() if d.diagnosis_date else None,
            "diagnosed_by_id": d.diagnosed_by_id,
            "diagnosed_by": d.diagnosed_by.display_title if d.diagnosed_by else "",
            "diagnosed_by_npi": d.diagnosed_by.npi if d.diagnosed_by else None,
            "notes": d.notes,
        }

    # ── Allergy CRUD ───────────────────────────────────────────────────────

    def add_allergy(self, **kwargs) -> int:
        with self.get_session() as session:
            allergy = Allergy(**kwargs)
            session.add(allergy)
            session.flush()
            return allergy.id

    def get_patient_allergies(self, patient_id: int) -> list[dict]:
        with self.get_session() as session:
            allergies = session.query(Allergy).filter_by(patient_id=patient_id).all()
            return [{
                "id": a.id, "allergen": a.allergen, "reaction": a.reaction,
                "severity": a.severity.value if a.severity else None,
                "noted_date": a.noted_date.isoformat() if a.noted_date else None
            } for a in allergies]

    # ── Medical Record CRUD ────────────────────────────────────────────────

    def add_medical_record(self, **kwargs) -> int:
        with self.get_session() as session:
            rec = MedicalRecord(**kwargs)
            session.add(rec)
            session.flush()
            return rec.id

    def get_patient_records(self, patient_id: int, record_type: str = None) -> list[dict]:
        with self.get_session() as session:
            q = session.query(MedicalRecord).filter_by(patient_id=patient_id)
            if record_type:
                from database.models import RecordType
                try:
                    q = q.filter(MedicalRecord.record_type == RecordType(record_type))
                except ValueError:
                    pass
            records = q.order_by(desc(MedicalRecord.record_date)).all()
            return [{
                "id": r.id, "record_type": r.record_type.value if r.record_type else "",
                "title": r.title, "content": r.content,
                "record_date": r.record_date.isoformat() if r.record_date else None,
                "provider": r.provider.display_title if r.provider else "",
                "created_at": r.created_at.isoformat() if r.created_at else None
            } for r in records]

    # ── Invoice/Payment CRUD ───────────────────────────────────────────────

    def create_invoice(self, patient_id: int, items: list[dict],
                       notes: str = "", due_days: int = 30) -> int:
        with self.get_session() as session:
            inv_number = f"INV-{uuid.uuid4().hex[:8].upper()}"
            subtotal = sum(i.get("total_price", 0) for i in items)
            tax = round(subtotal * 0.0, 2)
            total = subtotal + tax
            inv = Invoice(
                patient_id=patient_id, invoice_number=inv_number,
                invoice_date=date.today(), due_date=date.today() + timedelta(days=due_days),
                subtotal=subtotal, tax=tax, total_amount=total,
                balance_due=total, status=InvoiceStatus.SENT, notes=notes
            )
            session.add(inv)
            session.flush()
            for item_data in items:
                ii = InvoiceItem(
                    invoice_id=inv.id,
                    description=item_data.get("description", ""),
                    service_code=item_data.get("service_code", ""),
                    quantity=item_data.get("quantity", 1),
                    unit_price=item_data.get("unit_price", 0),
                    total_price=item_data.get("total_price", 0),
                    prescription_item_id=item_data.get("prescription_item_id")
                )
                session.add(ii)
            return inv.id

    def find_invoice_for_prescription(self, rx_id: int) -> int | None:
        """Id of the open (not cancelled) invoice that already bills this
        prescription, or None."""
        with self.get_session() as session:
            inv = (session.query(Invoice)
                   .join(InvoiceItem)
                   .join(PrescriptionItem,
                         InvoiceItem.prescription_item_id == PrescriptionItem.id)
                   .filter(PrescriptionItem.prescription_id == rx_id,
                           Invoice.status != InvoiceStatus.CANCELLED)
                   .first())
            return inv.id if inv else None

    def create_invoice_from_prescription(self, rx_id: int) -> int | None:
        """Bill a prescription once. If it's already on an open invoice, that
        invoice's id is returned and nothing new is created."""
        existing = self.find_invoice_for_prescription(rx_id)
        if existing:
            return existing
        with self.get_session() as session:
            rx = session.get(Prescription, rx_id)
            if not rx:
                return None
            patient_id = rx.patient_id
            items = []
            for pi in rx.items:
                med = session.get(Medication, pi.medication_id)
                items.append({
                    "description": f"{med.brand_name} ({med.generic_name}) - {pi.dosage}" if med else pi.dosage,
                    "service_code": "RX",
                    "quantity": pi.quantity,
                    "unit_price": float(pi.unit_price) if pi.unit_price else 0,
                    "total_price": float(pi.total_price) if pi.total_price else 0,
                    "prescription_item_id": pi.id
                })
            # Add consultation fee
            items.append({
                "description": "Medical Consultation",
                "service_code": "99213",
                "quantity": 1,
                "unit_price": 150.00,
                "total_price": 150.00
            })
        return self.create_invoice(patient_id, items)

    def get_invoice(self, invoice_id: int) -> dict | None:
        with self.get_session() as session:
            inv = session.get(Invoice, invoice_id)
            if inv:
                return self._invoice_to_dict(inv)
        return None

    def get_patient_invoices(self, patient_id: int) -> list[dict]:
        with self.get_session() as session:
            invs = session.query(Invoice).filter_by(patient_id=patient_id)\
                .order_by(desc(Invoice.invoice_date)).all()
            return [self._invoice_to_dict(i) for i in invs]

    def get_all_invoices(self, status: str = None) -> list[dict]:
        with self.get_session() as session:
            q = session.query(Invoice).order_by(desc(Invoice.invoice_date))
            if status:
                try:
                    q = q.filter(Invoice.status == InvoiceStatus(status))
                except ValueError:
                    pass
            return [self._invoice_to_dict(i) for i in q.limit(500).all()]

    def get_outstanding_invoices(self) -> list[dict]:
        with self.get_session() as session:
            invs = session.query(Invoice).filter(
                Invoice.status.in_([InvoiceStatus.SENT, InvoiceStatus.PARTIAL, InvoiceStatus.OVERDUE])
            ).order_by(Invoice.due_date).all()
            return [self._invoice_to_dict(i) for i in invs]

    # Methods a patient may choose when paying their own bill. Insurance, cash
    # and check payments are recorded by staff, never self-reported.
    _PATIENT_PAYMENT_METHODS = {
        "credit_card": "credit_card", "credit card": "credit_card",
        "debit_card": "debit_card", "debit card": "debit_card",
        "hsa/fsa": "debit_card",
        "online": "online", "ach": "online", "ach bank transfer": "online",
        "bank transfer": "online", "bank account (ach)": "online",
    }

    @classmethod
    def patient_payment_method(cls, method) -> str | None:
        """Map a patient-chosen payment method (an enum value, or a label the
        mobile apps send) to a PaymentMethod value, or None if a patient may
        not pay that way."""
        if not isinstance(method, str):
            return None
        return cls._PATIENT_PAYMENT_METHODS.get(method.strip().lower())

    def record_payment(self, invoice_id: int, amount: float,
                       payment_method: str = "online",
                       portal_account_id: int = None,
                       transaction_ref: str = None, notes: str = "") -> int:
        with self.get_session() as session:
            inv = session.get(Invoice, invoice_id)
            if not inv:
                return -1
            payment = Payment(
                invoice_id=invoice_id,
                portal_account_id=portal_account_id,
                amount=amount,
                payment_method=PaymentMethod(payment_method),
                transaction_reference=transaction_ref or f"TXN-{uuid.uuid4().hex[:10].upper()}",
                status=PaymentStatus.COMPLETED,
                notes=notes
            )
            session.add(payment)
            inv.amount_paid = round(float(inv.amount_paid or 0) + amount, 2)
            inv.balance_due = round(float(inv.total_amount or 0) - float(inv.amount_paid), 2)
            if inv.balance_due <= 0:
                inv.balance_due = 0
                inv.status = InvoiceStatus.PAID
            else:
                inv.status = InvoiceStatus.PARTIAL
            session.flush()
            return payment.id

    def get_payment_history(self, patient_id: int = None, invoice_id: int = None) -> list[dict]:
        with self.get_session() as session:
            q = session.query(Payment)
            if invoice_id:
                q = q.filter_by(invoice_id=invoice_id)
            elif patient_id:
                q = q.join(Invoice).filter(Invoice.patient_id == patient_id)
            payments = q.order_by(desc(Payment.payment_date)).all()
            return [{
                "id": p.id, "invoice_id": p.invoice_id,
                "invoice_number": p.invoice.invoice_number if p.invoice else "",
                "amount": float(p.amount), "payment_method": p.payment_method.value,
                "transaction_reference": p.transaction_reference,
                "payment_date": p.payment_date.isoformat() if p.payment_date else None,
                "status": p.status.value, "notes": p.notes
            } for p in payments]

    @staticmethod
    def _invoice_to_dict(inv: Invoice) -> dict:
        items = [{
            "id": ii.id, "description": ii.description,
            "service_code": ii.service_code, "quantity": ii.quantity,
            "unit_price": float(ii.unit_price), "total_price": float(ii.total_price)
        } for ii in inv.items]
        return {
            "id": inv.id, "invoice_number": inv.invoice_number,
            "patient_id": inv.patient_id,
            "patient_name": inv.patient.full_name if inv.patient else "",
            "invoice_date": inv.invoice_date.isoformat() if inv.invoice_date else None,
            "due_date": inv.due_date.isoformat() if inv.due_date else None,
            "subtotal": float(inv.subtotal or 0), "tax": float(inv.tax or 0),
            "discount": float(inv.discount or 0),
            "total_amount": float(inv.total_amount or 0),
            "amount_paid": float(inv.amount_paid or 0),
            "balance_due": float(inv.balance_due or 0),
            "status": inv.status.value, "notes": inv.notes,
            "items": items
        }

    # ── Insurance CRUD ─────────────────────────────────────────────────────

    def add_insurance(self, **kwargs) -> int:
        with self.get_session() as session:
            ins = Insurance(**kwargs)
            session.add(ins)
            session.flush()
            return ins.id

    def get_patient_insurance(self, patient_id: int) -> list[dict]:
        with self.get_session() as session:
            records = session.query(Insurance).filter_by(patient_id=patient_id).all()
            return [{
                "id": i.id, "provider_name": i.provider_name,
                "policy_number": i.policy_number, "group_number": i.group_number,
                "subscriber_name": i.subscriber_name,
                "copay_amount": float(i.copay_amount) if i.copay_amount else 0,
                "coverage_type": i.coverage_type.value if i.coverage_type else "",
                "effective_date": i.effective_date.isoformat() if i.effective_date else None,
                "expiry_date": i.expiry_date.isoformat() if i.expiry_date else None,
                "is_active": i.is_active
            } for i in records]

    # ── Audit Log ──────────────────────────────────────────────────────────

    def log_action(self, user_id: int, action: str, entity_type: str = "",
                   entity_id: int = None, details: dict = None, ip: str = "",
                   user_agent: str = ""):
        """
        Append to the hash-chained audit log. Every row references the
        previous row's SHA-256 so tampering is detectable with
        `security.audit.verify_audit_chain()`.
        """
        from security.audit import AuditChain
        AuditChain(self).append(
            user_id=user_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            details=details,
            ip=ip,
            user_agent=user_agent,
        )

    def get_recent_activity(self, limit: int = 10) -> list[dict]:
        with self.get_session() as session:
            logs = session.query(AuditLog).order_by(desc(AuditLog.timestamp)).limit(limit).all()
            return [{
                "id": l.id, "action": l.action, "entity_type": l.entity_type,
                "entity_id": l.entity_id,
                "user": l.user.display_title if l.user else "System",
                "timestamp": l.timestamp.isoformat() if l.timestamp else None,
                "details": json.loads(l.details_json) if l.details_json else {}
            } for l in logs]

    # ── Dashboard Statistics ───────────────────────────────────────────────

    def get_dashboard_stats(self) -> dict:
        with self.get_session() as session:
            patient_count = session.query(func.count(Patient.id)).filter_by(is_active=True).scalar() or 0
            active_rx = session.query(func.count(Prescription.id)).filter_by(
                status=PrescriptionStatus.ACTIVE).scalar() or 0

            today_start = datetime.combine(date.today(), datetime.min.time())
            today_end = datetime.combine(date.today(), datetime.max.time())
            today_appts = session.query(func.count(Appointment.id)).filter(
                Appointment.scheduled_datetime.between(today_start, today_end)
            ).scalar() or 0

            month_start = date.today().replace(day=1)
            monthly_revenue = session.query(func.sum(Payment.amount)).filter(
                Payment.status == PaymentStatus.COMPLETED,
                Payment.payment_date >= datetime.combine(month_start, datetime.min.time())
            ).scalar() or 0

            pending_bills = session.query(func.sum(Invoice.balance_due)).filter(
                Invoice.status.in_([InvoiceStatus.SENT, InvoiceStatus.PARTIAL, InvoiceStatus.OVERDUE])
            ).scalar() or 0

            controlled_rx = session.query(func.count(PrescriptionItem.id)).join(Medication).filter(
                Medication.is_controlled == True
            ).scalar() or 0

            today_revenue = session.query(func.sum(Payment.amount)).filter(
                Payment.status == PaymentStatus.COMPLETED,
                Payment.payment_date.between(today_start, today_end)
            ).scalar() or 0

            return {
                "patient_count": patient_count,
                "active_prescriptions": active_rx,
                "today_appointments": today_appts,
                "monthly_revenue": float(monthly_revenue),
                "today_revenue": float(today_revenue or 0),
                "pending_bills": float(pending_bills),
                "controlled_substances": controlled_rx
            }

    def get_revenue_by_month(self, months: int = 12) -> list[dict]:
        with self.get_session() as session:
            results = []
            for i in range(months - 1, -1, -1):
                first = date.today().replace(day=1)
                y, m = divmod(first.year * 12 + first.month - 1 - i, 12)
                d = month_start = date(y, m + 1, 1)
                if d.month == 12:
                    month_end = d.replace(year=d.year + 1, month=1, day=1) - timedelta(days=1)
                else:
                    month_end = d.replace(month=d.month + 1, day=1) - timedelta(days=1)
                revenue = session.query(func.sum(Payment.amount)).filter(
                    Payment.status == PaymentStatus.COMPLETED,
                    Payment.payment_date >= datetime.combine(month_start, datetime.min.time()),
                    Payment.payment_date <= datetime.combine(month_end, datetime.max.time())
                ).scalar() or 0
                results.append({
                    "month": month_start.strftime("%b %Y"),
                    "revenue": float(revenue)
                })
            return results

    def get_top_medications(self, limit: int = 10) -> list[dict]:
        with self.get_session() as session:
            results = session.query(
                Medication.brand_name,
                func.count(PrescriptionItem.id).label("count")
            ).join(PrescriptionItem).group_by(Medication.id)\
                .order_by(desc("count")).limit(limit).all()
            return [{"name": r[0], "count": r[1]} for r in results]

    def get_patient_demographics(self) -> dict:
        with self.get_session() as session:
            from database.models import Gender
            results = {}
            for g in Gender:
                count = session.query(func.count(Patient.id)).filter_by(
                    gender=g, is_active=True).scalar() or 0
                results[g.value] = count
            return results

    # ── Insurance Claims ────────────────────────────────────────────────

    _OPEN_CLAIM_STATUSES = (InsuranceClaimStatus.SUBMITTED,
                            InsuranceClaimStatus.IN_REVIEW,
                            InsuranceClaimStatus.APPEALED)

    def submit_insurance_claim(self, invoice_id: int, insurance_id: int,
                               patient_id: int, claimed_amount: float,
                               copay_amount: float = 0, notes: str = "") -> int:
        with self.get_session() as session:
            open_claim = session.query(InsuranceClaim).filter(
                InsuranceClaim.invoice_id == invoice_id,
                InsuranceClaim.status.in_(self._OPEN_CLAIM_STATUSES),
            ).first()
            if open_claim:
                raise ClaimAlreadyOpenError(
                    f"Invoice already has an open claim ({open_claim.claim_number}).")
            claim_number = f"CLM-{uuid.uuid4().hex[:10].upper()}"
            claim = InsuranceClaim(
                invoice_id=invoice_id, insurance_id=insurance_id,
                patient_id=patient_id, claim_number=claim_number,
                claimed_amount=claimed_amount, copay_amount=copay_amount,
                notes=notes
            )
            session.add(claim)
            session.flush()
            return claim.id

    def get_insurance_claims(self, patient_id: int = None,
                             invoice_id: int = None) -> list[dict]:
        with self.get_session() as session:
            q = session.query(InsuranceClaim)
            if patient_id:
                q = q.filter_by(patient_id=patient_id)
            if invoice_id:
                q = q.filter_by(invoice_id=invoice_id)
            claims = q.order_by(desc(InsuranceClaim.created_at)).all()
            return [{
                "id": c.id, "claim_number": c.claim_number,
                "invoice_id": c.invoice_id,
                "insurance_id": c.insurance_id,
                "insurance_provider": c.insurance.provider_name if c.insurance else "",
                "policy_number": c.insurance.policy_number if c.insurance else "",
                "patient_id": c.patient_id,
                "status": c.status.value,
                "submitted_date": c.submitted_date.isoformat() if c.submitted_date else None,
                "response_date": c.response_date.isoformat() if c.response_date else None,
                "claimed_amount": float(c.claimed_amount),
                "approved_amount": float(c.approved_amount or 0),
                "copay_amount": float(c.copay_amount or 0),
                "deductible_applied": float(c.deductible_applied or 0),
                "denial_reason": c.denial_reason,
                "notes": c.notes
            } for c in claims]

    def update_insurance_claim(self, claim_id: int, **kwargs) -> bool:
        with self.get_session() as session:
            claim = session.get(InsuranceClaim, claim_id)
            if not claim:
                return False
            for k, v in kwargs.items():
                if k == "status":
                    v = InsuranceClaimStatus(v)
                if hasattr(claim, k):
                    setattr(claim, k, v)
            return True

    def process_insurance_payment(self, claim_id: int, approved_amount: float,
                                  copay_amount: float = 0,
                                  deductible: float = 0) -> dict:
        """Process an approved insurance claim into actual payments."""
        with self.get_session() as session:
            claim = session.get(InsuranceClaim, claim_id)
            if not claim:
                return {"error": "Claim not found"}
            if claim.status not in (InsuranceClaimStatus.SUBMITTED,
                                    InsuranceClaimStatus.IN_REVIEW):
                return {"error": f"Claim is already {claim.status.value}"}
            if not (0 <= deductible <= approved_amount <= float(claim.claimed_amount)):
                return {"error": "Approved amount must be between the deductible and the claimed amount"}

            claim.approved_amount = approved_amount
            claim.copay_amount = copay_amount
            claim.deductible_applied = deductible
            claim.status = InsuranceClaimStatus.APPROVED
            claim.response_date = date.today()

            # Record insurance payment on the invoice
            insurance_pays = approved_amount - deductible
            if insurance_pays > 0:
                inv = session.get(Invoice, claim.invoice_id)
                if inv:
                    payment = Payment(
                        invoice_id=inv.id, amount=insurance_pays,
                        payment_method=PaymentMethod.INSURANCE,
                        transaction_reference=f"INS-{claim.claim_number}",
                        status=PaymentStatus.COMPLETED,
                        notes=f"Insurance payment via {claim.insurance.provider_name}"
                    )
                    session.add(payment)
                    inv.amount_paid = round(float(inv.amount_paid or 0) + insurance_pays, 2)
                    inv.balance_due = round(float(inv.total_amount or 0) - float(inv.amount_paid), 2)
                    if inv.balance_due <= 0:
                        inv.balance_due = 0
                        inv.status = InvoiceStatus.PAID
                    else:
                        inv.status = InvoiceStatus.PARTIAL

            session.flush()
            return {
                "claim_id": claim.id,
                "insurance_paid": insurance_pays,
                "patient_copay": copay_amount,
                "remaining_balance": float(claim.invoice.balance_due) if claim.invoice else 0
            }

    # ── Symptoms & Conditions ─────────────────────────────────────────

    def search_symptoms(self, query: str = "", body_system: str = "") -> list[dict]:
        with self.get_session() as session:
            q = session.query(Symptom)
            if query:
                like = f"%{query}%"
                q = q.filter(or_(
                    Symptom.name.ilike(like),
                    Symptom.description.ilike(like)
                ))
            if body_system:
                q = q.filter(Symptom.body_system.ilike(f"%{body_system}%"))
            symptoms = q.order_by(Symptom.name).limit(100).all()
            return [{
                "id": s.id, "name": s.name, "description": s.description,
                "body_system": s.body_system,
                "icd10_codes": s.icd10_codes,
                "common_conditions": s.common_conditions,
                "is_emergency": s.is_emergency
            } for s in symptoms]

    def search_conditions(self, query: str = "", category: str = "") -> list[dict]:
        with self.get_session() as session:
            q = session.query(Condition)
            if query:
                like = f"%{query}%"
                q = q.filter(or_(
                    Condition.name.ilike(like),
                    Condition.icd10_code.ilike(like),
                    Condition.description.ilike(like)
                ))
            if category:
                q = q.filter(Condition.category.ilike(f"%{category}%"))
            conditions = q.order_by(Condition.name).limit(100).all()
            return [{
                "id": c.id, "name": c.name, "icd10_code": c.icd10_code,
                "category": c.category, "description": c.description,
                "common_symptoms": c.common_symptoms,
                "typical_medications": c.typical_medications,
                "prevalence": c.prevalence, "is_chronic": c.is_chronic
            } for c in conditions]

    def get_all_body_systems(self) -> list[str]:
        with self.get_session() as session:
            systems = session.query(Symptom.body_system).distinct().order_by(
                Symptom.body_system).all()
            return [s[0] for s in systems if s[0]]

    def get_all_condition_categories(self) -> list[str]:
        with self.get_session() as session:
            cats = session.query(Condition.category).distinct().order_by(
                Condition.category).all()
            return [c[0] for c in cats if c[0]]

    def is_database_empty(self) -> bool:
        with self.get_session() as session:
            return session.query(func.count(User.id)).scalar() == 0

    # ── HIPAA: PHI access log ─────────────────────────────────────────────

    def log_phi_access(self, *, actor_id: int | None, actor_type: str,
                       entity_type: str, entity_id: int | None,
                       reason: str = "treatment", endpoint: str = "",
                       method: str = "GET", ip: str = "",
                       user_agent: str = "", duration_ms: int = 0) -> int:
        with self.get_session() as session:
            row = PHIAccessLog(
                actor_id=actor_id, actor_type=actor_type or "staff",
                entity_type=entity_type, entity_id=entity_id,
                reason=reason, endpoint=endpoint[:200], method=method[:10],
                ip_address=ip, user_agent=user_agent[:300] if user_agent else None,
                duration_ms=duration_ms,
            )
            session.add(row)
            session.flush()
            return row.id

    def recent_phi_access(self, *, patient_id: int | None = None,
                          limit: int = 50) -> list[dict]:
        with self.get_session() as session:
            q = session.query(PHIAccessLog).order_by(desc(PHIAccessLog.accessed_at))
            if patient_id is not None:
                q = q.filter(
                    (PHIAccessLog.entity_type == "patient") & (PHIAccessLog.entity_id == patient_id)
                )
            rows = q.limit(limit).all()
            return [{
                "id": r.id, "actor_id": r.actor_id, "actor_type": r.actor_type,
                "entity_type": r.entity_type, "entity_id": r.entity_id,
                "reason": r.reason, "endpoint": r.endpoint, "method": r.method,
                "ip": r.ip_address, "accessed_at": r.accessed_at.isoformat() if r.accessed_at else None,
                "duration_ms": r.duration_ms,
            } for r in rows]

    # ── HIPAA: failed login history ───────────────────────────────────────

    def record_failed_login(self, *, username: str, account_type: str = "staff",
                            ip: str = "", user_agent: str = "",
                            reason: str = "bad_credentials") -> None:
        with self.get_session() as session:
            session.add(FailedLogin(
                username=username[:100], account_type=account_type,
                ip_address=ip, user_agent=user_agent[:300] if user_agent else None,
                reason=reason[:60],
            ))

    # ── HIPAA: password history ───────────────────────────────────────────

    def get_password_history(self, *, account_type: str, account_id: int,
                             limit: int = 5) -> list[str]:
        with self.get_session() as session:
            rows = (session.query(PasswordHistory)
                           .filter_by(account_type=account_type, account_id=account_id)
                           .order_by(desc(PasswordHistory.changed_at))
                           .limit(limit).all())
            return [r.password_hash for r in rows]

    def push_password_history(self, *, account_type: str, account_id: int,
                              password_hash: str, keep: int = 5) -> None:
        with self.get_session() as session:
            session.add(PasswordHistory(
                account_type=account_type, account_id=account_id,
                password_hash=password_hash,
            ))
            session.flush()
            stale = (session.query(PasswordHistory)
                            .filter_by(account_type=account_type, account_id=account_id)
                            .order_by(desc(PasswordHistory.changed_at))
                            .offset(keep).all())
            for row in stale:
                session.delete(row)

    # ── HIPAA: MFA (TOTP) ─────────────────────────────────────────────────

    def enroll_mfa(self, *, account_type: str, account_id: int,
                   secret_encrypted: str, backup_codes_encrypted: str) -> int:
        with self.get_session() as session:
            session.query(MFASecret).filter_by(
                account_type=account_type, account_id=account_id
            ).delete()
            row = MFASecret(
                account_type=account_type, account_id=account_id,
                secret_encrypted=secret_encrypted,
                backup_codes_json=backup_codes_encrypted,
                confirmed_at=_naive_utc_now(),
            )
            session.add(row)
            session.flush()
            return row.id

    def get_mfa_secret(self, *, account_type: str, account_id: int) -> dict | None:
        """The account's confirmed TOTP secret; a set-up still waiting for
        its first code doesn't count."""
        with self.get_session() as session:
            row = session.query(MFASecret).filter(
                MFASecret.account_type == account_type,
                MFASecret.account_id == account_id,
                MFASecret.confirmed_at.isnot(None),
            ).first()
            if not row:
                return None
            return {
                "id": row.id,
                "secret_encrypted": row.secret_encrypted,
                "backup_codes_json": row.backup_codes_json,
            }

    def record_mfa_use(self, *, account_type: str, account_id: int) -> None:
        with self.get_session() as session:
            row = session.query(MFASecret).filter_by(
                account_type=account_type, account_id=account_id
            ).first()
            if row:
                row.last_used_at = _naive_utc_now()

    # ── HIPAA: emergency access / break-glass ─────────────────────────────

    def create_emergency_access_grant(self, *, user_id: int, patient_id: int,
                                      justification: str,
                                      expires_at: datetime,
                                      ip: str = "", user_agent: str = "") -> int:
        with self.get_session() as session:
            grant = EmergencyAccessGrantRec(
                user_id=user_id, patient_id=patient_id,
                justification=justification, expires_at=expires_at,
                ip_address=ip, user_agent=user_agent[:300] if user_agent else None,
            )
            session.add(grant)
            session.flush()
            return grant.id

    def get_active_emergency_access(self, *, user_id: int, patient_id: int) -> dict | None:
        with self.get_session() as session:
            row = (session.query(EmergencyAccessGrantRec)
                          .filter(EmergencyAccessGrantRec.user_id == user_id,
                                  EmergencyAccessGrantRec.patient_id == patient_id,
                                  EmergencyAccessGrantRec.expires_at > _naive_utc_now())
                          .order_by(desc(EmergencyAccessGrantRec.granted_at)).first())
            if not row:
                return None
            return {
                "id": row.id, "user_id": row.user_id, "patient_id": row.patient_id,
                "justification": row.justification,
                "granted_at": row.granted_at.isoformat(),
                "expires_at": row.expires_at.isoformat(),
            }

    # ── Consent management ───────────────────────────────────────────────

    def record_consent(self, *, patient_id: int, consent_type: str,
                       scope: str = "", expires_at: datetime | None = None,
                       witness_user_id: int | None = None,
                       signature_hash: str = "", document_ref: str = "") -> int:
        with self.get_session() as session:
            row = PatientConsent(
                patient_id=patient_id,
                consent_type=ConsentType(consent_type),
                status=ConsentStatus.GRANTED,
                scope=scope, expires_at=expires_at,
                witnessed_by_user_id=witness_user_id,
                signature_hash=signature_hash[:64] if signature_hash else None,
                document_ref=document_ref[:500] if document_ref else None,
            )
            session.add(row)
            session.flush()
            return row.id

    def revoke_consent(self, consent_id: int) -> bool:
        with self.get_session() as session:
            row = session.get(PatientConsent, consent_id)
            if not row:
                return False
            row.status = ConsentStatus.REVOKED
            row.revoked_at = _naive_utc_now()
            return True

    def get_patient_consents(self, patient_id: int) -> list[dict]:
        with self.get_session() as session:
            rows = (session.query(PatientConsent)
                           .filter_by(patient_id=patient_id)
                           .order_by(desc(PatientConsent.granted_at)).all())
            return [{
                "id": r.id,
                "consent_type": r.consent_type.value if r.consent_type else None,
                "status": r.status.value if r.status else None,
                "scope": r.scope, "granted_at": r.granted_at.isoformat() if r.granted_at else None,
                "expires_at": r.expires_at.isoformat() if r.expires_at else None,
                "revoked_at": r.revoked_at.isoformat() if r.revoked_at else None,
                "signature_hash": r.signature_hash,
                "document_ref": r.document_ref,
            } for r in rows]

    def has_active_consent(self, patient_id: int, consent_type: str) -> bool:
        with self.get_session() as session:
            row = (session.query(PatientConsent)
                          .filter_by(patient_id=patient_id,
                                     consent_type=ConsentType(consent_type),
                                     status=ConsentStatus.GRANTED)
                          .order_by(desc(PatientConsent.granted_at)).first())
            if not row:
                return False
            if row.expires_at and row.expires_at < _naive_utc_now():
                return False
            return True

    # ── Secure messaging ─────────────────────────────────────────────────

    def create_message_thread(self, *, patient_id: int, provider_id: int | None,
                              subject: str) -> int:
        with self.get_session() as session:
            row = MessageThread(
                patient_id=patient_id, provider_id=provider_id,
                subject=subject[:200],
            )
            session.add(row)
            session.flush()
            return row.id

    def post_secure_message(self, *, thread_id: int, sender_type: str,
                            sender_id: int, body_plain: str) -> int:
        from security.encryption import encrypt_field
        cipher = encrypt_field(body_plain)
        with self.get_session() as session:
            thread = session.get(MessageThread, thread_id)
            if not thread:
                raise ValueError(f"Thread {thread_id} not found")
            msg = SecureMessage(
                thread_id=thread_id, sender_type=sender_type,
                sender_id=sender_id, body_encrypted=cipher,
            )
            session.add(msg)
            thread.last_message_at = _naive_utc_now()
            session.flush()
            return msg.id

    def get_message_threads(self, *, patient_id: int | None = None,
                            provider_id: int | None = None,
                            reader_type: str | None = None) -> list[dict]:
        """List threads with participant names and unread counts.

        `reader_type` ("staff" | "patient") controls whose perspective the
        unread count reflects: for a staff reader, unread = messages sent
        by patients that the reader has not yet seen, and vice versa.
        """
        with self.get_session() as session:
            q = session.query(MessageThread)
            if patient_id is not None:
                q = q.filter(MessageThread.patient_id == patient_id)
            if provider_id is not None:
                q = q.filter(MessageThread.provider_id == provider_id)
            rows = q.order_by(desc(MessageThread.last_message_at)).all()
            out = []
            for t in rows:
                if reader_type == "staff":
                    unread = sum(1 for m in t.messages
                                 if m.sender_type == "patient" and m.read_at is None)
                elif reader_type == "patient":
                    unread = sum(1 for m in t.messages
                                 if m.sender_type == "staff" and m.read_at is None)
                else:
                    unread = sum(1 for m in t.messages if m.read_at is None)
                patient_name = (f"{t.patient.first_name} {t.patient.last_name}"
                                if t.patient else "")
                provider_name = t.provider.display_title if t.provider else ""
                out.append({
                    "id": t.id,
                    "patient_id": t.patient_id,
                    "patient_name": patient_name,
                    "provider_id": t.provider_id,
                    "provider_name": provider_name,
                    "subject": t.subject,
                    "is_closed": t.is_closed,
                    "created_at": t.created_at.isoformat() if t.created_at else None,
                    "last_message_at": t.last_message_at.isoformat() if t.last_message_at else None,
                    "message_count": len(t.messages),
                    "unread_count": unread,
                })
            return out

    def get_message_thread(self, thread_id: int) -> dict | None:
        with self.get_session() as session:
            t = session.get(MessageThread, thread_id)
            if not t:
                return None
            patient_name = (f"{t.patient.first_name} {t.patient.last_name}"
                            if t.patient else "")
            provider_name = t.provider.display_title if t.provider else ""
            return {
                "id": t.id,
                "patient_id": t.patient_id,
                "patient_name": patient_name,
                "provider_id": t.provider_id,
                "provider_name": provider_name,
                "subject": t.subject,
                "is_closed": t.is_closed,
                "created_at": t.created_at.isoformat() if t.created_at else None,
                "last_message_at": t.last_message_at.isoformat() if t.last_message_at else None,
            }

    def close_message_thread(self, thread_id: int) -> bool:
        with self.get_session() as session:
            t = session.get(MessageThread, thread_id)
            if not t:
                return False
            t.is_closed = True
            return True

    def get_thread_messages(self, thread_id: int) -> list[dict]:
        from security.encryption import decrypt_field
        with self.get_session() as session:
            thread = session.get(MessageThread, thread_id)
            if not thread:
                return []
            out = []
            for m in thread.messages:
                try:
                    body = decrypt_field(m.body_encrypted)
                except Exception:
                    body = "[decryption error]"
                out.append({
                    "id": m.id, "sender_type": m.sender_type,
                    "sender_id": m.sender_id, "body": body,
                    "sent_at": m.sent_at.isoformat() if m.sent_at else None,
                    "read_at": m.read_at.isoformat() if m.read_at else None,
                })
            return out

    def mark_messages_read(self, thread_id: int, reader_type: str) -> int:
        with self.get_session() as session:
            now = _naive_utc_now()
            q = (session.query(SecureMessage)
                        .filter(SecureMessage.thread_id == thread_id,
                                SecureMessage.read_at.is_(None),
                                SecureMessage.sender_type != reader_type))
            count = 0
            for msg in q.all():
                msg.read_at = now
                count += 1
            return count

    # ── Private provider notes (author-only) ─────────────────────────────

    def create_provider_note(self, *, patient_id: int, author_id: int,
                             body_plain: str, is_pinned: bool = False) -> int:
        from security.encryption import encrypt_field
        cipher = encrypt_field(body_plain)
        with self.get_session() as session:
            row = ProviderNote(
                patient_id=patient_id, author_id=author_id,
                body_encrypted=cipher, is_pinned=is_pinned,
            )
            session.add(row)
            session.flush()
            return row.id

    def list_provider_notes(self, *, patient_id: int, author_id: int) -> list[dict]:
        """Return notes authored by `author_id` for this patient only.
        Enforces author-only visibility at the query level.
        """
        from security.encryption import decrypt_field
        with self.get_session() as session:
            rows = (session.query(ProviderNote)
                           .filter(ProviderNote.patient_id == patient_id,
                                   ProviderNote.author_id == author_id)
                           .order_by(desc(ProviderNote.is_pinned),
                                     desc(ProviderNote.updated_at))
                           .all())
            out = []
            for n in rows:
                try:
                    body = decrypt_field(n.body_encrypted)
                except Exception:
                    body = "[decryption error]"
                out.append({
                    "id": n.id,
                    "patient_id": n.patient_id,
                    "author_id": n.author_id,
                    "body": body,
                    "is_pinned": n.is_pinned,
                    "created_at": n.created_at.isoformat() if n.created_at else None,
                    "updated_at": n.updated_at.isoformat() if n.updated_at else None,
                })
            return out

    def get_provider_note(self, note_id: int, *, author_id: int) -> dict | None:
        from security.encryption import decrypt_field
        with self.get_session() as session:
            n = session.get(ProviderNote, note_id)
            if not n or n.author_id != author_id:
                return None
            try:
                body = decrypt_field(n.body_encrypted)
            except Exception:
                body = "[decryption error]"
            return {
                "id": n.id, "patient_id": n.patient_id, "author_id": n.author_id,
                "body": body, "is_pinned": n.is_pinned,
                "created_at": n.created_at.isoformat() if n.created_at else None,
                "updated_at": n.updated_at.isoformat() if n.updated_at else None,
            }

    def update_provider_note(self, note_id: int, *, author_id: int,
                             body_plain: str | None = None,
                             is_pinned: bool | None = None) -> bool:
        from security.encryption import encrypt_field
        with self.get_session() as session:
            n = session.get(ProviderNote, note_id)
            if not n or n.author_id != author_id:
                return False
            if body_plain is not None:
                n.body_encrypted = encrypt_field(body_plain)
            if is_pinned is not None:
                n.is_pinned = is_pinned
            return True

    def delete_provider_note(self, note_id: int, *, author_id: int) -> bool:
        with self.get_session() as session:
            n = session.get(ProviderNote, note_id)
            if not n or n.author_id != author_id:
                return False
            session.delete(n)
            return True

    # ── Lab orders / results ─────────────────────────────────────────────

    def create_lab_order(self, *, patient_id: int, provider_id: int,
                         test_name: str, loinc_code: str = "",
                         priority: str = "routine",
                         clinical_indication: str = "") -> int:
        with self.get_session() as session:
            row = LabOrder(
                patient_id=patient_id, provider_id=provider_id,
                test_name=test_name[:300], loinc_code=loinc_code[:20],
                priority=priority[:20], clinical_indication=clinical_indication,
            )
            session.add(row)
            session.flush()
            return row.id

    def add_lab_result(self, *, order_id: int, analyte: str, value: str,
                       unit: str = "", reference_range: str = "",
                       flag: str = "normal", loinc_code: str = "",
                       notes: str = "") -> int:
        with self.get_session() as session:
            order = session.get(LabOrder, order_id)
            if not order:
                raise ValueError(f"Lab order {order_id} not found")
            row = LabResult(
                order_id=order_id, analyte=analyte[:200], value=value[:100],
                unit=unit[:30], reference_range=reference_range[:60],
                flag=LabResultFlag(flag), loinc_code=loinc_code[:20],
                notes=notes,
            )
            session.add(row)
            order.status = LabOrderStatus.RESULTED
            order.resulted_at = _naive_utc_now()
            session.flush()
            return row.id

    def get_patient_lab_orders(self, patient_id: int) -> list[dict]:
        with self.get_session() as session:
            orders = (session.query(LabOrder)
                             .filter_by(patient_id=patient_id)
                             .order_by(desc(LabOrder.ordered_at)).all())
            return [{
                "id": o.id, "test_name": o.test_name,
                "loinc_code": o.loinc_code, "status": o.status.value if o.status else None,
                "priority": o.priority,
                "ordered_at": o.ordered_at.isoformat() if o.ordered_at else None,
                "resulted_at": o.resulted_at.isoformat() if o.resulted_at else None,
                "results": [{
                    "id": r.id, "analyte": r.analyte, "value": r.value,
                    "unit": r.unit, "reference_range": r.reference_range,
                    "flag": r.flag.value if r.flag else None,
                    "resulted_at": r.resulted_at.isoformat() if r.resulted_at else None,
                } for r in o.results],
            } for o in orders]

    # ── Care plans ───────────────────────────────────────────────────────

    def create_care_plan(self, *, patient_id: int, author_id: int,
                         title: str, description: str = "",
                         goals: list | None = None,
                         interventions: list | None = None,
                         review_date: date | None = None) -> int:
        with self.get_session() as session:
            row = CarePlan(
                patient_id=patient_id, author_id=author_id,
                title=title[:300], description=description,
                goals_json=json.dumps(goals or []),
                interventions_json=json.dumps(interventions or []),
                review_on=review_date,
            )
            session.add(row)
            session.flush()
            return row.id

    def get_patient_care_plans(self, patient_id: int) -> list[dict]:
        with self.get_session() as session:
            plans = (session.query(CarePlan)
                            .filter_by(patient_id=patient_id)
                            .order_by(desc(CarePlan.started_on)).all())
            return [{
                "id": p.id, "title": p.title, "description": p.description,
                "status": p.status.value if p.status else None,
                "started_on": p.started_on.isoformat() if p.started_on else None,
                "review_on": p.review_on.isoformat() if p.review_on else None,
                "goals": json.loads(p.goals_json) if p.goals_json else [],
                "interventions": json.loads(p.interventions_json) if p.interventions_json else [],
            } for p in plans]

    # ── Immunizations ────────────────────────────────────────────────────

    def record_immunization(self, *, patient_id: int, vaccine_name: str,
                            cvx_code: str = "", dose_number: int | None = None,
                            route: str = "", site: str = "",
                            lot_number: str = "", manufacturer: str = "",
                            administered_by_id: int | None = None,
                            notes: str = "") -> int:
        with self.get_session() as session:
            row = Immunization(
                patient_id=patient_id, vaccine_name=vaccine_name[:200],
                cvx_code=cvx_code[:10], dose_number=dose_number,
                route=route[:50], site=site[:50],
                lot_number=lot_number[:50], manufacturer=manufacturer[:200],
                administered_by_id=administered_by_id, notes=notes,
            )
            session.add(row)
            session.flush()
            return row.id

    def get_patient_immunizations(self, patient_id: int) -> list[dict]:
        with self.get_session() as session:
            rows = (session.query(Immunization)
                           .filter_by(patient_id=patient_id)
                           .order_by(desc(Immunization.administered_at)).all())
            return [{
                "id": r.id, "vaccine_name": r.vaccine_name,
                "cvx_code": r.cvx_code, "dose_number": r.dose_number,
                "route": r.route, "site": r.site,
                "lot_number": r.lot_number, "manufacturer": r.manufacturer,
                "administered_at": r.administered_at.isoformat() if r.administered_at else None,
                "administered_by_id": r.administered_by_id,
                "notes": r.notes,
            } for r in rows]

    # ── Referrals ────────────────────────────────────────────────────────

    def create_referral(self, *, patient_id: int, referring_provider_id: int,
                        to_specialist_name: str, reason: str,
                        to_specialty: str = "",
                        to_organization: str = "") -> int:
        with self.get_session() as session:
            row = Referral(
                patient_id=patient_id,
                referring_provider_id=referring_provider_id,
                to_specialist_name=to_specialist_name[:200],
                to_specialty=to_specialty[:100],
                to_organization=to_organization[:200],
                reason=reason,
            )
            session.add(row)
            session.flush()
            return row.id

    def get_patient_referrals(self, patient_id: int) -> list[dict]:
        with self.get_session() as session:
            rows = (session.query(Referral)
                           .filter_by(patient_id=patient_id)
                           .order_by(desc(Referral.requested_at)).all())
            return [{
                "id": r.id,
                "to_specialist_name": r.to_specialist_name,
                "to_specialty": r.to_specialty,
                "to_organization": r.to_organization,
                "reason": r.reason,
                "status": r.status.value if r.status else None,
                "requested_at": r.requested_at.isoformat() if r.requested_at else None,
                "scheduled_for": r.scheduled_for.isoformat() if r.scheduled_for else None,
                "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                "notes": r.notes,
            } for r in rows]

    # ── Document vault ───────────────────────────────────────────────────

    def record_patient_document(self, *, patient_id: int, category: str,
                                filename_encrypted: str, content_type: str,
                                size_bytes: int, storage_ref: str,
                                sha256_ciphertext: str,
                                uploaded_by_id: int | None = None,
                                uploader_type: str = "staff") -> int:
        with self.get_session() as session:
            row = PatientDocument(
                patient_id=patient_id, category=category[:50],
                filename_encrypted=filename_encrypted[:500],
                content_type=content_type[:100],
                size_bytes=size_bytes,
                storage_ref=storage_ref[:500],
                sha256_ciphertext=sha256_ciphertext[:64],
                uploaded_by_id=uploaded_by_id,
                uploader_type=uploader_type,
            )
            session.add(row)
            session.flush()
            return row.id

    def list_patient_documents(self, patient_id: int) -> list[dict]:
        from security.encryption import decrypt_field
        with self.get_session() as session:
            rows = (session.query(PatientDocument)
                           .filter_by(patient_id=patient_id, is_active=True)
                           .order_by(desc(PatientDocument.uploaded_at)).all())
            out = []
            for r in rows:
                try:
                    fname = decrypt_field(r.filename_encrypted)
                except Exception:
                    fname = "(encrypted)"
                out.append({
                    "id": r.id, "category": r.category,
                    "filename": fname, "content_type": r.content_type,
                    "size_bytes": r.size_bytes,
                    "uploaded_at": r.uploaded_at.isoformat() if r.uploaded_at else None,
                    "storage_ref": r.storage_ref,
                })
            return out

    # ── Clinical Decision Support helpers ────────────────────────────────

    # Allergen names that stand for a whole drug class. Matched (lower case)
    # against a medication's generic name, brand name and drug class.
    _ALLERGY_CLASS_TERMS = {
        "penicillin": ("penicillin", "amoxicillin", "ampicillin"),
        "penicillins": ("penicillin", "amoxicillin", "ampicillin"),
        "cephalosporin": ("cephalosporin", "cef", "ceph"),
        "cephalosporins": ("cephalosporin", "cef", "ceph"),
        "sulfa": ("sulfa", "sulfonamide"),
        "sulfonamides": ("sulfa", "sulfonamide"),
        "nsaid": ("nsaid",),
        "nsaids": ("nsaid",),
        "aspirin": ("aspirin", "nsaid"),
        "codeine": ("codeine", "opioid"),
        "opioid": ("opioid",),
        "opioids": ("opioid",),
        "statin": ("statin",),
        "statins": ("statin",),
        "ace inhibitor": ("ace inhibitor",),
        "ace inhibitors": ("ace inhibitor",),
    }

    def cds_check_prescription(self, *, patient_id: int,
                               medication_id: int) -> dict:
        """
        Return a structured CDS report for prescribing `medication_id` to
        `patient_id`: current allergies that match, active prescriptions
        that duplicate the therapy class, and known drug-drug interactions.
        """
        warnings: list[dict] = []
        with self.get_session() as session:
            med = session.get(Medication, medication_id)
            if not med:
                return {"warnings": [], "medication": None}

            # Allergy cross-check: the allergen against the drug's names and
            # its drug class, so a penicillin allergy flags amoxicillin.
            allergies = session.query(Allergy).filter_by(patient_id=patient_id).all()
            names = " ".join([(med.generic_name or ""), (med.brand_name or ""),
                              (med.drug_class or "")]).lower()
            for a in allergies:
                aname = (a.allergen or "").strip().lower()
                terms = {aname} | set(self._ALLERGY_CLASS_TERMS.get(aname, ()))
                terms.discard("")
                if any(t in names for t in terms):
                    warnings.append({
                        "severity": a.severity.value if a.severity else "unknown",
                        "type": "allergy",
                        "message": f"Patient has documented allergy to {a.allergen}",
                    })

            # Active prescriptions for the same drug (any row sharing an
            # active ingredient), or another drug in the same class
            # (duplicate therapy).
            med_key = self._med_key(med)
            active_items = (session.query(PrescriptionItem)
                            .join(Prescription)
                            .filter(Prescription.patient_id == patient_id,
                                    Prescription.status == PrescriptionStatus.ACTIVE)
                            .all())
            for item in active_items:
                other = item.medication
                if other is None:
                    continue
                if other.id == medication_id or not self._med_key(other).isdisjoint(med_key):
                    msg = f"Patient already has an active prescription for {other.generic_name}"
                elif med.drug_class and other.drug_class == med.drug_class:
                    msg = (f"Patient already taking {other.generic_name} "
                           f"({med.drug_class})")
                else:
                    continue
                warnings.append({
                    "severity": "moderate",
                    "type": "duplicate_therapy",
                    "message": msg,
                })

            # Drug-drug interactions with current actives, matched by
            # active ingredient so every brand / NDC package of a drug warns.
            active_meds = {item.medication_id: item.medication
                           for item in active_items if item.medication is not None}
            if active_meds:
                rules = self._interaction_rules(session)
                seen = set()
                for other in active_meds.values():
                    for r in self._rules_between(rules, med_key, self._med_key(other)):
                        i = r["rule"]
                        if i.id in seen:
                            continue
                        seen.add(i.id)
                        warnings.append({
                            "severity": i.severity.value if i.severity else "unknown",
                            "type": "drug_interaction",
                            "message": i.description or "drug-drug interaction",
                        })

            return {
                "medication": {
                    "id": med.id, "generic_name": med.generic_name,
                    "brand_name": med.brand_name, "drug_class": med.drug_class,
                },
                "warnings": warnings,
            }

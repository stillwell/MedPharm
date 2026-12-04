# MedPharm ERP - Copyright (C) 2026 Enlightec Ltd.
# Licensed under the GNU General Public License v3.0 or later.
"""Regression tests for the four critical fixes in v1.7.7:

1. API tokens are never signed with a secret published in the source.
2. The Werkzeug debugger is off unless MEDPHARM_DEBUG turns it on.
3. Cancelled, expired and Schedule II prescriptions can't be refilled.
4. Secure messages are never encrypted with the public development key.
"""

import base64
import datetime as dt
import hashlib
import hmac
import importlib
import json
import multiprocessing
import os
import secrets
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Generated secrets go to a throwaway folder, never the real data/ folder.
# (Child processes started by the race test inherit the same folder.)
_SECRETS_TMP = (os.environ.get("MEDPHARM_TEST_SECRETS_DIR")
                or tempfile.mkdtemp(prefix="medpharm-secrets-"))
os.environ["MEDPHARM_TEST_SECRETS_DIR"] = _SECRETS_TMP
os.environ["MEDPHARM_SECRETS_DIR"] = _SECRETS_TMP
os.environ.setdefault("MEDPHARM_REQUIRE_TLS", "false")

PUBLISHED_SECRETS = [
    "medpharm-dev-secret-change-in-production",
    "dev-secret-do-not-use-in-production",
    "change-this-in-production",
]
PUBLIC_DEV_FIELD_KEY = base64.urlsafe_b64encode(
    hashlib.sha256(b"medpharm-dev-field-key-do-not-use-in-production").digest()
).decode("ascii")

try:
    import flask_cors  # noqa: F401
    HAVE_FLASK_CORS = True
except ImportError:
    HAVE_FLASK_CORS = False


def tearDownModule():
    shutil.rmtree(_SECRETS_TMP, ignore_errors=True)
    os.environ.pop("MEDPHARM_TEST_SECRETS_DIR", None)


def _forge_token(secret):
    """Mint an admin token exactly the way api/auth.py does, with any secret."""
    def b64(b):
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    now = int(time.time())
    payload = {"user_type": "staff", "user_id": 999, "patient_id": None,
               "username": "attacker", "role": "admin", "name": "x",
               "iat": now, "exp": now + 3600, "typ": "access"}
    p = b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = b64(hmac.new(secret.encode(), p.encode(), hashlib.sha256).digest())
    return f"{p}.{sig}"


def _seeded_db(folder):
    from database.db_manager import DatabaseManager
    from database.seed_data import seed_database
    dm = DatabaseManager(db_path=os.path.join(folder, "test.db"))
    dm.init_db()
    seed_database(dm)
    return dm


def _create_secret_in_child(queue):
    from security.config import load_or_create_secret
    queue.put(load_or_create_secret(".race_secret", lambda: secrets.token_hex(16)))


# ── 1. Forgeable API tokens ──────────────────────────────────────────────────

class JwtSecretTests(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get("MEDPHARM_JWT_SECRET")
        import security.config as config
        self.config = config
        config._JWT_SECRET = None

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("MEDPHARM_JWT_SECRET", None)
        else:
            os.environ["MEDPHARM_JWT_SECRET"] = self._saved
        self.config._JWT_SECRET = None

    def test_published_placeholders_are_ignored(self):
        for value in PUBLISHED_SECRETS:
            os.environ["MEDPHARM_JWT_SECRET"] = value
            self.config._JWT_SECRET = None
            self.assertNotIn(self.config.resolve_jwt_secret(), PUBLISHED_SECRETS)

    def test_configured_secret_is_used(self):
        os.environ["MEDPHARM_JWT_SECRET"] = "a-real-secret-" + secrets.token_hex(16)
        self.assertEqual(self.config.resolve_jwt_secret(),
                         os.environ["MEDPHARM_JWT_SECRET"])

    def test_generated_secret_is_kept_across_restarts(self):
        os.environ.pop("MEDPHARM_JWT_SECRET", None)
        first = self.config.resolve_jwt_secret()
        self.config._JWT_SECRET = None
        self.assertEqual(first, self.config.resolve_jwt_secret())
        self.assertGreaterEqual(len(first), 32)

    def test_processes_starting_together_share_one_secret(self):
        ctx = multiprocessing.get_context("spawn")
        queue = ctx.Queue()
        procs = [ctx.Process(target=_create_secret_in_child, args=(queue,)) for _ in range(6)]
        for p in procs:
            p.start()
        values = {queue.get(timeout=60) for _ in procs}
        for p in procs:
            p.join(timeout=60)
        self.assertEqual(len(values), 1, values)

    def test_launch_scripts_ship_no_secret(self):
        for name in ("start_cloud.sh", "install.sh"):
            text = (ROOT / name).read_text()
            self.assertNotIn("dev-secret-do-not-use-in-production", text, name)

    @unittest.skipUnless(HAVE_FLASK_CORS, "flask-cors not installed")
    def test_forged_admin_tokens_are_rejected(self):
        from api.app import create_cloud_app
        folder = tempfile.mkdtemp()
        try:
            client = create_cloud_app(_seeded_db(folder)).test_client()
            for value in PUBLISHED_SECRETS:
                r = client.get("/api/v1/staff/patients",
                               headers={"Authorization": f"Bearer {_forge_token(value)}"})
                self.assertEqual(r.status_code, 401, value)
            # Control: a real login still works.
            r = client.post("/api/v1/auth/login/staff",
                            json={"username": "dr.carter", "password": "doctor123"})
            self.assertEqual(r.status_code, 200)
            token = r.get_json()["access_token"]
            r = client.get("/api/v1/staff/patients",
                           headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(r.status_code, 200)
        finally:
            shutil.rmtree(folder, ignore_errors=True)


# ── 2. Werkzeug debugger ─────────────────────────────────────────────────────

class DebuggerTests(unittest.TestCase):
    def test_portal_debug_is_not_hardcoded(self):
        src = (ROOT / "run_web.py").read_text()
        self.assertNotIn("debug=True", src)
        self.assertIn('os.environ.get("MEDPHARM_DEBUG", "false")', src)

    def test_debug_mode_only_listens_locally(self):
        for name in ("run_web.py", "run_cloud.py"):
            src = (ROOT / name).read_text()
            self.assertIn('host = "127.0.0.1"', src, name)

    def test_cloud_launchers_default_debug_off(self):
        for name in ("start_cloud.sh", "install.sh"):
            text = (ROOT / name).read_text()
            self.assertNotIn("MEDPHARM_DEBUG:-true", text, name)


# ── 3. Unsafe refills ────────────────────────────────────────────────────────

class RefillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.mkdtemp()
        cls.dm = _seeded_db(cls.folder)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.folder, ignore_errors=True)

    def _rx(self, schedule, refills=3):
        from database.models import Medication, DrugSchedule
        with self.dm.get_session() as s:
            med = s.query(Medication).filter(
                Medication.schedule == DrugSchedule(schedule)).first()
            self.assertIsNotNone(med, f"no Schedule {schedule} drug in seed data")
            med_id = med.id
        rx_id = self.dm.create_prescription(patient_id=1, prescriber_id=1, items=[{
            "medication_id": med_id, "dosage": "1 tab", "quantity": 30,
            "refills_allowed": refills}])
        return rx_id, self.dm.get_prescription(rx_id)["items"][0]["id"]

    def test_active_prescription_refills_normally(self):
        rx_id, item_id = self._rx("none")
        self.assertTrue(self.dm.refill_prescription_item(item_id))
        self.assertEqual(self.dm.get_prescription(rx_id)["items"][0]["refills_used"], 1)

    def test_cancelled_prescription_is_refused(self):
        rx_id, item_id = self._rx("none")
        self.dm.update_prescription_status(rx_id, "cancelled")
        self.assertFalse(self.dm.refill_prescription_item(item_id))
        self.assertEqual(self.dm.get_prescription(rx_id)["items"][0]["refills_used"], 0)

    def test_expired_prescription_is_refused(self):
        from database.models import Prescription
        rx_id, item_id = self._rx("none")
        with self.dm.get_session() as s:
            s.get(Prescription, rx_id).expiry_date = dt.date.today() - dt.timedelta(days=1)
        self.assertFalse(self.dm.refill_prescription_item(item_id))

    def test_schedule_ii_is_saved_without_refills_and_refused(self):
        from database.models import PrescriptionItem
        rx_id, item_id = self._rx("II", refills=5)
        self.assertEqual(self.dm.get_prescription(rx_id)["items"][0]["refills_allowed"], 0)
        # Rows saved before this fix may still carry refills; they're refused too.
        with self.dm.get_session() as s:
            s.get(PrescriptionItem, item_id).refills_allowed = 5
        self.assertFalse(self.dm.refill_prescription_item(item_id))


# ── 4. Secure-message encryption ─────────────────────────────────────────────

def _old_fallback_encrypt(key, plaintext):
    """The no-`cryptography` format written by v1.7.6 and earlier."""
    fkey = hashlib.pbkdf2_hmac("sha256", key.encode(), b"medpharm-v1", 200000)
    data = plaintext.encode()
    nonce = secrets.token_bytes(16)
    stream, counter = b"", 0
    while len(stream) < len(data):
        stream += hashlib.sha256(fkey + nonce + counter.to_bytes(4, "big")).digest()
        counter += 1
    ct = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(fkey, nonce + ct, hashlib.sha256).digest()
    return "enc_v1::" + base64.urlsafe_b64encode(nonce + ct + tag).decode()


class EncryptionTests(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.pop("MEDPHARM_FIELD_KEY", None)
        import security.encryption as enc
        self.enc = importlib.reload(enc)

    def tearDown(self):
        if self._saved is not None:
            os.environ["MEDPHARM_FIELD_KEY"] = self._saved
        self.enc._SINGLETON = None

    def test_cryptography_is_a_requirement(self):
        for name in ("requirements.txt", "requirements-cloud.txt",
                     "server/requirements-server.txt"):
            self.assertIn("cryptography", (ROOT / name).read_text(), name)

    def test_public_dev_key_cannot_read_new_messages(self):
        ct = self.enc.encrypt_field("Patient reports chest pain")
        attacker = self.enc.FieldCipher(PUBLIC_DEV_FIELD_KEY)
        try:
            leaked = attacker.decrypt(ct)
        except self.enc.FieldEncryptionError:
            leaked = None
        self.assertNotEqual(leaked, "Patient reports chest pain")
        self.assertEqual(self.enc.decrypt_field(ct), "Patient reports chest pain")

    def test_messages_from_older_versions_still_read(self):
        old = _old_fallback_encrypt(PUBLIC_DEV_FIELD_KEY, "older message")
        self.assertEqual(self.enc.decrypt_field(old), "older message")
        if self.enc._HAVE_CRYPTO:
            from cryptography.fernet import Fernet
            old_fernet = "enc_v1::" + Fernet(PUBLIC_DEV_FIELD_KEY.encode()).encrypt(b"older fernet").decode()
            self.assertEqual(self.enc.decrypt_field(old_fernet), "older fernet")

    def test_tampered_ciphertext_is_rejected(self):
        ct = self.enc.encrypt_field("hello")
        bad = ct[:-6] + ("A" if ct[-6] != "A" else "B") + ct[-5:]
        with self.assertRaises(self.enc.FieldEncryptionError):
            self.enc.decrypt_field(bad)


if __name__ == "__main__":
    unittest.main()

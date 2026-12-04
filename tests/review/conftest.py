"""Shared fixtures for the MedPharm review reproductions.

Each test builds a fresh, fully seeded SQLite database in a temp folder, so
tests never touch a real install. Run from the repo root with:

    pytest -q tests/review
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from tests.review.helpers import login_api  # noqa: E402

# Portal cookies are Secure by default; the Flask test client speaks plain HTTP.
os.environ.setdefault("MEDPHARM_REQUIRE_TLS", "false")


@pytest.fixture()
def dm(tmp_path):
    from database.db_manager import DatabaseManager
    from database.seed_data import seed_database
    from database.seed_expanded import seed_expanded_data
    from database.seed_demo import seed_demo_data

    m = DatabaseManager(db_path=str(tmp_path / "review.db"))
    m.init_db()
    seed_database(m)
    seed_expanded_data(m)
    seed_demo_data(m, quiet=True)
    return m


@pytest.fixture()
def api(dm):
    from api.app import create_cloud_app
    app = create_cloud_app(dm)
    app.testing = True
    return app.test_client()


@pytest.fixture()
def portal(dm):
    from web.app import create_app
    app = create_app(dm)
    app.testing = True
    return app


@pytest.fixture()
def patient_hdr(api):
    return login_api(api, "patient", "jsmith_portal", "patient123")


@pytest.fixture()
def doctor_hdr(api):
    return login_api(api, "staff", "dr.carter", "doctor123")


@pytest.fixture()
def pharmacist_hdr(api):
    return login_api(api, "staff", "pharm.davis", "pharm123")

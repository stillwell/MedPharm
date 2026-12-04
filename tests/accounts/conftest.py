"""Fixtures for the account manager tests: a fresh seeded database per test,
and the API and portal apps on top of it (shared with tests/review)."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
os.environ.setdefault("MEDPHARM_REQUIRE_TLS", "false")

from tests.review.conftest import dm, api, portal  # noqa: E402,F401

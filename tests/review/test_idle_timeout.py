"""MEDPHARM_IDLE_TIMEOUT edge cases.

0 turns idle sign-out off (as the desktop app already treats it); before
this fix the portal expired every session at once. Negative or non-numeric
values fall back to the 15-minute default instead of being used as-is.
"""
import types

import pytest

from tests.review.helpers import portal_login


class Clock:
    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now


@pytest.fixture()
def clock(monkeypatch):
    import time as real_time
    c = Clock(real_time.time())
    monkeypatch.setattr("security.sessions.time", types.SimpleNamespace(time=c.time))
    return c


def _portal_client(monkeypatch, dm, idle):
    if idle is None:
        monkeypatch.delenv("MEDPHARM_IDLE_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("MEDPHARM_IDLE_TIMEOUT", idle)
    monkeypatch.delenv("MEDPHARM_ABSOLUTE_SESSION_LIFETIME", raising=False)
    from web.app import create_app
    app = create_app(dm)
    app.testing = True
    client = app.test_client()
    r, _ = portal_login(client, "jsmith_portal", "patient123")
    assert r.status_code == 302 and "/login" not in r.headers["Location"]
    return app, client


def _signed_in(client):
    r = client.get("/dashboard")
    return r.status_code == 200


def test_idle_timeout_zero_keeps_portal_sessions(monkeypatch, dm, clock):
    app, client = _portal_client(monkeypatch, dm, "0")
    assert app.permanent_session_lifetime.total_seconds() > 0, \
        "session cookie must not expire the moment it is set"
    assert _signed_in(client)
    clock.now += 5
    assert _signed_in(client), "idle timeout 0 signed the patient out after 5 seconds"
    clock.now += 3600
    assert _signed_in(client), "idle timeout 0 should mean no idle sign-out"


def test_idle_timeout_zero_keeps_the_absolute_cap(monkeypatch, dm, clock):
    _, client = _portal_client(monkeypatch, dm, "0")
    assert _signed_in(client)
    clock.now += 2 * 3600 + 1   # default cap: 8 x 15 min = 2 h
    r = client.get("/dashboard")
    assert r.status_code == 302 and r.headers.get("X-Session-Expired") == "absolute_lifetime_reached"


def test_default_idle_timeout_still_signs_out(monkeypatch, dm, clock):
    _, client = _portal_client(monkeypatch, dm, None)
    assert _signed_in(client)
    clock.now += 899
    assert _signed_in(client)
    clock.now += 901
    r = client.get("/dashboard")
    assert r.status_code == 302 and r.headers.get("X-Session-Expired") == "idle_timeout"


@pytest.mark.parametrize("raw, expected", [
    ("0", 0), ("300", 300), (" 600 ", 600),
    ("", 900), ("-5", 900), ("-1", 900), ("abc", 900), ("15m", 900), ("1.5", 900),
])
def test_idle_timeout_setting_is_parsed_safely(monkeypatch, raw, expected):
    from security.config import idle_timeout_from_env, load_security_config
    monkeypatch.setenv("MEDPHARM_IDLE_TIMEOUT", raw)
    assert idle_timeout_from_env() == expected
    assert load_security_config().idle_timeout_seconds == expected


def test_negative_idle_timeout_does_not_expire_sessions(monkeypatch, dm, clock):
    _, client = _portal_client(monkeypatch, dm, "-5")
    assert _signed_in(client)
    clock.now += 5
    assert _signed_in(client)

"""Helpers shared by the review regression tests."""
import base64
import hashlib
import hmac
import json
import time


def login_api(client, kind, username, password):
    r = client.post(f"/api/v1/auth/login/{kind}",
                    json={"username": username, "password": password})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    return {"Authorization": f"Bearer {body['access_token']}"}, body


def forge_token(secret, **claims):
    """Mint a token exactly the way api/auth.py does, with any secret."""
    def b64(b):
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    now = int(time.time())
    payload = {"user_type": "staff", "user_id": 999, "patient_id": None,
               "username": "attacker", "role": "admin", "name": "x",
               "iat": now, "exp": now + 3600, "typ": "access"}
    payload.update(claims)
    p = b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = b64(hmac.new(secret.encode(), p.encode(), hashlib.sha256).digest())
    return f"{p}.{sig}"


def portal_login(client, username, password):
    """Log in through the real form, carrying the CSRF token."""
    import re
    page = client.get("/login").get_data(as_text=True)
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', page)
    token = m.group(1) if m else ""
    return client.post("/login", data={"username": username, "password": password,
                                       "csrf_token": token},
                       follow_redirects=False), token

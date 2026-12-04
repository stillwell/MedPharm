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
Capture every page of the patient web portal with headless Chromium
(Playwright), signed in as the demo patients.

    python tools/screenshots/portal.py <base url> <output dir>

capture.py starts the portal (run_web.py) on the demo database first.
Nothing is submitted except the sign-in form.
"""

import os
import sys

from playwright.sync_api import sync_playwright

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from catalog import PORTAL  # noqa: E402

WIDTH, HEIGHT = 1920, 1080
PASSWORD = "patient123"  # demo accounts from database/seed_data.py


def main():
    base = sys.argv[1].rstrip("/")
    outdir = os.path.abspath(sys.argv[2])
    os.makedirs(outdir, exist_ok=True)
    expected = [name for name, _ in PORTAL]
    saved = []

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(
            viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1,
            locale="en-US", timezone_id="America/Chicago", color_scheme="light")
        page = context.new_page()

        def go(path):
            page.goto(base + path, wait_until="networkidle")
            page.wait_for_timeout(300)

        def shoot(name):
            assert name in expected, name
            page.screenshot(path=os.path.join(outdir, name), full_page=False)
            saved.append(name)
            print(f"[portal] {name}")

        def sign_in(username, password):
            go("/login")
            page.fill("input[name=username]", username)
            page.fill("input[name=password]", password)
            page.click("form button[type=submit]")
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(300)

        def follow(selector):
            href = page.locator(selector).first.get_attribute("href")
            if not href:
                raise SystemExit(f"[portal] no link matching {selector} on {page.url}")
            go(href if href.startswith("/") else "/" + href.split("/", 3)[-1])

        go("/login")
        shoot("login.png")
        sign_in("jsmith_portal", "not-the-password")
        shoot("login_failed.png")
        go("/register")
        shoot("register.png")

        sign_in("jsmith_portal", PASSWORD)
        if "/login" in page.url:
            raise SystemExit(f"[portal] demo sign-in failed: {page.title()!r} at {page.url}")
        shoot("dashboard.png")
        page.click("a.dropdown-toggle")
        page.wait_for_timeout(400)
        shoot("user_menu.png")

        go("/prescriptions")
        shoot("prescriptions.png")
        follow("a[href*='/prescriptions/']")
        shoot("prescription_detail.png")
        go("/billing/history")
        shoot("billing_history.png")
        for path, name in (("/records", "records.png"), ("/appointments", "appointments.png"),
                           ("/medications", "medications.png"), ("/profile", "profile.png"),
                           ("/messages", "messages.png"),
                           ("/account/password", "change_password.png")):
            go(path)
            shoot(name)
        go("/messages/new")
        shoot("messages_new.png")
        go("/help")
        shoot("help.png")
        go("/no-such-page")
        shoot("not_found.png")
        go("/logout")

        # A patient with an unpaid invoice, for the billing and pay pages.
        sign_in("mjohnson_portal", PASSWORD)
        go("/billing")
        shoot("billing.png")
        follow("a[href*='/pay']")
        shoot("billing_pay.png")
        go("/logout")
        browser.close()

    missing = [n for n in expected if n not in saved]
    for n in missing:
        print(f"[portal] ERROR not captured: {n}", file=sys.stderr)
    print(f"[portal] saved {len(saved)} of {len(expected)} screenshots")
    sys.exit(1 if missing else 0)


if __name__ == "__main__":
    main()

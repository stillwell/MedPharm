#!/usr/bin/env python3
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
Retake every README screenshot and rebuild the README's Screenshots section.

    tools/screenshots/run.sh                 # both parts, under Xvfb
    tools/screenshots/run.sh --only desktop  # or --only portal
    python tools/screenshots/capture.py --readme-only

Everything runs against a fresh demo database in a throwaway folder
(MEDPHARM_DB_PATH and MEDPHARM_SECRETS_DIR point there), never against a real
database. A part that fails leaves its existing screenshots untouched and
makes the script exit non-zero.
"""

import argparse
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
from catalog import GROUPS  # noqa: E402

SHOTS_DIR = os.path.join(ROOT, "docs", "screenshots")
README = os.path.join(ROOT, "README.md")
START = "<!-- SCREENSHOTS:START -->"
END = "<!-- SCREENSHOTS:END -->"
WORKDIR = os.path.join(tempfile.gettempdir(), "medpharm-screenshots")


def demo_env():
    env = dict(os.environ)
    env.pop("MEDPHARM_DATABASE_URL", None)   # never a shared/real database
    env.update({
        "PYTHONPATH": ROOT,
        "MEDPHARM_DB_PATH": os.path.join(WORKDIR, "data", "medpharm.db"),
        "MEDPHARM_SECRETS_DIR": os.path.join(WORKDIR, "secrets"),
        "PYTHONUNBUFFERED": "1",
        "MEDPHARM_REQUIRE_TLS": "false",
        "MEDPHARM_DEBUG": "false",
        "MEDPHARM_HOST": "127.0.0.1",
        "TZ": env.get("TZ", "America/Chicago"),
        "QT_QPA_PLATFORM": "xcb",
    })
    os.makedirs(os.path.dirname(env["MEDPHARM_DB_PATH"]), exist_ok=True)
    os.makedirs(env["MEDPHARM_SECRETS_DIR"], exist_ok=True)
    return env


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for_port(port, proc, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("the portal exited before it started listening")
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.5)
    raise RuntimeError("the portal did not start listening")


def capture_desktop(env, staging):
    if not env.get("DISPLAY"):
        raise RuntimeError("no X display; run tools/screenshots/run.sh (it starts Xvfb)")
    # The export dialog opens in the working folder, so give it a neutral one.
    cwd = os.path.join(WORKDIR, "Documents")
    os.makedirs(cwd, exist_ok=True)
    # No idle lock while the script drives the app. (Only here: the portal
    # reads the same variable as its session lifetime, and 0 would expire
    # every portal session at once.)
    desktop_env = dict(env, MEDPHARM_IDLE_TIMEOUT="0")
    subprocess.run([sys.executable, os.path.join(HERE, "desktop.py"), staging],
                   env=desktop_env, cwd=cwd, check=True, timeout=900)


def capture_portal(env, staging):
    port = free_port()
    log = open(os.path.join(WORKDIR, "portal.log"), "w")
    server = subprocess.Popen([sys.executable, os.path.join(ROOT, "run_web.py"), str(port)],
                              env=env, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    try:
        wait_for_port(port, server)
        subprocess.run([sys.executable, os.path.join(HERE, "portal.py"),
                        f"http://127.0.0.1:{port}", staging],
                       env=env, cwd=WORKDIR, check=True, timeout=600)
    except Exception:
        log.flush()
        with open(log.name) as f:
            sys.stderr.write(f.read()[-4000:])
        raise
    finally:
        server.terminate()
        try:
            server.wait(10)
        except subprocess.TimeoutExpired:
            server.kill()
        log.close()


CAPTURERS = {"desktop": capture_desktop, "portal": capture_portal}


def install(group, staging):
    """Swap the group's folder for the new shots; drop ones no longer listed."""
    entries = next(g[3] for g in GROUPS if g[0] == group)
    dest = os.path.join(SHOTS_DIR, group)
    os.makedirs(dest, exist_ok=True)
    wanted = {name for name, _ in entries}
    for name in os.listdir(dest):
        if name.endswith(".png") and name not in wanted:
            os.remove(os.path.join(dest, name))
    for name in wanted:
        shutil.copyfile(os.path.join(staging, name), os.path.join(dest, name))


def png_width(path):
    with open(path, "rb") as f:
        head = f.read(24)
    return struct.unpack(">I", head[16:20])[0]


def readme_block():
    lines = [START,
             "<!-- Generated by tools/screenshots/capture.py. Edit catalog.py, not this block. -->",
             "",
             "Every window of the desktop application and every page of the patient portal, "
             "retaken from the demo dataset by the [Screenshots workflow]"
             "(.github/workflows/screenshots.yml) each time the code on `master` changes. "
             "To retake them yourself, run `tools/screenshots/run.sh` "
             "(see [tools/screenshots/README.md](tools/screenshots/README.md)).",
             ""]
    for folder, heading, intro, entries in GROUPS:
        present = [(n, c) for n, c in entries
                   if os.path.exists(os.path.join(SHOTS_DIR, folder, n))]
        if not present:
            continue
        lines += [f"### {heading}", "", intro, ""]
        for name, caption in present:
            rel = f"docs/screenshots/{folder}/{name}"
            width = png_width(os.path.join(SHOTS_DIR, folder, name))
            size = 'width="100%"' if width >= 1000 else f'width="{width}"'
            lines += [f"**{caption}**", "",
                      f'<img src="{rel}" alt="{caption}" {size}>', ""]
    lines.append(END)
    return "\n".join(lines)


def update_readme():
    with open(README, encoding="utf-8") as f:
        text = f.read()
    if START not in text or END not in text:
        raise SystemExit(f"README.md has no {START} ... {END} markers")
    before, rest = text.split(START, 1)
    _, after = rest.split(END, 1)
    new = before + readme_block() + after
    if new != text:
        with open(README, "w", encoding="utf-8") as f:
            f.write(new)
        print("README.md Screenshots section updated")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", action="append", choices=sorted(CAPTURERS),
                    help="capture just this part (repeatable)")
    ap.add_argument("--readme-only", action="store_true",
                    help="only rebuild the README section from the existing PNGs")
    args = ap.parse_args()

    failed = []
    if not args.readme_only:
        shutil.rmtree(WORKDIR, ignore_errors=True)
        env = demo_env()
        for group in args.only or [g[0] for g in GROUPS]:
            staging = os.path.join(WORKDIR, "out", group)
            os.makedirs(staging, exist_ok=True)
            print(f"== {group}")
            try:
                CAPTURERS[group](env, staging)
            except Exception as e:  # keep going with the other part
                print(f"!! {group} failed: {e}", file=sys.stderr)
                failed.append(group)
                continue
            install(group, staging)
    update_readme()
    if failed:
        sys.exit(f"failed: {', '.join(failed)} (their old screenshots were kept)")


if __name__ == "__main__":
    main()

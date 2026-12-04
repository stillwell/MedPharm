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
One default SQLite location for every launcher (desktop, portal, API), so
they all share one database instead of each making its own.

Order (update.sh backs up the same file):
  1. MEDPHARM_DB_PATH, when set
  2. <project>/medpharm_erp.db, when it already exists (older versions of
     run_qt.py and run_web.py created it there; keep using it so nobody's
     data disappears)
  3. <project>/data/medpharm.db, the file install.sh creates and seeds
"""

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB_PATH = os.path.join(PROJECT_ROOT, "data", "medpharm.db")
LEGACY_DB_PATH = os.path.join(PROJECT_ROOT, "medpharm_erp.db")


def default_db_path() -> str:
    explicit = os.environ.get("MEDPHARM_DB_PATH")
    if explicit:
        return explicit
    if os.path.exists(LEGACY_DB_PATH):
        if os.path.exists(DEFAULT_DB_PATH):
            print(f"  Note: using {LEGACY_DB_PATH}. {DEFAULT_DB_PATH} also exists "
                  "and is not being used; set MEDPHARM_DB_PATH to choose.",
                  file=sys.stderr)
        return LEGACY_DB_PATH
    os.makedirs(os.path.dirname(DEFAULT_DB_PATH), exist_ok=True)
    return DEFAULT_DB_PATH

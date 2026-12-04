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
Drive the PyQt6 desktop app through every main window, tab and dialog and
save a full-screen PNG of each.

Run it under an X server of at least 1920x1080 (tools/screenshots/run.sh
starts Xvfb). It uses the demo database at MEDPHARM_DB_PATH, which
capture.py points at a throwaway file. Every dialog is closed with
Cancel/No, so nothing is saved.

    python tools/screenshots/desktop.py <output dir>
"""

import os
import sys
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("MEDPHARM_IDLE_TIMEOUT", "0")

from PyQt6.QtCore import Qt, QTimer  # noqa: E402
from PyQt6.QtGui import QFont, QGuiApplication  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication, QComboBox, QDialog, QFileDialog, QLineEdit, QMessageBox,
    QPushButton, QTableWidget,
)

from catalog import DESKTOP  # noqa: E402

WIDTH, HEIGHT = 1920, 1080
DEMO_USER, DEMO_PASSWORD = "dr.carter", "doctor123"
ADMIN_USER, ADMIN_PASSWORD = "admin", "admin123"
SETTLE_MS = 600
TIMEOUT_MS = 15000


class Failed(Exception):
    pass


class Driver:
    """Steps through a generator; each `yield n` waits n ms with the Qt
    event loop running, so modal dialogs opened by one step are visible to
    the next step (their nested event loop keeps firing our timer)."""

    def __init__(self, app, outdir):
        self.app = app
        self.outdir = outdir
        self.saved = []
        self.errors = []
        self.holder = {}
        self.expected = [name for name, _ in DESKTOP]

    # ── plumbing ─────────────────────────────────────────────────────────
    def start(self):
        self.gen = self.script()
        QTimer.singleShot(0, self._step)
        # Hard stop so a stuck dialog can never hang CI.
        QTimer.singleShot(10 * 60 * 1000, self._abort)

    def _abort(self):
        print("[desktop] ERROR timed out after 10 minutes", file=sys.stderr, flush=True)
        os._exit(2)

    def _step(self):
        try:
            delay = next(self.gen)
        except StopIteration:
            self._finish()
            return
        except Exception:  # pragma: no cover - reported below
            self.errors.append(traceback.format_exc())
            self._finish()
            return
        QTimer.singleShot(int(delay), self._step)

    def _finish(self):
        missing = [n for n in self.expected if n not in self.saved]
        for n in missing:
            self.errors.append(f"not captured: {n}")
        for e in self.errors:
            print(f"[desktop] ERROR {e}", file=sys.stderr)
        print(f"[desktop] saved {len(self.saved)} of {len(self.expected)} screenshots")
        # Close everything without running the app's own shutdown prompts.
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1 if self.errors else 0)

    @staticmethod
    def later(fn):
        QTimer.singleShot(0, fn)

    @staticmethod
    def modal():
        return QApplication.activeModalWidget()

    def wait_for(self, predicate, what):
        waited = 0
        while not predicate():
            if waited > TIMEOUT_MS:
                raise Failed(f"timed out waiting for {what}")
            yield 100
            waited += 100
        yield SETTLE_MS

    def wait_modal(self, title_part=None, cls=None):
        def ok():
            m = self.modal()
            if m is None or not m.isVisible():
                return False
            if cls is not None and not isinstance(m, cls):
                return False
            return title_part is None or title_part in m.windowTitle()
        yield from self.wait_for(ok, f"dialog {title_part or cls}")

    def close_modal(self):
        m = self.modal()
        if m is None:
            return
        if isinstance(m, QMessageBox):
            for b in (QMessageBox.StandardButton.No, QMessageBox.StandardButton.Cancel,
                      QMessageBox.StandardButton.Ok, QMessageBox.StandardButton.Close):
                btn = m.button(b)
                if btn is not None:
                    btn.click()
                    break
            else:
                m.reject()
        elif isinstance(m, QDialog):
            m.reject()
        else:
            m.close()

    def close_modal_and_wait(self):
        before = self.modal()
        self.close_modal()
        yield from self.wait_for(lambda: self.modal() is not before, "dialog to close")

    def shoot(self, name, widget=None):
        assert name in self.expected, name
        self.app.processEvents()
        if widget is not None:
            pix = widget.grab()
        else:
            pix = QGuiApplication.primaryScreen().grabWindow(0, 0, 0, WIDTH, HEIGHT)
        path = os.path.join(self.outdir, name)
        if not pix.save(path, "PNG"):
            raise Failed(f"could not write {path}")
        self.saved.append(name)
        print(f"[desktop] {name}")

    def section(self, gen):
        """Run one block of steps; on failure record it, close any dialogs
        it left open and carry on with the next block."""
        try:
            yield from gen
        except Exception:
            self.errors.append(traceback.format_exc())
            for _ in range(5):
                if self.modal() is None:
                    break
                self.close_modal()
                yield 400

    # ── helpers for the app ──────────────────────────────────────────────
    @property
    def win(self):
        return self.holder["window"]

    def page(self, index):
        self.win.navigate_to(index)
        return self.win.stack.widget(index)

    @staticmethod
    def find_edit(parent, placeholder):
        for e in parent.findChildren(QLineEdit):
            if e.placeholderText().startswith(placeholder) and e.isVisible():
                return e
        raise Failed(f"no field '{placeholder}'")

    @staticmethod
    def find_button(parent, text):
        for b in parent.findChildren(QPushButton):
            if text in b.text() and b.isVisible():
                return b
        raise Failed(f"no button '{text}'")

    @staticmethod
    def select_row(table: QTableWidget, predicate=None):
        for r in range(table.rowCount()):
            if predicate is None or predicate(r):
                table.setCurrentCell(r, 0)
                table.selectRow(r)
                return r
        raise Failed("no matching table row")

    # ── the walk-through ─────────────────────────────────────────────────
    def script(self):
        from database.db_manager import DatabaseManager
        from database.paths import default_db_path
        from database.seed_data import seed_database
        from database.seed_demo import seed_demo_data
        from qt_app.main_window import MainWindow

        db = DatabaseManager(db_path=default_db_path())
        db.init_db()
        seed_database(db)
        seed_demo_data(db)
        self.holder["db"] = db

        def open_main():
            w = MainWindow(db)        # blocks in the sign-in dialog
            w.setGeometry(0, 0, WIDTH, HEIGHT)
            w.show()
            w.raise_()
            self.holder["window"] = w
        self.later(open_main)

        # Sign-in window (captured on its own; there is nothing behind it yet).
        yield from self.wait_modal("Login")
        login = self.modal()
        self.shoot("login.png", login)
        login.username_input.setText(DEMO_USER)
        login.password_input.setText("not-the-password")
        self.find_button(login, "Sign In").click()
        yield SETTLE_MS
        self.shoot("login_bad_password.png", login)
        login.password_input.setText(DEMO_PASSWORD)
        self.later(self.find_button(login, "Sign In").click)
        yield from self.wait_for(
            lambda: "window" in self.holder and self.win.isVisible(), "main window")
        yield 1500

        yield from self.section(self.dashboard())
        yield from self.section(self.patients())
        yield from self.section(self.prescriptions())
        yield from self.section(self.medications())
        yield from self.section(self.appointments())
        yield from self.section(self.records())
        yield from self.section(self.billing())
        yield from self.section(self.messages())
        yield from self.section(self.symptoms())
        yield from self.section(self.analytics())
        yield from self.section(self.menus())
        yield from self.section(self.own_account())
        yield from self.section(self.admin_sign_in())
        if "window" in self.holder and getattr(self.win, "is_admin", False):
            yield from self.section(self.accounts())

    def dashboard(self):
        self.page(0)
        yield SETTLE_MS
        self.shoot("dashboard.png")

    def patients(self):
        w = self.page(1)
        yield SETTLE_MS
        self.select_row(w.patient_table)
        yield SETTLE_MS
        w.tabs.setCurrentIndex(0)
        yield SETTLE_MS
        self.shoot("patients.png")
        names = ["patients_insurance.png",
                 "patients_allergies.png", "patients_vitals.png",
                 "patients_diagnoses.png", "patients_prescriptions.png",
                 "patients_billing.png", "patients_notes.png"]
        labels = ["insurance", "allerg", "vital", "diagnos",
                  "prescription", "billing", "note"]
        for name, label in zip(names, labels):
            idx = next((i for i in range(w.tabs.count())
                        if label in w.tabs.tabText(i).lower()), None)
            if idx is None:
                raise Failed(f"no patient tab like '{label}'")
            w.tabs.setCurrentIndex(idx)
            yield SETTLE_MS
            self.shoot(name)
        self.later(w.new_note_dialog)
        yield from self.wait_modal("Note")
        self.shoot("patients_new_note.png")
        yield from self.close_modal_and_wait()
        w.tabs.setCurrentIndex(0)
        self.later(w.add_patient_dialog)
        yield from self.wait_modal("Add New Patient")
        self.shoot("patients_add_patient.png")
        yield from self.close_modal_and_wait()

    def prescriptions(self):
        w = self.page(2)
        yield SETTLE_MS
        self.shoot("prescriptions.png")
        row = self.select_row(w.rx_table)
        self.later(lambda: w.view_prescription_detail(w.rx_table.model().index(row, 0)))
        yield from self.wait_modal("Prescription ")
        self.shoot("prescription_detail.png")
        yield from self.close_modal_and_wait()

        self.later(w.new_prescription_dialog)
        yield from self.wait_modal("New Prescription")
        dlg = self.modal()
        self.shoot("prescription_new.png")
        self.find_edit(dlg, "Search patient").setText("Smith")
        yield SETTLE_MS
        self.shoot("prescription_new_patient.png")
        self.later(self.find_button(dlg, "New Diagnosis").click)
        yield from self.wait_modal("New Diagnosis")
        self.shoot("prescription_new_diagnosis.png")
        yield from self.close_modal_and_wait()
        yield from self.close_modal_and_wait()

    def medications(self):
        w = self.page(3)
        yield 1000
        self.shoot("medications.png")
        self.select_row(w.med_table)
        yield SETTLE_MS
        self.shoot("medications_detail.png")
        self.later(w.simulate_price_update)
        yield from self.wait_modal("Price Update")
        self.shoot("medications_price_update.png")
        yield from self.close_modal_and_wait()
        self.later(w.export_csv)
        yield from self.wait_modal("Export Medications")
        self.shoot("medications_export.png")
        yield from self.close_modal_and_wait()

    def appointments(self):
        w = self.page(4)
        yield SETTLE_MS
        self.shoot("appointments.png")
        row = self.select_row(w.appt_table)
        self.later(lambda: w.on_appt_double_click(w.appt_table.model().index(row, 0)))
        yield from self.wait_modal("Appointment")
        self.shoot("appointment_detail.png")
        yield from self.close_modal_and_wait()
        self.later(w.new_appointment_dialog)
        yield from self.wait_modal("New Appointment")
        dlg = self.modal()
        self.shoot("appointment_new.png")
        self.find_edit(dlg, "Search patient").setText("Smith")
        yield SETTLE_MS
        self.shoot("appointment_new_patient.png")
        yield from self.close_modal_and_wait()

    def records(self):
        w = self.page(5)
        yield SETTLE_MS
        self.shoot("records.png")
        self.find_edit(w, "Search patient").setText("Smith")
        yield SETTLE_MS
        # Index 0 is the "-- Select Patient --" placeholder.
        if w.pat_combo.count() < 2:
            raise Failed("patient search found nobody")
        w.pat_combo.setCurrentIndex(1)
        yield SETTLE_MS
        if w.records_table.rowCount():
            self.select_row(w.records_table)
            yield SETTLE_MS
        self.shoot("records_patient.png")
        self.later(w.new_record_dialog)
        yield from self.wait_modal("New Medical Record")
        self.shoot("records_new.png")
        yield from self.close_modal_and_wait()

    def billing(self):
        w = self.page(6)
        yield SETTLE_MS
        self.shoot("billing.png")
        inv = {i["invoice_number"]: i for i in w.all_invoices}

        def open_insured(r):
            item = w.invoice_table.item(r, 0)
            i = inv.get(item.text()) if item else None
            if not i or i["status"] in ("paid", "cancelled"):
                return False
            ins = w.db_manager.get_patient_insurance(i["patient_id"])
            return any(x.get("is_active", True) for x in ins)

        row = self.select_row(w.invoice_table, open_insured)
        yield SETTLE_MS
        self.later(lambda: w.view_invoice_detail(w.invoice_table.model().index(row, 0)))
        yield from self.wait_modal("Invoice ")
        self.shoot("billing_invoice_detail.png")
        yield from self.close_modal_and_wait()
        self.later(w.record_payment_dialog)
        yield from self.wait_modal("Record Payment")
        self.shoot("billing_record_payment.png")
        yield from self.close_modal_and_wait()
        self.later(w.submit_claim_dialog)
        yield from self.wait_modal("Insurance Claim")
        self.shoot("billing_submit_claim.png")
        yield from self.close_modal_and_wait()

        self.later(w.show_claims_dialog)
        yield from self.wait_modal("Insurance Claims Management")
        dlg = self.modal()
        self.shoot("billing_claims.png")
        table = dlg.findChildren(QTableWidget)[0]
        self.select_row(table, lambda r: (table.item(r, 0).data(Qt.ItemDataRole.UserRole) or {})
                        .get("status") in ("submitted", "in_review"))
        yield SETTLE_MS
        self.later(self.find_button(dlg, "Process Payment").click)
        yield from self.wait_modal("Process Claim")
        self.shoot("billing_process_claim.png")
        yield from self.close_modal_and_wait()
        yield from self.close_modal_and_wait()

    def messages(self):
        w = self.page(7)
        yield SETTLE_MS
        if w.threads_table.rowCount():
            self.select_row(w.threads_table)
            yield SETTLE_MS
        self.shoot("messages.png")

    def symptoms(self):
        w = self.page(8)
        w.tabs.setCurrentIndex(0)
        yield SETTLE_MS
        self.shoot("symptoms.png")
        self.select_row(w.symptoms_table)
        yield SETTLE_MS
        self.shoot("symptoms_detail.png")
        w.tabs.setCurrentIndex(1)
        yield SETTLE_MS
        if w.conditions_table.rowCount():
            self.select_row(w.conditions_table)
            yield SETTLE_MS
        self.shoot("conditions.png")

    def analytics(self):
        self.page(9)
        yield 1500
        self.shoot("analytics.png")

    def menus(self):
        self.page(0)
        yield SETTLE_MS
        bar = self.win.menuBar()
        for title, name in (("File", "menu_file.png"), ("Tools", "menu_tools.png"),
                            ("Help", "menu_help.png")):
            action = next(a for a in bar.actions() if a.text() == title)
            bar.setActiveAction(action)
            yield SETTLE_MS
            self.shoot(name)
            action.menu().hide()
            yield 300
        self.later(self.win.show_about)
        yield from self.wait_modal("About")
        self.shoot("about.png")
        yield from self.close_modal_and_wait()
        self.later(self.win.logout)
        yield from self.wait_modal("Logout")
        self.shoot("logout.png")
        yield from self.close_modal_and_wait()


    # ── own account (File menu) ──────────────────────────────────────────
    def own_account(self):
        self.later(self.win.change_password)
        yield from self.wait_modal("Change Password")
        self.shoot("change_password.png")
        yield from self.close_modal_and_wait()
        self.later(self.win.two_step_settings)
        yield from self.wait_modal("Two-Step Verification")
        self.shoot("two_step.png")
        yield from self.close_modal_and_wait()

    # ── administrator: two-step sign-in and the Accounts page ────────────
    def admin_sign_in(self):
        from security.accounts import AccountManager, STAFF
        from security.totp import current_totp

        # Turn on two-step verification for the demo administrator in the
        # throwaway database, using a code from a minute ago so the code typed
        # at sign-in below isn't refused as a replay.
        accounts = AccountManager(self.holder["db"])
        admin = next(u for u in accounts.list_staff() if u["username"] == ADMIN_USER)
        setup = accounts.begin_mfa_setup(STAFF, admin["id"], ADMIN_USER)
        earlier = time.time() - 60
        accounts.confirm_mfa_setup(STAFF, admin["id"], current_totp(setup.secret, now=earlier),
                                   now=earlier)

        self.win.hide()
        del self.holder["window"]

        def open_admin():
            from qt_app.main_window import MainWindow
            w = MainWindow(self.holder["db"])   # blocks in the sign-in dialog
            w.setGeometry(0, 0, WIDTH, HEIGHT)
            w.show()
            w.raise_()
            self.holder["window"] = w
        self.later(open_admin)

        yield from self.wait_modal("Login")
        login = self.modal()
        login.username_input.setText(ADMIN_USER)
        login.password_input.setText(ADMIN_PASSWORD)
        self.find_button(login, "Sign In").click()
        yield from self.wait_for(lambda: login.pages.currentIndex() == 1, "code step")
        self.shoot("login_code.png", login)
        login.code_input.setText(current_totp(setup.secret))
        self.later(self.find_button(login, "Verify").click)
        yield from self.wait_for(
            lambda: "window" in self.holder and self.win.isVisible(), "admin main window")
        yield 1500

    @staticmethod
    def username_row(table, username):
        return lambda r: table.item(r, 0) is not None and table.item(r, 0).text() == username

    def accounts(self):
        from security.totp import current_totp

        w = self.win.accounts_widget
        self.win.navigate_to(self.win.stack.indexOf(w))
        w.tabs.setCurrentIndex(0)
        yield SETTLE_MS
        self.select_row(w.staff_table, self.username_row(w.staff_table, DEMO_USER))
        yield SETTLE_MS
        self.shoot("accounts.png")

        self.later(w.add_staff)
        yield from self.wait_modal("Add Staff Account")
        self.shoot("accounts_add.png")
        yield from self.close_modal_and_wait()

        self.later(w.edit_staff)
        yield from self.wait_modal("Edit Staff Account")
        self.shoot("accounts_edit.png")
        yield from self.close_modal_and_wait()

        self.later(w.reset_staff_password)
        yield from self.wait_modal("Reset Password")
        self.shoot("accounts_reset_password.png")
        yield from self.close_modal_and_wait()

        # Deleting an account that has history is refused; it offers Deactivate.
        self.later(w.delete_staff)
        yield from self.wait_modal("Delete Account", QMessageBox)
        self.later(self.modal().button(QMessageBox.StandardButton.Yes).click)
        yield from self.wait_modal("Can't Delete", QMessageBox)
        self.shoot("accounts_delete_refused.png")
        yield from self.close_modal_and_wait()

        # Set up two-step verification for another demo doctor, with a real code.
        self.select_row(w.staff_table, self.username_row(w.staff_table, "dr.chen"))
        yield SETTLE_MS
        self.later(w.staff_mfa)
        yield from self.wait_modal("Set Up Two-Step", QMessageBox)
        self.later(self.modal().button(QMessageBox.StandardButton.Yes).click)
        yield from self.wait_modal("Set Up Two-Step", QDialog)
        yield from self.wait_for(lambda: not isinstance(self.modal(), QMessageBox), "set-up")
        dlg = self.modal()
        self.shoot("accounts_mfa_setup.png")
        dlg.code.setText(current_totp(dlg.setup.secret))
        self.later(dlg.confirm)
        yield from self.wait_modal("Recovery Codes")
        self.shoot("accounts_recovery_codes.png")
        self.later(self.find_button(self.modal(), "Saved Them").click)
        yield from self.wait_for(lambda: self.modal() is None, "set-up to close")

        w.tabs.setCurrentIndex(1)
        yield SETTLE_MS
        self.select_row(w.portal_table)
        yield SETTLE_MS
        self.shoot("accounts_portal.png")


def main():
    outdir = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "docs/screenshots/desktop")
    os.makedirs(outdir, exist_ok=True)
    # Qt's own (non-native) file dialog, so it can be captured and closed.
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs, True)
    app = QApplication(sys.argv)
    app.setApplicationName("MedPharm ERP")
    app.setOrganizationName("MedPharm")
    font = QFont("Segoe UI", 10)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    app.setFont(font)
    screen = app.primaryScreen().geometry()
    if screen.width() < WIDTH or screen.height() < HEIGHT:
        sys.exit(f"Screen is {screen.width()}x{screen.height()}; need {WIDTH}x{HEIGHT} or larger.")
    driver = Driver(app, outdir)
    driver.start()
    app.exec()


if __name__ == "__main__":
    main()

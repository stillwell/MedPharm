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
MedPharm ERP - Accounts page (administrators only).

Staff accounts: add, edit, reset password, set up or remove two-step
verification, deactivate/reactivate, delete. Patient portal accounts:
reset password, deactivate/reactivate, delete. Rules are enforced by security/accounts.py.
"""

from datetime import datetime, timezone

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTableWidget,
    QTableWidgetItem, QTabWidget, QLineEdit, QCheckBox, QMessageBox, QFrame,
    QComboBox, QHeaderView,
)
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor

from security.accounts import (
    AccountManager, AccountError, AccountHasHistoryError, STAFF, PATIENT, ROLE_LABELS,
)
from qt_app.dialogs.account_dialogs import (
    StaffAccountDialog, ResetPasswordDialog, MfaSetupDialog,
)

GREEN, RED, AMBER, GREY = "#43A047", "#E53935", "#FFB74D", "#808080"


def _when(iso, empty="Never"):
    """Show a stored (naive UTC) time in this computer's time zone."""
    if not iso:
        return empty
    try:
        when = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone().strftime("%b %d, %Y %H:%M")


def _item(text, color=None, data=None):
    it = QTableWidgetItem(text)
    if color:
        it.setForeground(QColor(color))
    if data is not None:
        it.setData(Qt.ItemDataRole.UserRole, data)
    return it


def _table(headers):
    t = QTableWidget()
    t.setColumnCount(len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.setAlternatingRowColors(True)
    t.verticalHeader().setVisible(False)
    t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    t.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    t.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    t.horizontalHeader().setStretchLastSection(True)
    return t


class AccountsWidget(QWidget):
    def __init__(self, db_manager, current_user, parent=None):
        super().__init__(parent)
        self.db_manager = db_manager
        self.current_user = current_user
        self.accounts = AccountManager(db_manager)
        self.staff = []
        self.portal = []
        self.setup_ui()

    @property
    def actor_id(self):
        return self.current_user.get("id")

    # ── layout ───────────────────────────────────────────────────────────
    def setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        header = QHBoxLayout()
        title = QLabel("Accounts")
        title.setObjectName("heading")
        header.addWidget(title)
        header.addStretch()
        refresh = QPushButton("Refresh")
        refresh.setMinimumHeight(38)
        refresh.clicked.connect(self.refresh_data)
        header.addWidget(refresh)
        layout.addLayout(header)

        self.summary = QLabel("")
        self.summary.setStyleSheet("color: #a0a0a0; font-size: 13px;")
        layout.addWidget(self.summary)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._staff_tab(), "Staff Accounts")
        self.tabs.addTab(self._portal_tab(), "Patient Portal Accounts")
        layout.addWidget(self.tabs, 1)

        rules = QLabel(
            "Passwords: " + self.accounts.password_rules() + "  Accounts with clinical or "
            "audit history can't be deleted, only deactivated, so their records stay "
            "attributable.")
        rules.setWordWrap(True)
        rules.setStyleSheet("color: #707070; font-size: 11px;")
        layout.addWidget(rules)

    def _filters(self, placeholder, on_change, with_role=False):
        row = QHBoxLayout()
        search = QLineEdit()
        search.setPlaceholderText(placeholder)
        search.setMinimumHeight(36)
        search.textChanged.connect(on_change)
        row.addWidget(search, 1)
        role = None
        if with_role:
            role = QComboBox()
            role.setMinimumHeight(36)
            role.addItem("All roles", "")
            for value, label in ROLE_LABELS.items():
                role.addItem(label, value)
            role.currentIndexChanged.connect(on_change)
            row.addWidget(role)
        inactive = QCheckBox("Show deactivated")
        inactive.setChecked(True)
        inactive.toggled.connect(on_change)
        row.addWidget(inactive)
        return row, search, role, inactive

    def _staff_tab(self):
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(12, 12, 12, 12)
        row, self.staff_search, self.staff_role, self.staff_inactive = self._filters(
            "Search by name, username or email...", self.populate_staff, with_role=True)
        col.addLayout(row)

        self.staff_table = _table(["Username", "Name", "Role", "Email", "Status",
                                   "Two-Step", "Last Sign-In", "Password Set"])
        widths = (150, 190, 120, 230, 150, 150, 150)
        for i, w in enumerate(widths):
            self.staff_table.setColumnWidth(i, w)
        self.staff_table.itemSelectionChanged.connect(self.update_staff_buttons)
        self.staff_table.doubleClicked.connect(lambda _i: self.edit_staff())
        col.addWidget(self.staff_table, 1)

        self.staff_detail = QLabel("Select an account.")
        self.staff_detail.setStyleSheet("color: #a0a0a0; font-size: 12px;")
        self.staff_detail.setWordWrap(True)
        col.addWidget(self.staff_detail)

        buttons = QHBoxLayout()
        self.add_btn = QPushButton("Add Account")
        self.add_btn.setObjectName("primary_button")
        self.add_btn.clicked.connect(self.add_staff)
        self.edit_btn = QPushButton("Edit")
        self.edit_btn.clicked.connect(self.edit_staff)
        self.reset_btn = QPushButton("Reset Password")
        self.reset_btn.clicked.connect(self.reset_staff_password)
        self.mfa_btn = QPushButton("Set Up Two-Step")
        self.mfa_btn.clicked.connect(self.staff_mfa)
        self.active_btn = QPushButton("Deactivate")
        self.active_btn.setObjectName("warning_button")
        self.active_btn.clicked.connect(self.toggle_staff_active)
        self.delete_btn = QPushButton("Delete")
        self.delete_btn.setObjectName("danger_button")
        self.delete_btn.clicked.connect(self.delete_staff)
        for b in (self.add_btn, self.edit_btn, self.reset_btn, self.mfa_btn,
                  self.active_btn, self.delete_btn):
            b.setMinimumHeight(38)
            buttons.addWidget(b)
        buttons.addStretch()
        col.addLayout(buttons)
        return page

    def _portal_tab(self):
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(12, 12, 12, 12)
        row, self.portal_search, _, self.portal_inactive = self._filters(
            "Search by patient, username or email...", self.populate_portal)
        col.addLayout(row)
        self.portal_table = _table(["Username", "Patient", "Email", "Status",
                                    "Last Sign-In", "Password Set"])
        for i, w in enumerate((170, 220, 260, 190, 170)):
            self.portal_table.setColumnWidth(i, w)
        self.portal_table.itemSelectionChanged.connect(self.update_portal_buttons)
        col.addWidget(self.portal_table, 1)
        col.addWidget(QLabel(
            "Portal accounts are created by patients from the portal's Register page. "
            "Deleting one removes only the sign-in; the patient's chart is kept."))

        buttons = QHBoxLayout()
        self.portal_reset_btn = QPushButton("Reset Password")
        self.portal_reset_btn.clicked.connect(self.reset_portal_password)
        self.portal_active_btn = QPushButton("Deactivate")
        self.portal_active_btn.setObjectName("warning_button")
        self.portal_active_btn.clicked.connect(self.toggle_portal_active)
        self.portal_delete_btn = QPushButton("Delete")
        self.portal_delete_btn.setObjectName("danger_button")
        self.portal_delete_btn.clicked.connect(self.delete_portal)
        for b in (self.portal_reset_btn, self.portal_active_btn, self.portal_delete_btn):
            b.setMinimumHeight(38)
            buttons.addWidget(b)
        buttons.addStretch()
        col.addLayout(buttons)
        return page

    # ── data ─────────────────────────────────────────────────────────────
    def refresh_data(self):
        try:
            self.staff = self.accounts.list_staff()
            self.portal = self.accounts.list_portal_accounts()
        except Exception as e:  # keep the page usable if the DB hiccups
            print(f"Accounts load error: {e}")
            return
        active = sum(1 for a in self.staff if a["is_active"])
        admins = sum(1 for a in self.staff if a["is_active"] and a["role"] == "admin")
        mfa = sum(1 for a in self.staff if a["is_active"] and a["mfa_enabled"])
        self.summary.setText(
            f"{active} active staff accounts ({admins} administrators), {mfa} with two-step "
            f"verification.  {sum(1 for p in self.portal if p['is_active'])} active patient "
            "portal accounts.")
        self.populate_staff()
        self.populate_portal()

    @staticmethod
    def _status(a):
        if not a["is_active"]:
            return "Deactivated", RED
        if a.get("must_change_password"):
            return "Must change password", AMBER
        return "Active", GREEN

    @staticmethod
    def _mfa(a):
        if a["mfa_enabled"]:
            return "On", GREEN
        if a.get("mfa_required"):
            return "Required, not set up", AMBER
        return "Off", GREY

    def _selected(self, table, rows):
        r = table.currentRow()
        if r < 0 or not table.selectedItems():
            return None
        account_id = table.item(r, 0).data(Qt.ItemDataRole.UserRole)
        return next((a for a in rows if a["id"] == account_id), None)

    def populate_staff(self, *_):
        text = self.staff_search.text().strip().lower()
        role = self.staff_role.currentData() if self.staff_role else ""
        show_inactive = self.staff_inactive.isChecked()
        selected = self._selected(self.staff_table, self.staff)
        rows = [a for a in self.staff
                if (show_inactive or a["is_active"])
                and (not role or a["role"] == role)
                and (not text or text in a["username"].lower()
                     or text in a["full_name"].lower() or text in a["email"].lower())]
        self.staff_table.setRowCount(len(rows))
        for r, a in enumerate(rows):
            status, scolor = self._status(a)
            mfa, mcolor = self._mfa(a)
            you = "  (you)" if a["id"] == self.actor_id else ""
            self.staff_table.setItem(r, 0, _item(a["username"] + you, data=a["id"]))
            self.staff_table.setItem(r, 1, _item(a["full_name"]))
            self.staff_table.setItem(r, 2, _item(a["role_label"]))
            self.staff_table.setItem(r, 3, _item(a["email"]))
            self.staff_table.setItem(r, 4, _item(status, scolor))
            self.staff_table.setItem(r, 5, _item(mfa, mcolor))
            self.staff_table.setItem(r, 6, _item(_when(a["last_login_at"])))
            self.staff_table.setItem(r, 7, _item(_when(a["password_changed_at"], "Not recorded")))
            if selected and a["id"] == selected["id"]:
                self.staff_table.selectRow(r)
        self.update_staff_buttons()

    def populate_portal(self, *_):
        text = self.portal_search.text().strip().lower()
        show_inactive = self.portal_inactive.isChecked()
        rows = [a for a in self.portal
                if (show_inactive or a["is_active"])
                and (not text or text in a["username"].lower()
                     or text in a["patient_name"].lower() or text in a["email"].lower())]
        self.portal_table.setRowCount(len(rows))
        for r, a in enumerate(rows):
            status, scolor = self._status(a)
            self.portal_table.setItem(r, 0, _item(a["username"], data=a["id"]))
            self.portal_table.setItem(r, 1, _item(a["patient_name"]))
            self.portal_table.setItem(r, 2, _item(a["email"]))
            self.portal_table.setItem(r, 3, _item(status, scolor))
            self.portal_table.setItem(r, 4, _item(_when(a["last_login_at"])))
            self.portal_table.setItem(r, 5, _item(_when(a["password_changed_at"], "Not recorded")))
        self.update_portal_buttons()

    def selected_staff(self):
        return self._selected(self.staff_table, self.staff)

    def selected_portal(self):
        return self._selected(self.portal_table, self.portal)

    def update_staff_buttons(self):
        a = self.selected_staff()
        for b in (self.edit_btn, self.reset_btn, self.mfa_btn, self.active_btn,
                  self.delete_btn):
            b.setEnabled(a is not None)
        if not a:
            self.staff_detail.setText("Select an account.")
            return
        mine = a["id"] == self.actor_id
        self.mfa_btn.setText("Remove Two-Step" if a["mfa_enabled"] else "Set Up Two-Step")
        self.active_btn.setText("Deactivate" if a["is_active"] else "Reactivate")
        self.active_btn.setEnabled(not mine)
        self.delete_btn.setEnabled(not mine)
        self.reset_btn.setEnabled(not mine)   # your own: File > Change Password
        bits = [f"{a['full_name']} ({a['role_label']})", f"created {_when(a['created_at'])}"]
        if a["npi"]:
            bits.append(f"NPI {a['npi']}")
        if a["mfa_enabled"]:
            bits.append(f"two-step on since {_when(a['mfa_enrolled_at'])}, "
                        f"{a['recovery_codes_left']} recovery codes left")
        if mine:
            bits.append("your own account: change your password and two-step settings "
                        "from the File menu")
        self.staff_detail.setText(";  ".join(bits))

    def update_portal_buttons(self):
        a = self.selected_portal()
        for b in (self.portal_reset_btn, self.portal_active_btn, self.portal_delete_btn):
            b.setEnabled(a is not None)
        if a:
            self.portal_active_btn.setText("Deactivate" if a["is_active"] else "Reactivate")

    # ── actions: staff ───────────────────────────────────────────────────
    def _fail(self, exc):
        QMessageBox.warning(self, "Not Changed", str(exc))

    def add_staff(self):
        dlg = StaffAccountDialog(self.accounts, self.actor_id, parent=self)
        if dlg.exec():
            self.refresh_data()

    def edit_staff(self):
        a = self.selected_staff()
        if not a:
            return
        dlg = StaffAccountDialog(self.accounts, self.actor_id, a, parent=self)
        if dlg.exec():
            self.refresh_data()

    def reset_staff_password(self):
        a = self.selected_staff()
        if a and ResetPasswordDialog(self.accounts, self.actor_id, STAFF, a, self).exec():
            self.refresh_data()

    def staff_mfa(self):
        a = self.selected_staff()
        if not a:
            return
        if a["mfa_enabled"]:
            self._remove_mfa(STAFF, a)
            return
        if a["id"] != self.actor_id:
            ok = QMessageBox.question(
                self, "Set Up Two-Step Verification",
                f"Set up two-step verification for {a['username']}?\n\nDo this with "
                "them here, with their phone: they scan the key into their own "
                "authenticator app and keep the recovery codes. To have them set it "
                "up themselves at their next sign-in instead, tick 'Require two-step "
                "verification' under Edit.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if ok != QMessageBox.StandardButton.Yes:
                return
        MfaSetupDialog(self.accounts, STAFF, a["id"], a["username"],
                       actor_id=self.actor_id, parent=self).exec()
        self.refresh_data()

    def _remove_mfa(self, account_type, a):
        warn = ""
        if account_type == STAFF and self.accounts.mfa_required_for(a):
            warn = "\n\nIt's required for this account, so they'll set it up again at " \
                   "their next sign-in."
        ok = QMessageBox.question(
            self, "Remove Two-Step Verification",
            f"Remove two-step verification from {a['username']}? Use this when they've "
            f"lost their phone and their recovery codes. Their other sign-ins stop "
            f"working.{warn}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if ok == QMessageBox.StandardButton.Yes:
            self.accounts.disable_mfa(self.actor_id, account_type, a["id"])
            self.refresh_data()

    def toggle_staff_active(self):
        a = self.selected_staff()
        if not a:
            return
        if a["is_active"]:
            ok = QMessageBox.question(
                self, "Deactivate Account",
                f"Deactivate {a['username']}? They can't sign in anywhere until "
                "reactivated. Their records are kept.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if ok != QMessageBox.StandardButton.Yes:
                return
        try:
            self.accounts.set_staff_active(self.actor_id, a["id"], not a["is_active"])
        except AccountError as exc:
            self._fail(exc)
        self.refresh_data()

    def delete_staff(self):
        a = self.selected_staff()
        if not a:
            return
        ok = QMessageBox.question(
            self, "Delete Account",
            f"Delete {a['username']} ({a['full_name']}) permanently? This can't be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ok != QMessageBox.StandardButton.Yes:
            return
        try:
            self.accounts.delete_staff(self.actor_id, a["id"])
        except AccountHasHistoryError as exc:
            self._offer_deactivate(exc, a, STAFF)
        except AccountError as exc:
            self._fail(exc)
        self.refresh_data()

    def _offer_deactivate(self, exc, a, account_type):
        if not a["is_active"]:
            self._fail(exc)
            return
        ok = QMessageBox.question(
            self, "Can't Delete", f"{exc}\n\nDeactivate it now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if ok == QMessageBox.StandardButton.Yes:
            try:
                if account_type == STAFF:
                    self.accounts.set_staff_active(self.actor_id, a["id"], False)
                else:
                    self.accounts.set_portal_active(self.actor_id, a["id"], False)
            except AccountError as e:
                self._fail(e)

    # ── actions: portal ──────────────────────────────────────────────────
    def reset_portal_password(self):
        a = self.selected_portal()
        if a and ResetPasswordDialog(self.accounts, self.actor_id, PATIENT, a, self).exec():
            self.refresh_data()

    def toggle_portal_active(self):
        a = self.selected_portal()
        if not a:
            return
        if a["is_active"]:
            ok = QMessageBox.question(
                self, "Deactivate Portal Account",
                f"Deactivate {a['username']} ({a['patient_name']})? They can't sign in "
                "to the portal or the mobile app until reactivated.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if ok != QMessageBox.StandardButton.Yes:
                return
        self.accounts.set_portal_active(self.actor_id, a["id"], not a["is_active"])
        self.refresh_data()

    def delete_portal(self):
        a = self.selected_portal()
        if not a:
            return
        ok = QMessageBox.question(
            self, "Delete Portal Account",
            f"Delete the portal sign-in {a['username']} for {a['patient_name']}? The "
            "patient's chart is kept; they can register again.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ok != QMessageBox.StandardButton.Yes:
            return
        try:
            self.accounts.delete_portal_account(self.actor_id, a["id"])
        except AccountHasHistoryError as exc:
            self._offer_deactivate(exc, a, PATIENT)
        except AccountError as exc:
            self._fail(exc)
        self.refresh_data()

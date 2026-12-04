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
MedPharm ERP - account dialogs: add/edit a staff account, set or change a
password, set up two-step verification and show recovery codes.

All rules live in security/accounts.py; these dialogs only collect input
and show what the AccountManager says.
"""

from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel, QLineEdit,
    QComboBox, QPushButton, QCheckBox, QMessageBox, QPlainTextEdit,
    QApplication, QFileDialog, QFrame, QGridLayout, QGroupBox, QInputDialog,
)
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont

from security.accounts import (
    AccountError, ROLE_LABELS, STAFF, generate_password,
)

_MONO = QFont("Consolas", 12)
_MONO.setStyleHint(QFont.StyleHint.Monospace)


def _note(text, color="#a0a0a0"):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet(f"color: {color}; font-size: 12px;")
    return label


def _error_label():
    label = QLabel("")
    label.setWordWrap(True)
    label.setStyleSheet("color: #E53935; font-size: 12px;")
    label.hide()
    return label


class PasswordFields:
    """New password + confirmation, with Show and Generate."""

    def __init__(self, rules: str, allow_generate: bool = True):
        self.new = QLineEdit()
        self.new.setEchoMode(QLineEdit.EchoMode.Password)
        self.new.setPlaceholderText("New password")
        self.new.setMinimumHeight(36)
        self.confirm = QLineEdit()
        self.confirm.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm.setPlaceholderText("Type it again")
        self.confirm.setMinimumHeight(36)
        self.show = QCheckBox("Show")
        self.show.toggled.connect(self._toggle)
        self.generate = QPushButton("Generate")
        self.generate.setVisible(allow_generate)
        self.generate.clicked.connect(self._generate)
        self.rules = _note(rules, "#808080")

    def add_to(self, form: QFormLayout, label="Password"):
        row = QHBoxLayout()
        row.addWidget(self.new, 1)
        row.addWidget(self.generate)
        row.addWidget(self.show)
        form.addRow(label, row)
        form.addRow("Confirm", self.confirm)
        form.addRow("", self.rules)

    def _toggle(self, on):
        mode = QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password
        self.new.setEchoMode(mode)
        self.confirm.setEchoMode(mode)

    def _generate(self):
        pw = generate_password()
        self.new.setText(pw)
        self.confirm.setText(pw)
        self.show.setChecked(True)

    def value(self) -> str:
        if self.new.text() != self.confirm.text():
            raise AccountError("The two passwords don't match.")
        if not self.new.text():
            raise AccountError("Enter a password.")
        return self.new.text()


class StaffAccountDialog(QDialog):
    """Add a staff account (account=None) or edit one."""

    def __init__(self, accounts, actor_id, account: dict | None = None, parent=None):
        super().__init__(parent)
        self.accounts = accounts
        self.actor_id = actor_id
        self.account = account
        self.saved_id = None
        self.setWindowTitle("Edit Staff Account" if account else "Add Staff Account")
        self.setMinimumWidth(560)
        self._build()

    def _build(self):
        a = self.account or {}
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel(f"Edit {a['username']}" if a else "New staff account")
        title.setObjectName("section_title")
        layout.addWidget(title)

        form = QFormLayout()
        form.setSpacing(10)
        self.username = QLineEdit(a.get("username", ""))
        self.username.setPlaceholderText("e.g. dr.lopez")
        self.first_name = QLineEdit(a.get("first_name", ""))
        self.last_name = QLineEdit(a.get("last_name", ""))
        self.email = QLineEdit(a.get("email", ""))
        self.phone = QLineEdit(a.get("phone") or "")
        self.role = QComboBox()
        for value, label in ROLE_LABELS.items():
            self.role.addItem(label, value)
        if a:
            self.role.setCurrentIndex(max(0, self.role.findData(a["role"])))
            if a["id"] == self.actor_id:
                self.role.setEnabled(False)
                self.role.setToolTip("You can't change your own role.")
        else:
            self.role.setCurrentIndex(self.role.findData("doctor"))
        self.license = QLineEdit(a.get("license_number") or "")
        self.npi = QLineEdit(a.get("npi") or "")
        self.npi.setPlaceholderText("10 digits; prescribers only")
        self.npi.setMaxLength(10)
        self.specialization = QLineEdit(a.get("specialization") or "")
        for w in (self.username, self.first_name, self.last_name, self.email, self.phone,
                  self.license, self.npi, self.specialization):
            w.setMinimumHeight(34)
        self.role.setMinimumHeight(34)

        form.addRow("Username", self.username)
        form.addRow("First name", self.first_name)
        form.addRow("Last name", self.last_name)
        form.addRow("Email", self.email)
        form.addRow("Phone", self.phone)
        form.addRow("Role", self.role)
        form.addRow("License no.", self.license)
        form.addRow("NPI", self.npi)
        form.addRow("Specialization", self.specialization)
        layout.addLayout(form)

        box = QGroupBox("Sign-in")
        box_form = QFormLayout(box)
        self.password = None
        if not a:
            self.password = PasswordFields(self.accounts.password_rules())
            self.password.add_to(box_form)
            self.must_change = QCheckBox("Ask for a new password at first sign-in")
            self.must_change.setChecked(True)
            box_form.addRow("", self.must_change)
        self.mfa_required = QCheckBox("Require two-step verification (set up at next sign-in)")
        self.mfa_required.setChecked(bool(a.get("mfa_required")))
        if self.accounts.cfg.require_mfa_for_staff:
            self.mfa_required.setChecked(True)
            self.mfa_required.setEnabled(False)
            self.mfa_required.setToolTip("MEDPHARM_REQUIRE_MFA is on for every staff account.")
        box_form.addRow("", self.mfa_required)
        if a:
            box_form.addRow("", _note("Use Reset Password on the Accounts page to set a "
                                      "new password."))
        layout.addWidget(box)

        self.error = _error_label()
        layout.addWidget(self.error)

        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        save = QPushButton("Save Changes" if a else "Create Account")
        save.setObjectName("primary_button")
        save.setMinimumHeight(38)
        save.clicked.connect(self.save)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        layout.addLayout(buttons)

    def fields(self) -> dict:
        return {
            "username": self.username.text().strip(),
            "first_name": self.first_name.text(),
            "last_name": self.last_name.text(),
            "email": self.email.text(),
            "phone": self.phone.text(),
            "role": self.role.currentData(),
            "license_number": self.license.text(),
            "npi": self.npi.text().strip(),
            "specialization": self.specialization.text(),
            "mfa_required": self.mfa_required.isChecked(),
        }

    def save(self):
        try:
            f = self.fields()
            if self.account:
                if self.account["id"] == self.actor_id:
                    f.pop("role")
                self.accounts.update_staff(self.actor_id, self.account["id"], **f)
                self.saved_id = self.account["id"]
            else:
                self.saved_id = self.accounts.create_staff(
                    self.actor_id, password=self.password.value(),
                    must_change_password=self.must_change.isChecked(), **f)
        except (AccountError, ValueError) as exc:
            self.error.setText(str(exc))
            self.error.show()
            return
        self.accept()


class ResetPasswordDialog(QDialog):
    """An administrator sets a new password for someone else's account."""

    def __init__(self, accounts, actor_id, account_type, account: dict, parent=None):
        super().__init__(parent)
        self.accounts = accounts
        self.actor_id = actor_id
        self.account_type = account_type
        self.account = account
        self.setWindowTitle("Reset Password")
        self.setMinimumWidth(520)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        who = account.get("full_name") or account.get("patient_name") or ""
        title = QLabel(f"New password for {account['username']}")
        title.setObjectName("section_title")
        layout.addWidget(title)
        if who:
            layout.addWidget(_note(who))
        form = QFormLayout()
        self.password = PasswordFields(accounts.password_rules())
        self.password.add_to(form, "New password")
        self.must_change = QCheckBox("Ask for a new password at next sign-in")
        self.must_change.setChecked(True)
        form.addRow("", self.must_change)
        layout.addLayout(form)
        layout.addWidget(_note("Their other sign-ins to the mobile apps and API stop working "
                               "straight away. Give them the new password in person or "
                               "over the phone, not by email."))
        self.error = _error_label()
        layout.addWidget(self.error)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Set Password")
        ok.setObjectName("primary_button")
        ok.setMinimumHeight(38)
        ok.clicked.connect(self.save)
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        layout.addLayout(buttons)

    def save(self):
        try:
            pw = self.password.value()
            if self.account_type == STAFF:
                self.accounts.reset_staff_password(self.actor_id, self.account["id"], pw,
                                                   must_change=self.must_change.isChecked())
            else:
                self.accounts.reset_portal_password(self.actor_id, self.account["id"], pw,
                                                    must_change=self.must_change.isChecked())
        except AccountError as exc:
            self.error.setText(str(exc))
            self.error.show()
            return
        self.accept()


class ChangePasswordDialog(QDialog):
    """A signed-in user changes their own password (or must, at sign-in)."""

    def __init__(self, accounts, user, forced: bool = False, parent=None):
        super().__init__(parent)
        self.accounts = accounts
        self.user_id = user.id if hasattr(user, "id") else user["id"]
        self.setWindowTitle("Change Password")
        self.setMinimumWidth(500)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel("Choose a new password")
        title.setObjectName("section_title")
        layout.addWidget(title)
        if forced:
            layout.addWidget(_note("An administrator set a temporary password for this "
                                   "account. Choose your own before you continue.",
                                   "#FFB74D"))
        form = QFormLayout()
        self.current = QLineEdit()
        self.current.setEchoMode(QLineEdit.EchoMode.Password)
        self.current.setMinimumHeight(36)
        form.addRow("Current password", self.current)
        self.password = PasswordFields(accounts.password_rules(), allow_generate=False)
        self.password.add_to(form, "New password")
        layout.addLayout(form)
        self.error = _error_label()
        layout.addWidget(self.error)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Change Password")
        ok.setObjectName("primary_button")
        ok.setMinimumHeight(38)
        ok.clicked.connect(self.save)
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        layout.addLayout(buttons)

    def save(self):
        try:
            self.accounts.change_own_password(self.user_id, self.current.text(),
                                              self.password.value())
        except AccountError as exc:
            self.error.setText(str(exc))
            self.error.show()
            return
        QMessageBox.information(self, "Password changed", "Your password has been changed.")
        self.accept()


class RecoveryCodesDialog(QDialog):
    """Shows recovery codes once, with Copy and Save."""

    def __init__(self, codes: list[str], username: str, parent=None):
        super().__init__(parent)
        self.codes = codes
        self.username = username
        self.setWindowTitle("Recovery Codes")
        self.setMinimumWidth(460)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel(f"Recovery codes for {username}")
        title.setObjectName("section_title")
        layout.addWidget(title)
        layout.addWidget(_note(
            "Each code signs in once in place of the authenticator app. Keep them "
            "somewhere safe and offline. They won't be shown again.", "#FFB74D"))
        frame = QFrame()
        frame.setObjectName("card")
        grid = QGridLayout(frame)
        grid.setContentsMargins(20, 16, 20, 16)
        for i, code in enumerate(codes):
            label = QLabel(code)
            label.setFont(_MONO)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(label, i // 2, i % 2)
        layout.addWidget(frame)
        buttons = QHBoxLayout()
        copy = QPushButton("Copy")
        copy.clicked.connect(self.copy)
        save = QPushButton("Save to File...")
        save.clicked.connect(self.save)
        done = QPushButton("I've Saved Them")
        done.setObjectName("primary_button")
        done.setMinimumHeight(38)
        done.clicked.connect(self.accept)
        buttons.addWidget(copy)
        buttons.addWidget(save)
        buttons.addStretch()
        buttons.addWidget(done)
        layout.addLayout(buttons)

    def _text(self):
        return (f"MedPharm ERP recovery codes for {self.username}\n"
                "Each code works once.\n\n" + "\n".join(self.codes) + "\n")

    def copy(self):
        QApplication.clipboard().setText(self._text())

    def save(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Recovery Codes", f"medpharm-recovery-codes-{self.username}.txt",
            "Text files (*.txt)")
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._text())


class MfaSetupDialog(QDialog):
    """Turn on two-step verification: show the secret, check one code, then
    show the recovery codes. Used by an administrator for someone else and by
    a user for themselves (forced=True at sign-in when it's required)."""

    def __init__(self, accounts, account_type, account_id, username, actor_id=None,
                 forced: bool = False, parent=None):
        super().__init__(parent)
        self.accounts = accounts
        self.account_type = account_type
        self.account_id = account_id
        self.username = username
        self.actor_id = actor_id
        self.recovery_codes = None
        self.setup = accounts.begin_mfa_setup(account_type, account_id, username)
        self.setWindowTitle("Set Up Two-Step Verification")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        title = QLabel(f"Two-step verification for {username}")
        title.setObjectName("section_title")
        layout.addWidget(title)
        if forced:
            layout.addWidget(_note("This account needs two-step verification. Set it up "
                                   "now to continue signing in.", "#FFB74D"))
        layout.addWidget(_note(
            "1. In an authenticator app (Google Authenticator, Microsoft Authenticator, "
            "1Password, Authy...), add an account and choose to enter a setup key."))
        layout.addWidget(_note(f"2. Account name: {username}    Type: time-based"))

        key_frame = QFrame()
        key_frame.setObjectName("card")
        key_row = QHBoxLayout(key_frame)
        key_row.setContentsMargins(16, 12, 16, 12)
        self.secret_label = QLabel(self.setup.secret_display)
        key_font = QFont(_MONO)
        key_font.setPointSize(15)
        key_font.setBold(True)
        self.secret_label.setFont(key_font)
        self.secret_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        key_row.addWidget(self.secret_label, 1)
        copy_key = QPushButton("Copy Key")
        copy_key.clicked.connect(
            lambda: QApplication.clipboard().setText(self.setup.secret))
        copy_link = QPushButton("Copy Setup Link")
        copy_link.setToolTip("An otpauth:// link that password managers can import.")
        copy_link.clicked.connect(lambda: QApplication.clipboard().setText(self.setup.uri))
        key_row.addWidget(copy_key)
        key_row.addWidget(copy_link)
        layout.addWidget(key_frame)

        layout.addWidget(_note("3. Enter the 6-digit code the app shows now."))
        code_row = QHBoxLayout()
        self.code = QLineEdit()
        self.code.setPlaceholderText("123456")
        self.code.setMaxLength(7)
        self.code.setMinimumHeight(40)
        self.code.setFont(key_font)
        self.code.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.code.setFixedWidth(180)
        self.code.returnPressed.connect(self.confirm)
        code_row.addWidget(self.code)
        code_row.addStretch()
        layout.addLayout(code_row)
        self.error = _error_label()
        layout.addWidget(self.error)

        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Turn On")
        ok.setObjectName("primary_button")
        ok.setMinimumHeight(38)
        ok.clicked.connect(self.confirm)
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        layout.addLayout(buttons)

    def confirm(self):
        try:
            self.recovery_codes = self.accounts.confirm_mfa_setup(
                self.account_type, self.account_id, self.code.text(), actor_id=self.actor_id)
        except AccountError as exc:
            self.error.setText(str(exc))
            self.error.show()
            return
        RecoveryCodesDialog(self.recovery_codes, self.username, self).exec()
        self.accept()

    def reject(self):
        if self.recovery_codes is None:
            self.accounts.cancel_mfa_setup(self.account_type, self.account_id)
        super().reject()


class MyTwoStepDialog(QDialog):
    """File > Two-Step Verification: a user's own status and actions."""

    def __init__(self, accounts, user: dict, parent=None):
        super().__init__(parent)
        self.accounts = accounts
        self.user = user
        self.setWindowTitle("Two-Step Verification")
        self.setMinimumWidth(480)
        self.layout_ = QVBoxLayout(self)
        self.layout_.setSpacing(12)
        title = QLabel("Two-step verification")
        title.setObjectName("section_title")
        self.layout_.addWidget(title)
        self.status = _note("")
        self.layout_.addWidget(self.status)
        row = QHBoxLayout()
        self.setup_btn = QPushButton("Set Up")
        self.setup_btn.setObjectName("primary_button")
        self.setup_btn.clicked.connect(self.set_up)
        self.codes_btn = QPushButton("New Recovery Codes")
        self.codes_btn.clicked.connect(self.new_codes)
        self.off_btn = QPushButton("Turn Off")
        self.off_btn.setObjectName("danger_button")
        self.off_btn.clicked.connect(self.turn_off)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        for b in (self.setup_btn, self.codes_btn, self.off_btn):
            row.addWidget(b)
        row.addStretch()
        row.addWidget(close)
        self.layout_.addLayout(row)
        self.refresh()

    def refresh(self):
        st = self.accounts.mfa_status(STAFF, self.user["id"])
        required = self.accounts.mfa_required_for(self.accounts.get_staff(self.user["id"]))
        if st["enabled"]:
            self.status.setText(
                f"On since {st['enrolled_at'][:10]}. {st['recovery_codes_left']} recovery "
                "codes left." + (" Required for this account." if required else ""))
            self.setup_btn.setText("Move to a New Phone")
        else:
            self.status.setText("Off. Turn it on so a stolen password alone can't open "
                                "your account.")
            self.setup_btn.setText("Set Up")
        self.codes_btn.setVisible(st["enabled"])
        self.off_btn.setVisible(st["enabled"])
        self.off_btn.setEnabled(st["enabled"] and not required)
        if required:
            self.off_btn.setToolTip("An administrator requires two-step verification "
                                    "for this account.")

    def _username(self):
        return self.accounts.get_staff(self.user["id"])["username"]

    def set_up(self):
        MfaSetupDialog(self.accounts, STAFF, self.user["id"], self._username(),
                       actor_id=self.user["id"], parent=self).exec()
        self.refresh()

    def _confirm_password(self, why: str) -> bool:
        """Ask for the account's password again before a change to its
        sign-in, so an unlocked, unattended desktop can't be used for it."""
        pw, ok = QInputDialog.getText(self, "Confirm Password", why,
                                      QLineEdit.EchoMode.Password)
        if not ok:
            return False
        if self.accounts.db.authenticate_user(self._username(), pw):
            return True
        QMessageBox.warning(self, "Not Changed", "That password isn't right.")
        return False

    def new_codes(self):
        if not self._confirm_password("Enter your password to make new recovery codes. "
                                      "The old ones stop working."):
            return
        codes = self.accounts.regenerate_recovery_codes(STAFF, self.user["id"],
                                                        actor_id=self.user["id"])
        RecoveryCodesDialog(codes, self._username(), self).exec()
        self.refresh()

    def turn_off(self):
        if not self._confirm_password("Enter your password to turn off two-step "
                                      "verification."):
            return
        if QMessageBox.question(
                self, "Turn Off Two-Step Verification",
                "Sign in with only your password from now on?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes:
            self.accounts.disable_mfa(self.user["id"], STAFF, self.user["id"])
            self.refresh()

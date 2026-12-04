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
MedPharm ERP - Login Dialog
"""

from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QComboBox, QPushButton, QFrame, QMessageBox, QStackedWidget, QWidget
)
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont

from security.config import _env_int
from security.lockout import LockoutTracker, AccountLockedError
from security.accounts import AccountManager, STAFF

# Failed-attempt lockout, the same rule (and MEDPHARM_LOCKOUT_* settings) as
# the portal and API. Module-level so the idle lock screen shares it.
_lockout = LockoutTracker(
    threshold=_env_int("MEDPHARM_LOCKOUT_THRESHOLD", 5),
    window_seconds=_env_int("MEDPHARM_LOCKOUT_WINDOW", 900),
    lockout_seconds=_env_int("MEDPHARM_LOCKOUT_DURATION", 1800),
)


class LoginDialog(QDialog):
    def __init__(self, db_manager, parent=None, username: str = ""):
        super().__init__(parent)
        self.db_manager = db_manager
        self.authenticated_user = None
        self._fixed_username = username
        self._pending_user = None     # passed the password, waiting for a code
        self.accounts = AccountManager(db_manager)
        self.setWindowTitle("MedPharm ERP - Login")
        self.setFixedSize(420, 480)
        self.setup_ui()

    def setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(0)
        layout.setContentsMargins(0, 0, 0, 0)

        # Header
        header = QFrame()
        header.setStyleSheet("background-color: #00BCD4; border-radius: 0;")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(40, 30, 40, 30)

        title = QLabel("MedPharm ERP")
        title.setFont(QFont("Segoe UI", 24, QFont.Weight.Bold))
        title.setStyleSheet("color: #ffffff; background: transparent;")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_layout.addWidget(title)

        subtitle = QLabel("Medical & Pharmaceutical Management")
        subtitle.setStyleSheet("color: rgba(255,255,255,0.85); font-size: 13px; background: transparent;")
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_layout.addWidget(subtitle)

        layout.addWidget(header)

        # Form
        form_container = QFrame()
        # Scope the background to the frame itself: an unscoped rule here
        # cascades to every child and hid the Sign In button's gradient.
        form_container.setObjectName("login_form")
        form_container.setStyleSheet("#login_form { background-color: #1a1d23; }")
        container_layout = QVBoxLayout(form_container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        self.pages = QStackedWidget()
        container_layout.addWidget(self.pages)
        password_page = QWidget()
        form_layout = QVBoxLayout(password_page)
        form_layout.setContentsMargins(40, 30, 40, 30)
        form_layout.setSpacing(16)

        form_layout.addWidget(QLabel("Username"))
        self.username_input = QLineEdit()
        self.username_input.setPlaceholderText("Enter your username")
        self.username_input.setMinimumHeight(40)
        if self._fixed_username:
            # Idle lock screen: only the signed-in user can resume.
            self.username_input.setText(self._fixed_username)
            self.username_input.setReadOnly(True)
        form_layout.addWidget(self.username_input)

        form_layout.addWidget(QLabel("Password"))
        self.password_input = QLineEdit()
        self.password_input.setPlaceholderText("Enter your password")
        self.password_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_input.setMinimumHeight(40)
        form_layout.addWidget(self.password_input)

        self.error_label = QLabel("")
        self.error_label.setStyleSheet("color: #E53935; font-size: 12px;")
        self.error_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.error_label.hide()
        form_layout.addWidget(self.error_label)

        form_layout.addSpacing(8)

        login_btn = QPushButton("Sign In")
        login_btn.setObjectName("primary_button")
        login_btn.setMinimumHeight(44)
        login_btn.setFont(QFont("Segoe UI", 14, QFont.Weight.Bold))
        login_btn.clicked.connect(self.attempt_login)
        form_layout.addWidget(login_btn)

        self.password_input.returnPressed.connect(self.attempt_login)
        self.username_input.returnPressed.connect(lambda: self.password_input.setFocus())

        form_layout.addStretch()

        hint = QLabel("Demo: dr.carter / doctor123")
        hint.setStyleSheet("color: #505050; font-size: 11px;")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        form_layout.addWidget(hint)

        copyright_label = QLabel("\u00a9 2026 Enlightec Ltd.")
        copyright_label.setStyleSheet("color: #505050; font-size: 10px;")
        copyright_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        form_layout.addWidget(copyright_label)

        self.pages.addWidget(password_page)
        self.pages.addWidget(self._build_code_page())
        layout.addWidget(form_container)

    def _build_code_page(self) -> QWidget:
        """Second step for accounts with two-step verification turned on."""
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(40, 30, 40, 30)
        col.setSpacing(14)

        heading = QLabel("Two-step verification")
        heading.setFont(QFont("Segoe UI", 15, QFont.Weight.Bold))
        col.addWidget(heading)
        self.code_intro = QLabel(
            "Enter the 6-digit code from your authenticator app, "
            "or one of your recovery codes.")
        self.code_intro.setWordWrap(True)
        self.code_intro.setStyleSheet("color: #a0a0a0; font-size: 12px;")
        col.addWidget(self.code_intro)

        self.code_input = QLineEdit()
        self.code_input.setPlaceholderText("123456 or a recovery code")
        self.code_input.setMinimumHeight(44)
        self.code_input.setMaxLength(20)
        self.code_input.setFont(QFont("Consolas", 16))
        self.code_input.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.code_input.returnPressed.connect(self.verify_code)
        col.addWidget(self.code_input)

        self.code_error = QLabel("")
        self.code_error.setStyleSheet("color: #E53935; font-size: 12px;")
        self.code_error.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.code_error.setWordWrap(True)
        self.code_error.hide()
        col.addWidget(self.code_error)

        verify_btn = QPushButton("Verify")
        verify_btn.setObjectName("primary_button")
        verify_btn.setMinimumHeight(44)
        verify_btn.setFont(QFont("Segoe UI", 14, QFont.Weight.Bold))
        verify_btn.clicked.connect(self.verify_code)
        col.addWidget(verify_btn)

        back_btn = QPushButton("Back")
        back_btn.setMinimumHeight(36)
        back_btn.clicked.connect(self.back_to_password)
        col.addWidget(back_btn)

        col.addStretch()
        hint = QLabel("Lost your phone? Use a recovery code, or ask an "
                      "administrator to reset two-step verification.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #606060; font-size: 11px;")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        col.addWidget(hint)
        return page

    def back_to_password(self):
        self._pending_user = None
        self.code_input.clear()
        self.code_error.hide()
        self.password_input.clear()
        self.pages.setCurrentIndex(0)
        self.password_input.setFocus()

    def attempt_login(self):
        username = self.username_input.text().strip()
        password = self.password_input.text()

        if not username or not password:
            self.show_error("Please enter both username and password")
            return

        key = f"desktop:{username.lower()}"
        try:
            _lockout.assert_not_locked(key)
        except AccountLockedError as exc:
            minutes = max(1, exc.retry_after // 60)
            self.show_error(f"Too many failed attempts. Try again in {minutes} minutes.")
            return

        user = self.db_manager.authenticate_user(username, password)
        if not user:
            self._failed(username, key, "bad_credentials", self.show_error,
                         "Invalid username or password.")
            self.password_input.clear()
            self.password_input.setFocus()
            return
        if self.accounts.mfa_status(STAFF, user.id)["enabled"]:
            # Don't clear the failure count until the second step passes.
            self._pending_user = user
            self.code_input.clear()
            self.code_error.hide()
            self.pages.setCurrentIndex(1)
            self.code_input.setFocus()
            return
        _lockout.record_success(key)
        self._finish(user)

    def verify_code(self):
        user = self._pending_user
        if user is None:
            return
        key = f"desktop:{user.username.lower()}"
        try:
            _lockout.assert_not_locked(key)
        except AccountLockedError as exc:
            minutes = max(1, exc.retry_after // 60)
            self.show_code_error(f"Too many failed attempts. Try again in {minutes} minutes.")
            return
        kind = self.accounts.verify_mfa(STAFF, user.id, self.code_input.text())
        if not kind:
            self._failed(user.username, key, "bad_mfa_code", self.show_code_error,
                         "That code isn't right.")
            self.code_input.clear()
            self.code_input.setFocus()
            return
        _lockout.record_success(key)
        if kind == "recovery":
            left = self.accounts.mfa_status(STAFF, user.id)["recovery_codes_left"]
            QMessageBox.information(
                self, "Recovery code used",
                f"That recovery code is now used up. You have {left} left.\n\n"
                "Make new ones under File > Two-Step Verification.")
        self._finish(user)

    def _failed(self, username, key, reason, show, message):
        remaining = _lockout.record_failure(key)
        try:
            self.db_manager.record_failed_login(
                username=username, account_type="staff",
                user_agent="MedPharm desktop", reason=reason)
        except Exception:
            pass
        if remaining == 0:
            show("Account locked after too many failed attempts.")
        else:
            show(f"{message} {remaining} attempts remaining.")

    def _finish(self, user):
        """Password (and code) accepted: ask for anything the account still
        owes before it may be used, then sign in."""
        from qt_app.dialogs.account_dialogs import ChangePasswordDialog, MfaSetupDialog
        if user.must_change_password:
            dlg = ChangePasswordDialog(self.accounts, user, forced=True, parent=self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                self.back_to_password()
                return
        if (self.accounts.mfa_required_for(user)
                and not self.accounts.mfa_status(STAFF, user.id)["enabled"]):
            dlg = MfaSetupDialog(self.accounts, STAFF, user.id, user.username,
                                 actor_id=user.id, forced=True, parent=self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                self.back_to_password()
                return
        self.authenticated_user = user
        try:
            self.accounts.record_staff_login(user.id)
            self.db_manager.log_action(
                user.id, "Desktop: unlock" if self._fixed_username else "Desktop: login",
                "user", user.id)
        except Exception:
            pass
        self.accept()

    def show_code_error(self, message):
        self.code_error.setText(message)
        self.code_error.show()

    def show_error(self, message):
        self.error_label.setText(message)
        self.error_label.show()

/*
 * MedPharm ERP - macOS Application
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * Author: Robert Andrew Stillwell
 * Email: Andrew.Stillwell@enlightec.com
 * License: GNU General Public License v3.0
 *
 * PasswordChangeForm — checks the change-password form before it goes to the
 * server, so simple slips (a typo in the confirmation, an empty box) are
 * caught on the device. The server still applies the full password policy
 * and the password-history check. Foundation-only, so it is part of the
 * MedPharmCore package that swift_lint.sh compile-checks.
 */

import Foundation

enum PasswordChangeForm {

    /// Returns what to fix, or nil when the form can be sent.
    static func validate(current: String, new: String, confirm: String,
                         minLength: Int? = nil) -> String? {
        if current.isEmpty { return "Enter your current password." }
        if new.isEmpty { return "Enter a new password." }
        if let minLength = minLength, minLength > 0, new.count < minLength {
            return "Password must be at least \(minLength) characters."
        }
        if new != confirm { return "The new passwords don't match." }
        if new == current { return "Choose a password you haven't used before." }
        return nil
    }
}

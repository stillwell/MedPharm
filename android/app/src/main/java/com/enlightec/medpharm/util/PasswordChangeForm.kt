/*
 * MedPharm ERP - Android Application
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * Author: Robert Andrew Stillwell
 * Email: Andrew.Stillwell@enlightec.com
 * License: GNU General Public License v3.0
 */

package com.enlightec.medpharm.util

/**
 * Checks the change-password form before it goes to the server, so simple
 * slips (a typo in the confirmation, an empty box) are caught on the phone.
 * The server still applies the full password policy and history check.
 */
object PasswordChangeForm {

    /** Returns what to fix, or null when the form can be sent. */
    fun validate(
        currentPassword: String,
        newPassword: String,
        confirmPassword: String,
        minLength: Int? = null,
    ): String? = when {
        currentPassword.isEmpty() -> "Enter your current password."
        newPassword.isEmpty() -> "Enter a new password."
        minLength != null && minLength > 0 && newPassword.length < minLength ->
            "Password must be at least $minLength characters."
        newPassword != confirmPassword -> "The new passwords don't match."
        newPassword == currentPassword -> "Choose a password you haven't used before."
        else -> null
    }
}

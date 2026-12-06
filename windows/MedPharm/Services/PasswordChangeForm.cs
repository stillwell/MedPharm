/*
 * MedPharm ERP - Windows Desktop Application
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * Author: Robert Andrew Stillwell
 * License: GNU General Public License v3.0
 */

namespace MedPharm.Services;

/// <summary>
/// Checks the change-password form before it goes to the server, so simple
/// slips (a typo in the confirmation, an empty box) are caught here. The
/// server still applies the full password policy and history check.
/// </summary>
public static class PasswordChangeForm
{
    /// <summary>Returns what to fix, or null when the form can be sent.</summary>
    public static string? Validate(string current, string newPassword, string confirm,
                                   int? minLength = null)
    {
        if (string.IsNullOrEmpty(current)) return "Enter your current password.";
        if (string.IsNullOrEmpty(newPassword)) return "Enter a new password.";
        if (minLength is > 0 && newPassword.Length < minLength)
            return $"Password must be at least {minLength} characters.";
        if (newPassword != confirm) return "The new passwords don't match.";
        if (newPassword == current) return "Choose a password you haven't used before.";
        return null;
    }
}

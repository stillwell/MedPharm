/*
 * MedPharm ERP - Android Application
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * License: GNU General Public License v3.0
 */

package com.enlightec.medpharm.util

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class PasswordChangeFormTest {

    @Test
    fun acceptsAMatchingNewPassword() {
        assertNull(PasswordChangeForm.validate("patient123", "Harbor-Quartz-77!", "Harbor-Quartz-77!", 12))
    }

    @Test
    fun asksForTheCurrentPassword() {
        assertEquals("Enter your current password.",
            PasswordChangeForm.validate("", "Harbor-Quartz-77!", "Harbor-Quartz-77!"))
    }

    @Test
    fun asksForANewPassword() {
        assertEquals("Enter a new password.", PasswordChangeForm.validate("old", "", ""))
    }

    @Test
    fun catchesAMismatchedConfirmation() {
        assertEquals("The new passwords don't match.",
            PasswordChangeForm.validate("old", "Harbor-Quartz-77!", "Harbor-Quartz-77"))
    }

    @Test
    fun refusesTheSamePasswordAgain() {
        assertEquals("Choose a password you haven't used before.",
            PasswordChangeForm.validate("Harbor-Quartz-77!", "Harbor-Quartz-77!", "Harbor-Quartz-77!"))
    }

    @Test
    fun checksTheServersMinimumLength() {
        assertEquals("Password must be at least 12 characters.",
            PasswordChangeForm.validate("old", "Short-1!", "Short-1!", 12))
        assertNull(PasswordChangeForm.validate("old", "Short-1!", "Short-1!", null))
    }
}

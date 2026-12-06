/*
 * MedPharm ERP - macOS Application tests
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * License: GNU General Public License v3.0
 */

import XCTest
@testable import MedPharmCore

final class PasswordChangeFormTests: XCTestCase {

    func testAcceptsAMatchingNewPassword() {
        XCTAssertNil(PasswordChangeForm.validate(
            current: "patient123", new: "Harbor-Quartz-77!", confirm: "Harbor-Quartz-77!", minLength: 12))
    }

    func testAsksForTheCurrentPassword() {
        XCTAssertEqual(PasswordChangeForm.validate(
            current: "", new: "Harbor-Quartz-77!", confirm: "Harbor-Quartz-77!"),
            "Enter your current password.")
    }

    func testAsksForANewPassword() {
        XCTAssertEqual(PasswordChangeForm.validate(current: "old", new: "", confirm: ""),
                       "Enter a new password.")
    }

    func testCatchesAMismatchedConfirmation() {
        XCTAssertEqual(PasswordChangeForm.validate(
            current: "old", new: "Harbor-Quartz-77!", confirm: "Harbor-Quartz-77"),
            "The new passwords don't match.")
    }

    func testRefusesTheSamePasswordAgain() {
        XCTAssertEqual(PasswordChangeForm.validate(
            current: "Harbor-Quartz-77!", new: "Harbor-Quartz-77!", confirm: "Harbor-Quartz-77!"),
            "Choose a password you haven't used before.")
    }

    func testChecksTheServersMinimumLength() {
        XCTAssertEqual(PasswordChangeForm.validate(
            current: "old", new: "Short-1!", confirm: "Short-1!", minLength: 12),
            "Password must be at least 12 characters.")
        XCTAssertNil(PasswordChangeForm.validate(current: "old", new: "Short-1!", confirm: "Short-1!"))
    }

    func testDecodesTheTemporaryPasswordFlag() throws {
        let base = #"{"access_token":"a","refresh_token":"r","user":{"id":1,"username":"u","name":"N","type":"patient"}"#
        let flagged = try JSONDecoder().decode(
            LoginResponse.self, from: Data((base + #","password_change_required":true}"#).utf8))
        XCTAssertEqual(flagged.password_change_required, true)
        let older = try JSONDecoder().decode(LoginResponse.self, from: Data((base + "}").utf8))
        XCTAssertNil(older.password_change_required)
    }
}

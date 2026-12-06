/*
 * MedPharm ERP - macOS Application
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * Author: Robert Andrew Stillwell
 * Email: Andrew.Stillwell@enlightec.com
 * License: GNU General Public License v3.0
 */

import Foundation
import SwiftUI

@MainActor
class AuthManager: ObservableObject {
    @Published var isAuthenticated: Bool = false
    @Published var currentUser: UserInfo?
    @Published var errorMessage: String?
    @Published var isLoading: Bool = false
    /// While true the server only lets this account choose a new password,
    /// so the app shows ChangePasswordView in place of everything else.
    @Published var passwordChangeRequired: Bool = false
    /// A short note for the sign-in window, such as "Password changed".
    @Published var notice: String?

    private static let passwordChangeKey = "password_change_required"

    init() {
        if KeychainHelper.get(key: "access_token") != nil {
            isAuthenticated = true
            passwordChangeRequired = UserDefaults.standard.bool(forKey: Self.passwordChangeKey)
        }
    }

    /// Changes the signed-in account's password. The server then revokes every
    /// token for the account, so this signs out and asks for the new password.
    func changePassword(current: String, new: String) async throws {
        let _: MessageResponse = try await APIClient.shared.request(
            "auth/password", method: "POST",
            body: ChangePasswordRequest(current_password: current, new_password: new))
        await logout()
        notice = "Password changed. Sign in again with your new password."
    }

    func patientLogin(username: String, password: String) async {
        await login(endpoint: "auth/login/patient", username: username, password: password)
    }

    func staffLogin(username: String, password: String) async {
        await login(endpoint: "auth/login/staff", username: username, password: password)
    }

    private func login(endpoint: String, username: String, password: String) async {
        isLoading = true
        errorMessage = nil
        do {
            let body = LoginRequest(username: username, password: password)
            let response: LoginResponse = try await APIClient.shared.request(
                endpoint, method: "POST", body: body)
            await APIClient.shared.setTokens(
                access: response.access_token, refresh: response.refresh_token)
            currentUser = response.user
            let mustChange = response.password_change_required ?? false
            UserDefaults.standard.set(mustChange, forKey: Self.passwordChangeKey)
            passwordChangeRequired = mustChange
            notice = nil
            isAuthenticated = true
        } catch {
            errorMessage = error.localizedDescription
        }
        isLoading = false
    }

    func logout() async {
        await APIClient.shared.clearTokens()
        UserDefaults.standard.removeObject(forKey: Self.passwordChangeKey)
        passwordChangeRequired = false
        currentUser = nil
        isAuthenticated = false
    }
}

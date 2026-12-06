/*
 * MedPharm ERP - iOS Application
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * Author: Robert Andrew Stillwell
 * Email: Andrew.Stillwell@enlightec.com
 * License: GNU General Public License v3.0
 */

import SwiftUI

@MainActor
class AuthManager: ObservableObject {
    @Published var isAuthenticated = false
    @Published var currentUser: UserInfo?
    @Published var isLoading = false
    @Published var errorMessage: String?
    /// While true the server only lets this account choose a new password,
    /// so the app shows ChangePasswordView in place of everything else.
    @Published var passwordChangeRequired = false
    /// A short note for the sign-in screen, such as "Password changed".
    @Published var notice: String?

    private static let passwordChangeKey = "password_change_required"

    init() {
        isAuthenticated = KeychainHelper.get(key: "access_token") != nil
        passwordChangeRequired = isAuthenticated
            && UserDefaults.standard.bool(forKey: Self.passwordChangeKey)
    }

    private func signedIn(_ response: LoginResponse) async {
        await APIClient.shared.setTokens(access: response.access_token, refresh: response.refresh_token)
        currentUser = response.user
        UserDefaults.standard.set(response.user.name, forKey: "user_name")
        UserDefaults.standard.set(response.user.type, forKey: "user_type")
        let mustChange = response.password_change_required ?? false
        UserDefaults.standard.set(mustChange, forKey: Self.passwordChangeKey)
        passwordChangeRequired = mustChange
        notice = nil
        isAuthenticated = true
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
        isLoading = true; errorMessage = nil
        do {
            let response: LoginResponse = try await APIClient.shared.request(
                "auth/login/patient", method: "POST",
                body: LoginRequest(username: username, password: password))
            await signedIn(response)
        } catch {
            errorMessage = error.localizedDescription
        }
        isLoading = false
    }

    func staffLogin(username: String, password: String) async {
        isLoading = true; errorMessage = nil
        do {
            let response: LoginResponse = try await APIClient.shared.request(
                "auth/login/staff", method: "POST",
                body: LoginRequest(username: username, password: password))
            await signedIn(response)
        } catch {
            errorMessage = error.localizedDescription
        }
        isLoading = false
    }

    func logout() async {
        await APIClient.shared.clearTokens()
        UserDefaults.standard.removeObject(forKey: "user_name")
        UserDefaults.standard.removeObject(forKey: "user_type")
        UserDefaults.standard.removeObject(forKey: Self.passwordChangeKey)
        passwordChangeRequired = false
        currentUser = nil
        isAuthenticated = false
    }
}

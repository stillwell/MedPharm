/*
 * MedPharm ERP - iOS Application
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * Author: Robert Andrew Stillwell
 * Email: Andrew.Stillwell@enlightec.com
 * License: GNU General Public License v3.0
 *
 * ChangePasswordView — the signed-in patient or staff member chooses a new
 * password. Reached from More › Account, or shown in place of the app right
 * after sign-in while the clinic's temporary password is still in place
 * (`forced`), when the only other way out is signing out.
 *
 * A successful change revokes every token for the account, so the app signs
 * out and the sign-in screen asks for the new password.
 */

import SwiftUI

struct ChangePasswordView: View {
    @EnvironmentObject var authManager: AuthManager

    var forced: Bool = false

    @State private var currentPassword = ""
    @State private var newPassword = ""
    @State private var confirmPassword = ""
    @State private var rules: String?
    @State private var minLength: Int?
    @State private var isSaving = false
    @State private var errorMessage: String?

    var body: some View {
        Form {
            Section {
                Text(forced
                     ? "Your password was reset by the clinic. Choose a new one to continue."
                     : "You'll be signed out everywhere, including here, and can sign in again with the new password.")
                    .font(.footnote)
                    .foregroundColor(MPColor.textMuted)
            }
            Section(forced ? "Temporary password" : "Current password") {
                SecureField(forced ? "Temporary password" : "Current password",
                            text: $currentPassword)
                    .textContentType(.password)
            }
            Section {
                SecureField("New password", text: $newPassword)
                    .textContentType(.newPassword)
                SecureField("Confirm new password", text: $confirmPassword)
                    .textContentType(.newPassword)
            } header: {
                Text("New password")
            } footer: {
                Text(rules ?? "Use a long password with an uppercase letter, a lowercase letter, a digit and a symbol.")
            }
            if let error = errorMessage {
                Section {
                    Text(error)
                        .foregroundColor(MPColor.danger)
                        .font(.callout)
                }
            }
            Section {
                Button {
                    Task { await save() }
                } label: {
                    HStack(spacing: 8) {
                        if isSaving {
                            ProgressView()
                        } else {
                            Image(systemName: "key.fill")
                        }
                        Text(isSaving ? "Changing…" : "Change Password")
                    }
                    .frame(maxWidth: .infinity)
                }
                .disabled(isSaving)
            }
        }
        .scrollContentBackground(.hidden)
        .background(MPColor.bg)
        .navigationTitle("Change Password")
        .navigationBarTitleDisplayMode(.inline)
        .navigationBarBackButtonHidden(forced)
        .toolbar {
            if forced {
                ToolbarItem(placement: .topBarLeading) {
                    Button("Sign Out") {
                        Task { await authManager.logout() }
                    }
                    .disabled(isSaving)
                }
            }
        }
        .task { await loadRules() }
    }

    private func loadRules() async {
        do {
            let response: PasswordRulesResponse = try await APIClient.shared
                .request("auth/password/rules")
            rules = response.rules
            minLength = response.min_length
        } catch {
            // Older servers don't have this endpoint; the form still works without it.
        }
    }

    private func save() async {
        if let problem = PasswordChangeForm.validate(
            current: currentPassword, new: newPassword,
            confirm: confirmPassword, minLength: minLength) {
            errorMessage = problem
            return
        }
        errorMessage = nil
        isSaving = true
        defer { isSaving = false }
        do {
            try await authManager.changePassword(current: currentPassword, new: newPassword)
        } catch {
            errorMessage = error.localizedDescription
        }
    }
}

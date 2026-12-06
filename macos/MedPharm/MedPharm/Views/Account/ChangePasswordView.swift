/*
 * MedPharm ERP - macOS Application
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * Author: Robert Andrew Stillwell
 * Email: Andrew.Stillwell@enlightec.com
 * License: GNU General Public License v3.0
 *
 * ChangePasswordView — the signed-in patient or staff member chooses a new
 * password. Reached from the sidebar, or shown in place of the app right
 * after sign-in while the clinic's temporary password is still in place
 * (`forced`), when the only other way out is signing out.
 *
 * A successful change revokes every token for the account, so the app signs
 * out and the sign-in window asks for the new password.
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
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                VStack(alignment: .leading, spacing: 6) {
                    Text("Change Password").font(.largeTitle).bold()
                    Text(forced
                         ? "Your password was reset by the clinic. Choose a new one to continue."
                         : "You'll be signed out everywhere, including here, and can sign in again with the new password.")
                        .font(.callout)
                        .foregroundColor(MPColor.textMuted)
                        .fixedSize(horizontal: false, vertical: true)
                }

                VStack(alignment: .leading, spacing: 16) {
                    field(forced ? "TEMPORARY PASSWORD" : "CURRENT PASSWORD", text: $currentPassword)
                    field("NEW PASSWORD", text: $newPassword)
                    Text(rules ?? "Use a long password with an uppercase letter, a lowercase letter, a digit and a symbol.")
                        .font(.caption)
                        .foregroundColor(MPColor.textMuted)
                        .fixedSize(horizontal: false, vertical: true)
                    field("CONFIRM NEW PASSWORD", text: $confirmPassword)

                    if let error = errorMessage {
                        Text(error)
                            .foregroundColor(MPColor.danger)
                            .font(.caption)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(10)
                            .background(
                                RoundedRectangle(cornerRadius: 10).fill(MPColor.danger.opacity(0.12))
                            )
                    }

                    Button {
                        Task { await save() }
                    } label: {
                        if isSaving {
                            ProgressView().scaleEffect(0.7)
                        } else {
                            Label("Change Password", systemImage: "key.fill")
                        }
                    }
                    .buttonStyle(MPPrimaryButtonStyle())
                    .keyboardShortcut(.defaultAction)
                    .disabled(isSaving)

                    if forced {
                        Button("Sign Out") {
                            Task { await authManager.logout() }
                        }
                        .buttonStyle(.link)
                        .foregroundColor(MPColor.primary)
                        .frame(maxWidth: .infinity)
                        .disabled(isSaving)
                    }
                }
                .mpCard(padding: 24)
                .frame(maxWidth: 460)
            }
            .padding(24)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .task { await loadRules() }
    }

    private func field(_ label: String, text: Binding<String>) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(label).font(.caption).kerning(1.2).foregroundColor(MPColor.textMuted)
            SecureField("", text: text).textFieldStyle(MPTextFieldStyle())
        }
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

/*
 * MedPharm ERP - Windows Desktop Application
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * Author: Robert Andrew Stillwell
 * License: GNU General Public License v3.0
 */

using System;
using System.Threading.Tasks;
using System.Windows;
using MedPharm.Models;
using MedPharm.Services;

namespace MedPharm.Views;

/// <summary>
/// Change the signed-in account's password. DialogResult is true once the
/// server has accepted the new password; by then every token for the account
/// has been revoked, so the caller signs out and returns to the login window.
/// </summary>
public partial class ChangePasswordDialog : Window
{
    public const string ChangedNotice = "Password changed. Sign in again with your new password.";

    private int? _minLength;

    public ChangePasswordDialog(bool forced = false)
    {
        InitializeComponent();
        if (forced)
        {
            IntroText.Text = "Your password was reset by the clinic. Choose a new one to continue.";
            CurrentLabel.Text = "TEMPORARY PASSWORD";
            CancelBtn.Content = "Sign Out";
        }
        Loaded += async (_, _) => await LoadRules();
    }

    private async Task LoadRules()
    {
        try
        {
            var rules = await App.Api.GetAsync<PasswordRulesResponse>("auth/password/rules");
            _minLength = rules.MinLength;
            if (!string.IsNullOrWhiteSpace(rules.Rules)) RulesText.Text = rules.Rules;
        }
        catch
        {
            // Older servers don't have this endpoint; the form still works without it.
        }
        CurrentBox.Focus();
    }

    private async void SaveBtn_Click(object sender, RoutedEventArgs e)
    {
        var current = CurrentBox.Password;
        var newPassword = NewBox.Password;
        var problem = PasswordChangeForm.Validate(current, newPassword, ConfirmBox.Password, _minLength);
        if (problem != null)
        {
            ShowError(problem);
            return;
        }

        ErrorText.Visibility = Visibility.Collapsed;
        SaveBtn.IsEnabled = false;
        CancelBtn.IsEnabled = false;
        try
        {
            await App.Api.PostAsync<MessageResponse>("auth/password", new
            {
                current_password = current,
                new_password = newPassword
            });
            DialogResult = true;
            Close();
        }
        catch (Exception ex)
        {
            ShowError(ex.Message);
            SaveBtn.IsEnabled = true;
            CancelBtn.IsEnabled = true;
        }
    }

    private void ShowError(string message)
    {
        ErrorText.Text = message;
        ErrorText.Visibility = Visibility.Visible;
    }

    private void CancelBtn_Click(object sender, RoutedEventArgs e)
    {
        DialogResult = false;
        Close();
    }
}

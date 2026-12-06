/*
 * MedPharm ERP - Windows Desktop Application tests
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * License: GNU General Public License v3.0
 */

using MedPharm.Models;
using MedPharm.Services;
using Newtonsoft.Json;
using Xunit;

namespace MedPharm.Tests;

public class PasswordChangeFormTests
{
    [Fact]
    public void AcceptsAMatchingNewPassword() =>
        Assert.Null(PasswordChangeForm.Validate("patient123", "Harbor-Quartz-77!", "Harbor-Quartz-77!", 12));

    [Fact]
    public void AsksForTheCurrentPassword() =>
        Assert.Equal("Enter your current password.",
            PasswordChangeForm.Validate("", "Harbor-Quartz-77!", "Harbor-Quartz-77!"));

    [Fact]
    public void AsksForANewPassword() =>
        Assert.Equal("Enter a new password.", PasswordChangeForm.Validate("old", "", ""));

    [Fact]
    public void CatchesAMismatchedConfirmation() =>
        Assert.Equal("The new passwords don't match.",
            PasswordChangeForm.Validate("old", "Harbor-Quartz-77!", "Harbor-Quartz-77"));

    [Fact]
    public void RefusesTheSamePasswordAgain() =>
        Assert.Equal("Choose a password you haven't used before.",
            PasswordChangeForm.Validate("Harbor-Quartz-77!", "Harbor-Quartz-77!", "Harbor-Quartz-77!"));

    [Fact]
    public void ChecksTheServersMinimumLength()
    {
        Assert.Equal("Password must be at least 12 characters.",
            PasswordChangeForm.Validate("old", "Short-1!", "Short-1!", 12));
        Assert.Null(PasswordChangeForm.Validate("old", "Short-1!", "Short-1!"));
    }
}

public class PasswordApiModelTests
{
    private const string Login =
        "{\"access_token\":\"a\",\"refresh_token\":\"r\",\"user\":{\"id\":1,\"username\":\"u\",\"name\":\"N\",\"type\":\"patient\"}";

    [Fact]
    public void ReadsTheTemporaryPasswordFlag()
    {
        var resp = JsonConvert.DeserializeObject<LoginResponse>(Login + ",\"password_change_required\":true}");
        Assert.True(resp!.PasswordChangeRequired);
    }

    [Fact]
    public void OlderServersWithoutTheFlagMeanNoChangeNeeded()
    {
        var resp = JsonConvert.DeserializeObject<LoginResponse>(Login + "}");
        Assert.False(resp!.PasswordChangeRequired);
    }

    [Fact]
    public void ReadsThePasswordRules()
    {
        var rules = JsonConvert.DeserializeObject<PasswordRulesResponse>(
            "{\"rules\":\"At least 12 characters\",\"min_length\":12}");
        Assert.Equal("At least 12 characters", rules!.Rules);
        Assert.Equal(12, rules.MinLength);
    }
}

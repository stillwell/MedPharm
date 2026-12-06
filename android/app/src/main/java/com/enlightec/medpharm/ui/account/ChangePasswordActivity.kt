/*
 * MedPharm ERP - Android Application
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * Author: Robert Andrew Stillwell
 * Email: Andrew.Stillwell@enlightec.com
 * License: GNU General Public License v3.0
 */

package com.enlightec.medpharm.ui.account

import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.view.View
import androidx.activity.OnBackPressedCallback
import androidx.activity.viewModels
import androidx.appcompat.app.AppCompatActivity
import com.enlightec.medpharm.R
import com.enlightec.medpharm.databinding.ActivityChangePasswordBinding
import com.enlightec.medpharm.ui.auth.LoginActivity
import com.enlightec.medpharm.util.PasswordChangeForm
import com.enlightec.medpharm.util.Resource
import com.enlightec.medpharm.util.TokenManager

/**
 * Lets the signed-in patient or staff member choose a new password.
 *
 * Opened from the overflow menu, or straight after sign-in while the clinic's
 * temporary password is still in place ([EXTRA_FORCED]). In that case the
 * screen can't be skipped: going back signs out instead.
 *
 * A successful change revokes every token for the account, so the app signs
 * out and returns to the sign-in screen with a note to use the new password.
 */
class ChangePasswordActivity : AppCompatActivity() {

    private lateinit var binding: ActivityChangePasswordBinding
    private val viewModel: ChangePasswordViewModel by viewModels()
    private var forced = false
    private var minLength: Int? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityChangePasswordBinding.inflate(layoutInflater)
        setContentView(binding.root)

        forced = intent.getBooleanExtra(EXTRA_FORCED, false)
                || TokenManager.getInstance(this).passwordChangeRequired

        setSupportActionBar(binding.toolbar)
        supportActionBar?.setDisplayHomeAsUpEnabled(!forced)
        supportActionBar?.title = getString(R.string.change_password_title)

        if (forced) {
            binding.tvIntro.setText(R.string.change_password_forced_intro)
            binding.tilCurrentPassword.hint = getString(R.string.hint_temporary_password)
            binding.btnCancel.setText(R.string.action_logout)
        }

        binding.btnSave.setOnClickListener { submit() }
        binding.btnCancel.setOnClickListener { leave() }
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() = leave()
        })

        viewModel.rules.observe(this) { rules ->
            minLength = rules.minLength
            rules.rules?.takeIf { it.isNotBlank() }?.let { binding.tvRules.text = it }
        }
        viewModel.result.observe(this) { result ->
            when (result) {
                is Resource.Loading -> setBusy(true)
                is Resource.Success -> signOutAfterChange()
                is Resource.Error -> {
                    setBusy(false)
                    showError(result.message)
                }
            }
        }
        viewModel.loadRules()
    }

    private fun submit() {
        val current = binding.etCurrentPassword.text?.toString().orEmpty()
        val new = binding.etNewPassword.text?.toString().orEmpty()
        val confirm = binding.etConfirmPassword.text?.toString().orEmpty()
        val problem = PasswordChangeForm.validate(current, new, confirm, minLength)
        if (problem != null) {
            showError(problem)
            return
        }
        binding.tvError.visibility = View.GONE
        viewModel.changePassword(current, new)
    }

    private fun showError(message: String) {
        binding.tvError.text = message
        binding.tvError.visibility = View.VISIBLE
    }

    private fun setBusy(busy: Boolean) {
        binding.progressBar.visibility = if (busy) View.VISIBLE else View.GONE
        binding.btnSave.isEnabled = !busy
        binding.btnCancel.isEnabled = !busy
    }

    private fun leave() {
        if (forced) {
            TokenManager.getInstance(this).clearSession()
            startActivity(Intent(this, LoginActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK))
        }
        finish()
    }

    private fun signOutAfterChange() {
        TokenManager.getInstance(this).clearSession()
        startActivity(Intent(this, LoginActivity::class.java)
            .putExtra(LoginActivity.EXTRA_NOTICE, getString(R.string.change_password_done))
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK))
        finish()
    }

    override fun onSupportNavigateUp(): Boolean {
        leave()
        return true
    }

    companion object {
        const val EXTRA_FORCED = "com.enlightec.medpharm.extra.PASSWORD_CHANGE_FORCED"

        fun intent(context: Context, forced: Boolean = false): Intent =
            Intent(context, ChangePasswordActivity::class.java).putExtra(EXTRA_FORCED, forced)
    }
}

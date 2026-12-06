/*
 * MedPharm ERP - Android Application
 * Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
 * Author: Robert Andrew Stillwell
 * Email: Andrew.Stillwell@enlightec.com
 * License: GNU General Public License v3.0
 */

package com.enlightec.medpharm.ui.account

import androidx.lifecycle.LiveData
import androidx.lifecycle.MutableLiveData
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.enlightec.medpharm.data.model.MessageResponse
import com.enlightec.medpharm.data.model.PasswordRulesResponse
import com.enlightec.medpharm.data.repository.MedPharmRepository
import com.enlightec.medpharm.util.Resource
import kotlinx.coroutines.launch

class ChangePasswordViewModel : ViewModel() {

    private val repository = MedPharmRepository()

    private val _rules = MutableLiveData<PasswordRulesResponse>()
    val rules: LiveData<PasswordRulesResponse> = _rules

    private val _result = MutableLiveData<Resource<MessageResponse>>()
    val result: LiveData<Resource<MessageResponse>> = _result

    fun loadRules() {
        viewModelScope.launch {
            // Older servers don't have this endpoint; the form still works without it.
            val rules = repository.getPasswordRules()
            if (rules is Resource.Success) _rules.value = rules.data
        }
    }

    fun changePassword(currentPassword: String, newPassword: String) {
        _result.value = Resource.Loading
        viewModelScope.launch {
            _result.value = repository.changePassword(currentPassword, newPassword)
        }
    }
}

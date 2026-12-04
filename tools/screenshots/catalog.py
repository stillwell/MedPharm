# MedPharm ERP - Medical & Pharmaceutical Management System
# Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
# Author: Robert Andrew Stillwell
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
The list of screenshots, in README order, with their captions.

Each entry is (file name, caption). File names are stable so the README
links never change; the capture scripts write one PNG per entry under
docs/screenshots/<group>/ and the README section is rebuilt from this list.
"""

DESKTOP = [
    ("login.png", "Sign-in window"),
    ("login_bad_password.png", "Sign-in window after a wrong password"),
    ("dashboard.png", "Dashboard: today's KPIs, appointment board and recent activity"),
    ("patients.png", "Patients: search list and the Demographics tab"),
    ("patients_insurance.png", "Patients > Insurance tab"),
    ("patients_allergies.png", "Patients > Allergies tab"),
    ("patients_vitals.png", "Patients > Vitals tab"),
    ("patients_diagnoses.png", "Patients > Diagnoses tab"),
    ("patients_prescriptions.png", "Patients > Prescriptions tab"),
    ("patients_billing.png", "Patients > Billing tab"),
    ("patients_notes.png", "Patients > Private Notes tab"),
    ("patients_new_note.png", "New Private Note dialog"),
    ("patients_add_patient.png", "Add New Patient dialog"),
    ("prescriptions.png", "Prescriptions: list with status filter"),
    ("prescription_detail.png", "Prescription detail dialog"),
    ("prescription_new.png", "New Prescription dialog"),
    ("prescription_new_patient.png", "New Prescription dialog with a patient chosen"),
    ("prescription_new_diagnosis.png", "New Diagnosis dialog (from New Prescription)"),
    ("medications.png", "Medications catalogue"),
    ("medications_detail.png", "Medications catalogue with a drug's detail panel"),
    ("medications_price_update.png", "Price Update confirmation"),
    ("medications_export.png", "Export Medications (CSV) dialog"),
    ("appointments.png", "Appointments: day board and full schedule"),
    ("appointment_detail.png", "Appointment details"),
    ("appointment_new.png", "New Appointment dialog"),
    ("appointment_new_patient.png", "New Appointment dialog with a patient chosen"),
    ("records.png", "Medical Records"),
    ("records_patient.png", "Medical Records for a chosen patient"),
    ("records_new.png", "New Medical Record dialog"),
    ("billing.png", "Billing: invoices, summary and payments"),
    ("billing_invoice_detail.png", "Invoice detail dialog"),
    ("billing_record_payment.png", "Record Payment dialog"),
    ("billing_submit_claim.png", "Insurance Claim submission dialog"),
    ("billing_claims.png", "Insurance Claims Management"),
    ("billing_process_claim.png", "Process Claim dialog"),
    ("messages.png", "Secure Messages"),
    ("symptoms.png", "Symptoms catalogue"),
    ("symptoms_detail.png", "Symptoms catalogue with a symptom selected"),
    ("conditions.png", "Conditions catalogue"),
    ("analytics.png", "Analytics: revenue, demographics, medications and providers"),
    ("menu_file.png", "File menu"),
    ("menu_tools.png", "Tools menu"),
    ("menu_help.png", "Help menu"),
    ("about.png", "About MedPharm ERP"),
    ("logout.png", "Logout confirmation"),
    ("change_password.png", "File > Change Password"),
    ("two_step.png", "File > Two-Step Verification"),
    ("login_code.png", "Sign-in: the two-step verification code step"),
    ("accounts.png", "Accounts (administrators only): staff accounts"),
    ("accounts_portal.png", "Accounts > Patient Portal Accounts tab"),
    ("accounts_add.png", "Add Staff Account dialog"),
    ("accounts_edit.png", "Edit Staff Account dialog"),
    ("accounts_reset_password.png", "Reset Password dialog"),
    ("accounts_mfa_setup.png", "Set Up Two-Step Verification dialog"),
    ("accounts_recovery_codes.png", "Recovery Codes dialog"),
    ("accounts_delete_refused.png", "Delete refused for an account with history"),
]

PORTAL = [
    ("login.png", "Patient portal sign-in"),
    ("login_failed.png", "Sign-in after a wrong password"),
    ("register.png", "Create a portal account"),
    ("dashboard.png", "Patient dashboard"),
    ("user_menu.png", "Account menu (Profile, Change Password, User Guide, Logout)"),
    ("prescriptions.png", "My prescriptions"),
    ("prescription_detail.png", "Prescription detail and refill request"),
    ("billing.png", "Billing with an outstanding invoice"),
    ("billing_pay.png", "Pay an invoice"),
    ("billing_history.png", "Payment history"),
    ("records.png", "Medical records"),
    ("appointments.png", "Appointments"),
    ("medications.png", "My medications"),
    ("profile.png", "Profile"),
    ("change_password.png", "Change password"),
    ("messages.png", "Secure messages"),
    ("messages_new.png", "New secure message"),
    ("help.png", "User Guide"),
    ("not_found.png", "Page not found"),
]

GROUPS = [
    # (folder, README heading, intro, entries)
    ("desktop", "Desktop application (PyQt6, clinical staff)",
     "Signed in as the demo doctor, `dr.carter`; the Accounts pages as the demo "
     "administrator, `admin`, with two-step verification turned on.", DESKTOP),
    ("portal", "Patient web portal (Flask)",
     "Signed in as the demo patients `jsmith_portal` and `mjohnson_portal`.", PORTAL),
]

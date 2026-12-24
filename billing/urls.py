from django.urls import path
from . import views
from .views.pre_billing import management_pre_billing_family, management_pre_billing_recall
from .views.pre_billing_family import (
    management_pre_billing_family_email_preview,
    management_pre_billing_family_note,
    management_pre_billing_family_resend_email,
    management_pre_billing_family_send,
)

#function as endpoints for the billing app

urlpatterns = [
    # Invoice management
    path('invoices/teacher/stats/', views.teacher_invoice_stats, name='teacher_invoice_stats'),
    path('invoices/teacher/submit-lessons/', views.submit_lessons_for_invoice, name='submit_lessons_for_invoice'),
    
    # Management endpoints for user approval system
    path('management/approved-emails/', views.approved_email_list, name='approved_email_list'),
    path('management/approved-emails/<int:pk>/', views.approved_email_delete, name='approved_email_delete'),
    path('management/registration-requests/', views.registration_request_list, name='registration_request_list'),
    path('management/registration-requests/<int:pk>/approve/', views.approve_registration_request, name='approve_registration_request'),
    path('management/registration-requests/<int:pk>/reject/', views.reject_registration_request, name='reject_registration_request'),
    path('management/users/', views.management_all_users, name='management_all_users'),
    path('management/users/<int:pk>/', views.management_delete_user, name='management_delete_user'),

    # Invitation token endpoints (public - no auth required)
    path('invite/<str:token>/validate/', views.validate_invitation_token, name='validate_invitation_token'),
    path('invite/<str:token>/setup/', views.setup_account_with_invitation, name='setup_account_with_invitation'),

    # Management endpoints for system settings
    path('management/waive-policy/', views.waive_policy_settings, name='waive_policy_settings'),
    path('students/<int:student_id>/waive-usage/', views.student_waive_usage, name='student_waive_usage'),

    # Management endpoints for invoice recipient emails
    path('management/invoice-recipients/', views.list_invoice_recipients, name='list_invoice_recipients'),
    path('management/invoice-recipients/add/', views.add_invoice_recipient, name='add_invoice_recipient'),
    path('management/invoice-recipients/<int:pk>/delete/', views.delete_invoice_recipient, name='delete_invoice_recipient'),

    # Step 2: Dual-Rate System Management Endpoints (DEPRECATED - use school endpoints)
    path('management/global-rates/', views.school_settings, name='global_rate_settings'),  # DEPRECATED: redirects to school settings
    path('management/teachers/', views.teacher_list_with_stats, name='management_teacher_list'),
    path('management/teachers/<int:pk>/', views.teacher_detail, name='management_teacher_detail'),

    # Phase 5: School Management Endpoints
    path('management/school/', views.get_current_school, name='get_current_school'),
    path('management/school/update/', views.update_school, name='update_school'),
    path('management/school/settings/', views.school_settings, name='school_settings'),

    # Student management endpoints (full CRUD)
    path('management/students/', views.management_students, name='management_students'),
    path('management/students/<int:pk>/', views.management_student_detail, name='management_student_detail'),

    # Billable contact endpoints
    path('management/students/<int:student_id>/billable-contacts/', views.add_billable_contact, name='add_billable_contact'),
    path('management/billable-contacts/<int:pk>/', views.manage_billable_contact, name='manage_billable_contact'),

    # Recurring lesson schedule endpoints
    path('management/students/<int:student_id>/schedules/', views.student_recurring_schedules, name='student_recurring_schedules'),
    path('management/students/<int:student_id>/schedules/<int:schedule_id>/', views.recurring_schedule_detail, name='recurring_schedule_detail'),
    path('management/students/<int:student_id>/pause/', views.student_pause_lessons, name='student_pause_lessons'),
    path('management/students/<int:student_id>/trial-lesson/', views.management_student_trial_lesson, name='management_student_trial_lesson'),

    # Teacher-student assignment endpoints
    path('management/students/<int:student_id>/assign-teachers/', views.assign_teachers_to_student, name='assign_teachers_to_student'),
    path('management/students/<int:student_id>/unassign-teacher/<int:teacher_id>/', views.unassign_teacher_from_student, name='unassign_teacher_from_student'),
    path('management/teachers/<int:teacher_id>/students/', views.teacher_students, name='teacher_students'),
    path('management/teachers/<int:teacher_id>/invoices/', views.management_teacher_invoices, name='management_teacher_invoices'),

    # Teacher management endpoints (update/delete only, no create)
    path('management/teachers/<int:pk>/update/', views.management_update_teacher, name='management_update_teacher'),
    path('management/teachers/<int:pk>/delete/', views.management_delete_teacher, name='management_delete_teacher'),

    # Teacher-specific endpoints
    path('teacher/students/', views.teacher_assigned_students, name='teacher_assigned_students'),

    # Monthly Invoice Batches (Teacher Workflow) - Phase 3
    path('teacher/batches/', views.teacher_monthly_batches, name='teacher_monthly_batches'),
    path('teacher/batches/<int:batch_id>/', views.batch_detail, name='batch_detail'),
    path('teacher/batches/<int:batch_id>/add-lesson/', views.batch_add_lesson, name='batch_add_lesson'),
    path('teacher/batches/<int:batch_id>/lessons/<int:item_id>/', views.batch_lesson_item, name='batch_lesson_item'),
    path('teacher/batches/<int:batch_id>/lessons/bulk/', views.batch_lesson_items_bulk, name='batch_lesson_items_bulk'),
    path('teacher/batches/<int:batch_id>/submit/', views.batch_submit, name='batch_submit'),
    path('teacher/batches/<int:batch_id>/paystub/', views.download_paystub, name='download_paystub'),
    path('teacher/batches/<int:batch_id>/adjustment/<int:item_id>/', views.teacher_batch_adjustment_item, name='teacher_batch_adjustment_item'),

    # Management Batch Approval (Phase 7)
    path('management/batches/pending/', views.management_pending_batches, name='management_pending_batches'),
    path('management/batches/approved/', views.management_approved_batches, name='management_approved_batches'),
    path('management/batches/rejected/', views.management_rejected_batches, name='management_rejected_batches'),
    # Phase 22: Month-End Adjustments
    # NOTE: month-end-queue/ MUST appear before <int:batch_id>/ — Django URL resolver
    # would try to coerce "month-end-queue" to int and raise ValueError otherwise (Pitfall 5).
    path('management/batches/month-end-queue/', views.management_month_end_queue, name='management_month_end_queue'),
    path('management/batches/<int:batch_id>/', views.management_batch_detail, name='management_batch_detail'),
    path('management/batches/<int:batch_id>/lessons/<int:item_id>/', views.management_edit_lesson_notes, name='management_edit_lesson_notes'),
    path('management/batches/<int:batch_id>/lessons/bulk/', views.management_batch_lesson_items_bulk, name='management_batch_lesson_items_bulk'),
    path('management/batches/<int:batch_id>/approve/', views.management_approve_batch, name='management_approve_batch'),
    path('management/batches/<int:batch_id>/reject/', views.management_reject_batch, name='management_reject_batch'),
    path('management/batches/<int:batch_id>/rejection-snapshots/', views.management_batch_rejection_snapshots, name='management_batch_rejection_snapshots'),
    path('management/batches/<int:batch_id>/delete/', views.management_delete_rejected_batch, name='management_delete_rejected_batch'),
    path('management/batches/archive-month/', views.management_archive_month, name='management_archive_month'),
    path('management/batches/archived/', views.management_archived_batches, name='management_archived_batches'),
    path('management/batches/<int:batch_id>/unarchive/', views.management_unarchive_batch, name='management_unarchive_batch'),
    path('management/batches/<int:batch_id>/generate-teacher-invoice/', views.management_generate_teacher_invoice, name='management_generate_teacher_invoice'),

    # HELM-03: Helcim payment webhook — no 'helcim' in path per D-10 to prevent URL enumeration of payment processor
    path('payment-callback/', views.payment_callback, name='payment_callback'),

    # Phase 19: Pre-Billing Invoice endpoints
    # CRITICAL: send-all/ MUST appear before <int:invoice_id>/ routes — Django URL resolver
    # would try to coerce "send-all" to int and raise ValueError otherwise.
    path('management/pre-billing/generate/', views.management_pre_billing_generate, name='management_pre_billing_generate'),
    path('management/pre-billing/send-all/', views.management_pre_billing_send_all, name='management_pre_billing_send_all'),
    # Send runs (batch-queue wave): latest/ before <int:run_id>/ — same URL-resolver
    # ordering constraint as send-all/ above.
    path('management/send-runs/latest/', views.management_send_run_latest, name='management_send_run_latest'),
    path('management/send-runs/<int:run_id>/', views.management_send_run_detail, name='management_send_run_detail'),
    path('management/send-runs/<int:run_id>/cancel/', views.management_send_run_cancel, name='management_send_run_cancel'),
    path('management/pre-billing/', views.management_pre_billing_list, name='management_pre_billing_list'),
    path('management/pre-billing/<int:invoice_id>/', views.management_pre_billing_detail, name='management_pre_billing_detail'),
    # MAP-401: the family page. The contact email is never part of a URL.
    path('management/pre-billing/<int:invoice_id>/family/', management_pre_billing_family, name='management_pre_billing_family'),
    # MAP-402: the family's note and its one email.
    path('management/pre-billing/<int:invoice_id>/family/note/', management_pre_billing_family_note, name='management_pre_billing_family_note'),
    path('management/pre-billing/<int:invoice_id>/family/email-preview/', management_pre_billing_family_email_preview, name='management_pre_billing_family_email_preview'),
    path('management/pre-billing/<int:invoice_id>/family/send/', management_pre_billing_family_send, name='management_pre_billing_family_send'),
    path('management/pre-billing/<int:invoice_id>/family/resend-email/', management_pre_billing_family_resend_email, name='management_pre_billing_family_resend_email'),
    path('management/pre-billing/<int:invoice_id>/send/', views.management_pre_billing_send, name='management_pre_billing_send'),
    path('management/pre-billing/<int:invoice_id>/remove-lesson/', views.management_pre_billing_remove_lesson, name='management_pre_billing_remove_lesson'),
    path('management/pre-billing/<int:invoice_id>/resend-email/', views.management_pre_billing_resend_email, name='management_pre_billing_resend_email'),
    path('management/pre-billing/<int:invoice_id>/recall/', management_pre_billing_recall, name='management_pre_billing_recall'),
    path('management/pre-billing/<int:invoice_id>/skip-date/', views.management_pre_billing_skip_date, name='management_pre_billing_skip_date'),
    path('management/pre-billing/<int:invoice_id>/restore-date/', views.management_pre_billing_restore_date, name='management_pre_billing_restore_date'),

    # MAP-401: Add lesson and Change length on the family page.
    # one-off/ MUST appear before <int:item_id>/ (same resolver rule as send-all/).
    path('management/batch-items/one-off/', views.management.management_batch_item_one_off, name='management_batch_item_one_off'),
    path('management/batch-items/<int:item_id>/', views.management.management_batch_item_length, name='management_batch_item_length'),

    # Phase 21: Billing Dashboard (DASH-01 through DASH-04)
    path('management/dashboard/batches/', views.management_dashboard_batches, name='management_dashboard_batches'),
    path('management/dashboard/period/', views.management.management_dashboard_period, name='management_dashboard_period'),
    path('management/dashboard/<int:batch_id>/', views.management_dashboard_data, name='management_dashboard_data'),
    path('management/invoices/<int:pk>/', views.management_patch_invoice, name='management_patch_invoice'),
    path('management/expenses/<int:batch_id>/', views.management_upsert_expenses, name='management_upsert_expenses'),
    path('management/expense-items/<int:batch_id>/', views.management_expense_items, name='management_expense_items'),
    path('management/expense-items/delete/<int:item_id>/', views.management_expense_item_delete, name='management_expense_item_delete'),
]
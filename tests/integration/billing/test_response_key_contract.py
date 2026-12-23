"""
MAP-260: response keys the strict frontend schemas rely on.

- A name derived from a nullable FK is always present, as null when the FK is empty.
- School settings no longer expose the deprecated invoice_recipient_email.
- Deleting an approved email returns an empty 204.

MAP-253: a lesson row emits exactly the listed keys; a new Lesson column
does not reach the wire without a deliberate contract change.

MAP-284: the trial-lesson route emits the batch-item keys plus batch_id and
batch_status; the frontend parity fixture is captured from this shape.
MAP-299: GET is a list of such rows.
"""
from decimal import Decimal

import pytest
from django.urls import reverse
from rest_framework import status

from billing.models import (
    ApprovedEmail,
    BillableContact,
    Invoice,
    InvoiceRecipientEmail,
    SchoolSettings,
    UserRegistrationRequest,
)

INVOICE_NAME_KEYS = ('created_by_name', 'approved_by_name')
LESSON_KEYS = {
    'id', 'teacher', 'teacher_name', 'student', 'student_name', 'school', 'school_name',
    'lesson_type', 'is_trial', 'teacher_rate', 'student_rate', 'scheduled_date',
    'completed_date', 'duration', 'status', 'cancellation_reason', 'teacher_notes',
    'student_notes', 'recurring_schedule', 'created_at', 'updated_at', 'total_cost',
    'student_cost', 'is_first_lesson',
}
TRIAL_LESSON_KEYS = {
    'id', 'student', 'student_name', 'scheduled_date', 'start_time', 'duration',
    'billing_excluded',  # MAP-400: locked by management, never null
    'price_override',  # MAP-401: null unless management set a price
    'schedule_duration',  # MAP-313: null here, a trial is never schedule-sourced
    'original_scheduled_date', 'original_start_time',  # MAP-263: null until moved
    'lesson_type', 'teacher_rate', 'student_rate', 'status', 'cancellation_reason',
    'teacher_notes', 'admin_notes', 'is_one_off', 'teacher_payment', 'student_charge',
    'created_at', 'batch_id', 'batch_status', 'teacher', 'teacher_name', 'auto_detected',
}


def _teacher_invoice(teacher, **kwargs):
    return Invoice.objects.create(
        invoice_type='teacher_payment',
        teacher=teacher,
        school=teacher.school,
        status='pending',
        payment_balance=Decimal('0.00'),
        **kwargs,
    )


def _by_id(rows, pk):
    return next(row for row in rows if row['id'] == pk)


@pytest.mark.django_db
def test_invoice_null_fks_emit_null_name_keys(api_client, management_user, teacher_user):
    empty = _teacher_invoice(teacher_user)
    filled = _teacher_invoice(
        teacher_user, created_by=management_user, approved_by=management_user,
    )
    api_client.force_authenticate(management_user)

    response = api_client.get(reverse('management_teacher_detail', args=[teacher_user.id]))

    assert response.status_code == status.HTTP_200_OK
    rows = response.data['recent_invoices']
    empty_row, filled_row = _by_id(rows, empty.id), _by_id(rows, filled.id)
    for key in INVOICE_NAME_KEYS:
        assert empty_row[key] is None
        assert filled_row[key] == management_user.get_full_name()
    # A teacher-payment invoice has no student: the key is present, as null.
    assert empty_row['student_name'] is None
    assert empty_row['teacher_name'] == teacher_user.get_full_name()


@pytest.mark.django_db
def test_unreviewed_registration_request_has_null_reviewed_by_name(
    api_client, management_user, school,
):
    pending = UserRegistrationRequest.objects.create(
        email='pending@example.org', user_type='teacher', school=school,
    )
    reviewed = UserRegistrationRequest.objects.create(
        email='reviewed@example.org', user_type='teacher', school=school,
        status='approved', reviewed_by=management_user,
    )
    api_client.force_authenticate(management_user)

    response = api_client.get(reverse('registration_request_list'))

    assert response.status_code == status.HTTP_200_OK
    assert _by_id(response.data, pending.id)['reviewed_by_name'] is None
    assert _by_id(response.data, reviewed.id)['reviewed_by_name'] == management_user.get_full_name()


@pytest.mark.django_db
def test_invoice_recipient_without_creator_has_null_created_by_name(
    api_client, management_user, school,
):
    orphan = InvoiceRecipientEmail.objects.create(school=school, email='orphan@example.org')
    owned = InvoiceRecipientEmail.objects.create(
        school=school, email='owned@example.org', created_by=management_user,
    )
    api_client.force_authenticate(management_user)

    response = api_client.get(reverse('list_invoice_recipients'))

    assert response.status_code == status.HTTP_200_OK
    assert _by_id(response.data, orphan.id)['created_by_name'] is None
    assert _by_id(response.data, owned.id)['created_by_name'] == management_user.get_full_name()


@pytest.mark.django_db
def test_school_settings_never_updated_has_null_updated_by_name(
    api_client, management_user, school_settings,
):
    SchoolSettings.objects.filter(pk=school_settings.pk).update(updated_by=None)
    api_client.force_authenticate(management_user)

    response = api_client.get(reverse('school_settings'))

    assert response.status_code == status.HTTP_200_OK
    assert response.data['updated_by_name'] is None


@pytest.mark.django_db
def test_school_settings_omit_invoice_recipient_email(api_client, management_user, school_settings):
    api_client.force_authenticate(management_user)
    url = reverse('school_settings')

    get_response = api_client.get(url)
    patch_response = api_client.patch(
        url, {'invoice_reply_to_email': 'office@example.org'}, format='json',
    )

    assert get_response.status_code == status.HTTP_200_OK
    assert 'invoice_recipient_email' not in get_response.data
    assert patch_response.status_code == status.HTTP_200_OK
    assert 'invoice_recipient_email' not in patch_response.data


@pytest.mark.django_db
def test_approved_email_delete_returns_empty_204(api_client, management_user):
    approved = ApprovedEmail.objects.create(
        email='invitee@example.org', user_type='teacher', approved_by=management_user,
    )
    api_client.force_authenticate(management_user)

    response = api_client.delete(reverse('approved_email_delete', args=[approved.id]))

    assert response.status_code == status.HTTP_204_NO_CONTENT
    # The test client strips 204 bodies, so assert on what the view returned.
    assert response.data is None
    assert not ApprovedEmail.objects.filter(pk=approved.pk).exists()


@pytest.mark.django_db
def test_teacher_detail_recent_lessons_emit_exactly_the_lesson_keys(
    api_client, management_user, teacher_user, student_user,
):
    api_client.force_authenticate(management_user)

    response = api_client.get(reverse('management_teacher_detail', args=[teacher_user.id]))

    assert response.status_code == status.HTTP_200_OK
    rows = response.data['recent_lessons']
    assert rows
    for row in rows:
        assert set(row) == LESSON_KEYS


@pytest.mark.django_db
def test_trial_lesson_emits_batch_item_keys_plus_batch_fields(
    api_client, management_user, teacher_user, school, school_settings
):
    from datetime import date
    from django.contrib.auth import get_user_model
    student = get_user_model().objects.create_user(
        email='trial.keys@test.com', password='x', user_type='student',
        first_name='Trial', last_name='Keys', school=school, is_approved=True,
    )
    student.assigned_teachers.add(teacher_user)
    today = date.today()
    month = today.month % 12 + 1
    year = today.year + (1 if month == 1 else 0)
    api_client.force_authenticate(management_user)
    url = reverse('management_student_trial_lesson', args=[student.id])

    created = api_client.post(url, {
        'teacher': teacher_user.id, 'date': date(year, month, 3).isoformat(),
        'start_time': '16:00:00', 'duration': '1.00',
    }, format='json')
    fetched = api_client.get(url)

    assert created.status_code == status.HTTP_201_CREATED, created.content
    assert fetched.status_code == status.HTTP_200_OK
    assert set(created.data.keys()) == TRIAL_LESSON_KEYS
    assert isinstance(fetched.data, list) and len(fetched.data) == 1
    row = fetched.data[0]
    assert set(row.keys()) == TRIAL_LESSON_KEYS
    assert row['batch_status'] == 'draft'
    assert isinstance(row['batch_id'], int)
    assert row['teacher'] == teacher_user.id
    assert row['teacher_name'] == teacher_user.get_full_name()
    assert row['auto_detected'] is False

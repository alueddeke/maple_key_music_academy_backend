"""
MAP-440: the teacher's update route for a Monthly Invoice writes none of the
record's fixed fields.

PUT teacher/batches/<id>/ answers as before (200 with the record) and the
stored month keeps its status, teacher, period, review and payment fields.
A month changes status through Submit and Invoice Review only.
"""
from datetime import date
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from billing.models import Invoice, MonthlyInvoiceBatch

User = get_user_model()

# The record as the frontend's strict schema reads it (batch.schema.ts).
BATCH_KEYS = {
    'id', 'batch_number', 'teacher', 'teacher_name', 'month', 'year', 'status',
    'submitted_at', 'reviewed_by', 'reviewed_at', 'rejection_reason',
    'invoice', 'invoice_detail', 'payment_method', 'payment_method_display',
    'payment_date', 'lesson_items', 'total_teacher_payment',
    'total_student_charges', 'lesson_count', 'paystub_url', 'archived_at',
    'created_at', 'updated_at',
}

STATUS_VALUES = [value for value, _label in MonthlyInvoiceBatch.BATCH_STATUS]
PAYMENT_AND_REVIEW_FIELDS = (
    'rejection_reason', 'payment_method', 'payment_date', 'archived_at',
    'submitted_at', 'reviewed_by', 'reviewed_at', 'invoice', 'batch_number',
)


@pytest.fixture
def teacher_client(api_client, teacher_user):
    api_client.force_authenticate(user=teacher_user)
    return api_client


@pytest.fixture
def draft_month(teacher_user, school):
    return MonthlyInvoiceBatch.objects.create(
        teacher=teacher_user, school=school, month=3, year=2027, status='draft',
    )


def _put(client, batch, body):
    return client.put(reverse('batch_detail', kwargs={'batch_id': batch.id}), body, format='json')


def _stored(batch):
    """Every stored column of the month, read from the database. `updated_at`
    is left out: the route saves the row as before, and each save moves it."""
    row = MonthlyInvoiceBatch.objects.filter(pk=batch.pk).values().get()
    del row['updated_at']
    return row


@pytest.mark.django_db
@pytest.mark.parametrize('value', STATUS_VALUES)
def test_teacher_cannot_change_the_status_of_their_month(teacher_client, draft_month, value):
    before = _stored(draft_month)

    response = _put(teacher_client, draft_month, {'status': value})

    assert response.status_code == status.HTTP_200_OK
    assert response.data['status'] == 'draft'
    draft_month.refresh_from_db()
    assert draft_month.status == 'draft'
    assert draft_month.submitted_at is None
    assert draft_month.reviewed_at is None
    assert _stored(draft_month) == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    'fields',
    [('teacher',), ('month',), ('year',), ('teacher', 'month', 'year')],
    ids=['teacher', 'month', 'year', 'all_three'],
)
def test_teacher_cannot_move_or_redate_their_month(
    teacher_client, draft_month, teacher_user, school, fields
):
    other_teacher = User.objects.create_user(
        email='other.teacher@test.com', password='testpass123', user_type='teacher',
        first_name='Other', last_name='Teacher', school=school, is_approved=True,
    )
    wanted = {
        'teacher': other_teacher.id,
        'month': draft_month.month % 12 + 1,
        'year': draft_month.year + 1,
    }
    before = _stored(draft_month)

    response = _put(teacher_client, draft_month, {name: wanted[name] for name in fields})

    assert response.status_code == status.HTTP_200_OK
    assert response.data['teacher'] == teacher_user.id
    assert response.data['month'] == before['month']
    assert response.data['year'] == before['year']
    assert _stored(draft_month) == before
    assert not MonthlyInvoiceBatch.objects.filter(teacher=other_teacher).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    'fields',
    [(name,) for name in PAYMENT_AND_REVIEW_FIELDS] + [PAYMENT_AND_REVIEW_FIELDS],
    ids=[*PAYMENT_AND_REVIEW_FIELDS, 'all_together'],
)
def test_teacher_cannot_set_payment_or_review_fields(
    teacher_client, draft_month, teacher_user, management_user, fields
):
    teacher_invoice = Invoice.objects.create(
        invoice_type='teacher_payment', teacher=teacher_user, school=teacher_user.school,
        status='pending', payment_balance=Decimal('0.00'),
    )
    now = timezone.now().isoformat()
    wanted = {
        'rejection_reason': 'Written by the teacher',
        'payment_method': MonthlyInvoiceBatch.PAYMENT_METHODS[0][0],
        'payment_date': date(draft_month.year, draft_month.month, 1).isoformat(),
        'archived_at': now,
        'submitted_at': now,
        'reviewed_by': management_user.id,
        'reviewed_at': now,
        'invoice': teacher_invoice.id,
        'batch_number': 'BATCH-WRITTEN-BY-TEACHER',
    }
    before = _stored(draft_month)

    response = _put(teacher_client, draft_month, {name: wanted[name] for name in fields})

    assert response.status_code == status.HTTP_200_OK
    # The answer shows the stored record (empty on a draft), not the body.
    for name in fields:
        assert response.data[name] == before[MonthlyInvoiceBatch._meta.get_field(name).attname]
    assert _stored(draft_month) == before


@pytest.mark.django_db
def test_put_and_get_keep_the_record_keys(teacher_client, teacher_user, school):
    method, label = MonthlyInvoiceBatch.PAYMENT_METHODS[0]
    month = MonthlyInvoiceBatch.objects.create(
        teacher=teacher_user, school=school, month=3, year=2027, status='draft',
        payment_method=method,
    )
    url = reverse('batch_detail', kwargs={'batch_id': month.id})

    read = teacher_client.get(url)
    written = teacher_client.put(url, {'rejection_reason': 'Written by the teacher'}, format='json')

    for response in (read, written):
        assert response.status_code == status.HTTP_200_OK
        assert set(response.data) == BATCH_KEYS
        # The payment method keeps its display twin.
        assert response.data['payment_method'] == method
        assert response.data['payment_method_display'] == label

"""
MAP-391 — Recall a sent, unpaid invoice back to draft (Requirements 1-5).

Helcim is replaced by an in-memory fake at both import sites (the send
service and the view), so each test asserts which calls our code made and
what the database holds afterwards. The email service is mocked.
"""
import uuid
from datetime import date, datetime, time, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APIClient

from billing.models import (
    BatchLessonItem,
    BillableContact,
    HelcimWebhookEvent,
    Lesson,
    MonthlyInvoiceBatch,
    PreBillingInvoice,
    StudentCreditAccount,
)
from billing.services import lesson_rows
from billing.services.helcim_client import HelcimAPIError
from billing.services.webhook_processing import process_webhook_event

User = get_user_model()

pytestmark = pytest.mark.django_db

PERIOD_START = date(2027, 2, 1)
LESSON_DATES = (date(2027, 2, 7), date(2027, 2, 14))
REFUSED_ERROR = 'Only a sent, unpaid invoice can be recalled.'

RECALL_CLEARED = {
    'helcim_invoice_id': '',
    'helcim_invoice_number': '',
    'payment_token': '',
    'issued_items': None,
    'issued_excluded_lessons': None,
    'issued_balance_owing': None,
    'status': 'draft',
    'send_outcome': 'none',
    'send_attempt_id': None,
    'cancel_outcome': 'done',
    'email_sent': False,
}


class FakeHelcim:
    """Records every call; invoices live in a dict keyed by invoiceNumber."""

    def __init__(self):
        self.calls = []
        self.invoices = {}
        self.cancel_error = None
        self.on_cancel = None

    def __call__(self, school=None):
        return self

    def create_customer(self, contact_name):
        self.calls.append(('create_customer', contact_name))
        return {'id': 4242}

    def create_invoice(self, currency, line_items, customer_id=None, discount=None,
                       invoice_number=None):
        self.calls.append(('create_invoice', invoice_number))
        helcim_id = str(len(self.invoices) + 1000)
        self.invoices[invoice_number] = {
            'invoiceId': helcim_id, 'invoiceNumber': invoice_number,
            'token': f'tok-{helcim_id}', 'status': 'DUE',
        }
        return self.invoices[invoice_number]

    def get_invoice_by_number(self, invoice_number):
        self.calls.append(('get_invoice_by_number', invoice_number))
        return self.invoices.get(invoice_number)

    def cancel_invoice(self, invoice_id, currency='CAD', line_items=None):
        self.calls.append(('cancel_invoice', invoice_id, line_items))
        if self.on_cancel is not None:
            self.on_cancel()
        if self.cancel_error is not None:
            raise self.cancel_error
        for invoice in self.invoices.values():
            if invoice['invoiceId'] == invoice_id:
                invoice['status'] = 'CANCELLED'
        return {}

    def names(self):
        return [call[0] for call in self.calls]


@pytest.fixture
def helcim():
    fake = FakeHelcim()
    with patch('billing.services.invoice_sending.HelcimClient', fake), \
            patch('billing.views.pre_billing.HelcimClient', fake), \
            patch('billing.services.invoice_sending.PreBillingEmailService.send_payment_request',
                  return_value=(True, '')):
        yield fake


@pytest.fixture
def client(management_user):
    api = APIClient()
    api.force_authenticate(user=management_user)
    return api


def _student(school, email='recall_student@recall.test'):
    student = User.objects.create_user(
        email=email, password='testpass123', user_type='student',
        first_name='Recall', last_name='Student', school=school,
        is_approved=True, student_billing_enabled=True,
    )
    BillableContact.objects.create(
        student=student, school=school, is_primary=True,
        first_name='Recall', last_name='Parent', email=f'parent.{email}',
        phone='555-0300', street_address='1 Test St', city='Toronto',
        province='ON', postal_code='M5H 2N2',
    )
    return student


def _row(student, teacher, school, lesson_date, duration=Decimal('1.00')):
    batch, _ = MonthlyInvoiceBatch.objects.get_or_create(
        teacher=teacher, school=school, month=lesson_date.month, year=lesson_date.year,
    )
    return BatchLessonItem.objects.create(
        batch=batch, student=student, scheduled_date=lesson_date, start_time=time(15, 0),
        duration=duration, lesson_type='online', teacher_rate=Decimal('45.00'),
        student_rate=Decimal('60.00'), status='completed', is_one_off=True,
    )


def _url(name, invoice):
    return reverse(name, kwargs={'invoice_id': invoice.pk})


def _send(client, invoice):
    response = client.post(_url('management_pre_billing_send', invoice), {}, format='json')
    assert response.status_code == 200, response.data
    invoice.refresh_from_db()
    return invoice


def _recall(client, invoice):
    return client.post(_url('management_pre_billing_recall', invoice), {}, format='json')


def _billable(invoice):
    return list(lesson_rows.billable_rows(
        invoice.student, invoice.school, PERIOD_START.year, PERIOD_START.month,
    ))


def _row_price(rows):
    return sum((lesson_rows.row_price(row) for row in rows), Decimal('0.00'))


@pytest.fixture
def sent(school, teacher_user, client, helcim):
    """A student on Student Billing with two lessons, sent through the real send."""
    student = _student(school)
    rows = [_row(student, teacher_user, school, d) for d in LESSON_DATES]
    invoice, _ = lesson_rows.refresh_draft(student, school, PERIOD_START)
    return _send(client, invoice), rows


def _snapshot(invoice):
    invoice.refresh_from_db()
    return {
        field.attname: getattr(invoice, field.attname)
        for field in PreBillingInvoice._meta.concrete_fields
        if field.attname != 'updated_at'
    }


def _rows_state(rows):
    return [
        BatchLessonItem.objects.filter(pk=row.pk).values().get() for row in rows
    ]


def _payment(number, amount, tx_id=None):
    event = HelcimWebhookEvent.objects.create(
        helcim_transaction_id=tx_id or uuid.uuid4().hex[:12],
        raw_payload={'type': 'cardTransaction'},
        invoice_id=number, amount=amount,
        transaction_status='APPROVED', transaction_type='purchase',
    )
    return process_webhook_event(event)


def _wallet(student, school):
    return StudentCreditAccount.objects.filter(
        student=student, school=school,
    ).values_list('balance', flat=True).first() or Decimal('0.00')


# ---------------------------------------------------------------------------
# Requirements 2 and 3
# ---------------------------------------------------------------------------

def test_recall_cancels_at_helcim_then_returns_invoice_to_draft(client, helcim, sent):
    invoice, rows = sent
    before = _snapshot(invoice)
    rows_before = _rows_state(rows)
    assert before['issued_excluded_lessons'] is not None
    assert before['issued_balance_owing'] is not None
    helcim.calls.clear()

    response = _recall(client, invoice)

    assert response.status_code == 200, response.data
    # Cancelled by id only, and nothing else asked of Helcim.
    assert helcim.calls == [('cancel_invoice', before['helcim_invoice_id'], None)]
    after = _snapshot(invoice)
    for field, value in RECALL_CLEARED.items():
        assert after[field] == value, field
    assert after['previous_helcim_invoice_id'] == before['helcim_invoice_id']
    assert after['previous_helcim_invoice_number'] == before['helcim_invoice_number']
    assert after['revision'] == before['revision'] + 1
    assert _rows_state(rows) == rows_before

    # A draft like any other: the lines are the rows, and the list amount,
    # the detail amount and the stored amount agree.
    assert response.data['status'] == 'draft'
    assert 'warning' not in response.data
    billable = _billable(invoice)
    assert [line['id'] for line in response.data['lessons']] == [row.pk for row in billable]
    assert Decimal(response.data['amount']) == after['amount'] == _row_price(billable)
    detail = client.get(_url('management_pre_billing_detail', invoice)).data
    assert detail == response.data
    listed = client.get(
        reverse('management_pre_billing_list'),
        {'year': PERIOD_START.year, 'month': PERIOD_START.month},
    ).data
    listed = listed['results'] if isinstance(listed, dict) else listed
    assert [i['amount'] for i in listed if i['id'] == invoice.pk] == [detail['amount']]


def test_recall_of_an_invoice_made_from_lesson_records(
    client, helcim, school, teacher_user,
):
    """An old invoice made from Lesson records keeps its lessons and amount."""
    student = _student(school)
    lesson = Lesson.objects.create(
        teacher=teacher_user, student=student, school=school, lesson_type='online',
        teacher_rate=Decimal('45.00'), student_rate=Decimal('60.00'),
        scheduled_date=datetime(2027, 2, 7, 15, tzinfo=dt_timezone.utc), duration=1.0,
        status='confirmed',
    )
    invoice = PreBillingInvoice.objects.create(
        student=student, school=school, status='sent', amount=Decimal('60.00'),
        period_start=PERIOD_START, period_end=date(2027, 2, 28),
        helcim_invoice_id='777', helcim_invoice_number='MK-OLD-1',
        payment_token='tok-old', send_outcome='sent', email_sent=True,
        issued_items=[{'id': lesson.pk}],
    )
    invoice.lessons.add(lesson)

    response = _recall(client, invoice)

    assert response.status_code == 200, response.data
    assert helcim.calls == [('cancel_invoice', '777', None)]
    invoice.refresh_from_db()
    assert invoice.status == 'draft'
    assert invoice.amount == Decimal('60.00')
    assert list(invoice.lessons.all()) == [lesson]
    assert [line['id'] for line in response.data['lessons']] == [lesson.pk]


@pytest.mark.parametrize('error', [
    HelcimAPIError('Helcim cancel_invoice failed', status_code=400),
    HelcimAPIError('Helcim cancel_invoice timeout', status_code=None),
], ids=['refused', 'timeout'])
def test_recall_helcim_failure_changes_nothing(client, helcim, sent, error):
    invoice, rows = sent
    before = _snapshot(invoice)
    rows_before = _rows_state(rows)
    helcim.cancel_error = error

    response = _recall(client, invoice)

    assert response.status_code == 502
    assert set(response.data) == {'error'}
    assert _snapshot(invoice) == before
    assert _rows_state(rows) == rows_before


# ---------------------------------------------------------------------------
# Requirement 4
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('invoice_status', ['paid', 'draft', 'sending'])
def test_recall_refused_for_paid_draft_and_sending_before_any_helcim_call(
    client, helcim, sent, invoice_status,
):
    invoice, _ = sent
    PreBillingInvoice.objects.filter(pk=invoice.pk).update(status=invoice_status)
    before = _snapshot(invoice)
    helcim.calls.clear()

    response = _recall(client, invoice)

    assert response.status_code == 400
    assert response.data == {'error': REFUSED_ERROR}
    assert helcim.calls == []
    assert _snapshot(invoice) == before


@pytest.mark.parametrize('cancel_outcome', ['pending', 'failed'])
def test_recall_refused_while_an_earlier_invoice_is_not_cancelled(
    client, helcim, sent, cancel_outcome,
):
    """Owner decision 2: an adjusted invoice whose earlier one may still be payable."""
    invoice, _ = sent
    PreBillingInvoice.objects.filter(pk=invoice.pk).update(
        status='adjusted', cancel_outcome=cancel_outcome,
        previous_helcim_invoice_number='MK-EARLIER',
    )
    before = _snapshot(invoice)
    helcim.calls.clear()

    response = _recall(client, invoice)

    assert response.status_code == 400
    assert set(response.data) == {'error'}
    assert helcim.calls == []
    assert _snapshot(invoice) == before


def test_recall_adjusted_invoice_whose_earlier_invoice_is_cancelled(client, helcim, sent):
    invoice, _ = sent
    PreBillingInvoice.objects.filter(pk=invoice.pk).update(
        status='adjusted', cancel_outcome='done', revision=1,
    )

    response = _recall(client, invoice)

    assert response.status_code == 200, response.data
    invoice.refresh_from_db()
    assert (invoice.status, invoice.revision) == ('draft', 2)


# ---------------------------------------------------------------------------
# Resend after recall
# ---------------------------------------------------------------------------

def test_recalled_invoice_resend_creates_new_helcim_number_and_does_not_adopt_the_old_one(
    client, helcim, sent,
):
    invoice, _ = sent
    old_number = invoice.helcim_invoice_number
    assert _recall(client, invoice).status_code == 200
    helcim.calls.clear()

    invoice = _send(client, invoice)

    assert 'get_invoice_by_number' not in helcim.names()
    assert helcim.names().count('create_invoice') == 1
    assert invoice.status == 'sent'
    assert invoice.helcim_invoice_number not in ('', old_number)
    assert helcim.invoices[old_number]['status'] == 'CANCELLED'
    assert helcim.invoices[invoice.helcim_invoice_number]['status'] == 'DUE'
    assert invoice.previous_helcim_invoice_number == old_number


# ---------------------------------------------------------------------------
# Requirement 5
# ---------------------------------------------------------------------------

def test_payment_on_recalled_number_is_flagged_not_credited(client, helcim, sent, school):
    invoice, _ = sent
    old_number, amount = invoice.helcim_invoice_number, invoice.amount
    assert _recall(client, invoice).status_code == 200

    event = _payment(old_number, amount)

    assert event.processing_status == 'needs_attention'
    assert _wallet(invoice.student, school) == Decimal('0.00')
    invoice.refresh_from_db()
    assert invoice.status == 'draft'


def test_recall_twice(client, helcim, sent, school):
    invoice, _ = sent
    first_number, amount = invoice.helcim_invoice_number, invoice.amount
    assert _recall(client, invoice).status_code == 200
    invoice = _send(client, invoice)
    second_number = invoice.helcim_invoice_number

    response = _recall(client, invoice)

    assert response.status_code == 200, response.data
    invoice.refresh_from_db()
    assert invoice.revision == 2
    assert invoice.previous_helcim_invoice_number == second_number
    for number in (first_number, second_number):
        assert helcim.invoices[number]['status'] == 'CANCELLED'
        assert _payment(number, amount).processing_status == 'needs_attention'
    assert _wallet(invoice.student, school) == Decimal('0.00')


def test_recall_partly_paid_invoice_sets_warning_and_does_not_ask_twice(
    client, helcim, sent, school,
):
    invoice, rows = sent
    part = Decimal('20.00')
    assert _payment(invoice.helcim_invoice_number, part).processing_status == 'credited_partial'

    response = _recall(client, invoice)

    assert response.status_code == 200, response.data
    assert invoice.helcim_invoice_number in response.data['warning']
    # The part paid is in the wallet and comes off the corrected invoice.
    assert _wallet(invoice.student, school) == part
    full = _row_price(_billable(invoice))
    assert Decimal(response.data['amount']) == full - part
    invoice = _send(client, invoice)
    assert invoice.amount == full - part


def test_recall_after_payment_landed_between_cancel_and_write(client, helcim, sent, school):
    """Owner decision 3: a payment credited during the cancel is never turned into a draft."""
    invoice, _ = sent
    number, amount = invoice.helcim_invoice_number, invoice.amount
    helcim.on_cancel = lambda: _payment(number, amount)

    response = _recall(client, invoice)

    assert response.status_code == 409
    assert set(response.data) == {'error'}
    invoice.refresh_from_db()
    assert invoice.status == 'paid'
    assert invoice.helcim_invoice_number == number
    assert invoice.revision == 0
    assert _wallet(invoice.student, school) == amount


# ---------------------------------------------------------------------------
# School scoping
# ---------------------------------------------------------------------------

def test_recall_school_scoped(helcim, sent, second_school):
    invoice, _ = sent
    before = _snapshot(invoice)
    other = User.objects.create_user(
        email='mgr@second.test', password='testpass123', user_type='management',
        school=second_school, is_approved=True,
    )
    api = APIClient()
    api.force_authenticate(user=other)
    helcim.calls.clear()

    response = _recall(api, invoice)

    assert response.status_code == 404
    assert set(response.data) == {'error'}
    assert helcim.calls == []
    assert _snapshot(invoice) == before

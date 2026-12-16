"""
MAP-399, MAP-400, MAP-391 — seed_family_test (stages ``switch``, ``drafts`` and
``sent``, flag ``--pay``) and its teardown.

The seed is the owner's one-command setup for every billing-redesign ticket,
so it must give the same family on every run and be fully removable.
"""
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command

from django.core.management.base import CommandError
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from billing.models import (
    BatchLessonItem,
    BillableContact,
    CreditTransaction,
    HelcimWebhookEvent,
    Lesson,
    MonthlyInvoiceBatch,
    PreBillingInvoice,
    RecurringLessonsSchedule,
    School,
    SchoolSettings,
    User,
)

pytestmark = pytest.mark.django_db

TEST_DOMAIN = '@maplekeytest.com'
COUNTED_MODELS = (
    School, SchoolSettings, User, BillableContact,
    RecurringLessonsSchedule, Lesson, PreBillingInvoice,
    MonthlyInvoiceBatch, BatchLessonItem, CreditTransaction,
)


def _seed(*args, stage='switch'):
    out = StringIO()
    call_command('seed_family_test', f'--stage={stage}', *args, stdout=out)
    return out.getvalue()


def _counts():
    return {model.__name__: model.objects.count() for model in COUNTED_MODELS}


def test_seed_family_switch_stage_is_idempotent():
    _seed()
    first = _counts()
    _seed()

    assert _counts() == first
    students = User.objects.filter(user_type='student', email__endswith=TEST_DOMAIN)
    assert students.count() == 3
    assert not students.filter(student_billing_enabled=True).exists()
    assert first['PreBillingInvoice'] == 0
    # Each student is ready to be switched on: a primary contact and a schedule.
    for student in students:
        assert student.billable_contacts.filter(is_primary=True).count() == 1
        assert student.student_schedules.filter(is_active=True).count() == 1


def test_seed_family_resets_a_switched_on_family_and_keeps_test_domain():
    _seed()
    User.objects.filter(user_type='student').update(student_billing_enabled=True)

    output = _seed('--contact-email=Owner.Inbox@example.com')

    assert not User.objects.filter(student_billing_enabled=True).exists()
    assert not User.objects.exclude(email__endswith=TEST_DOMAIN).exists()
    # Only the shared parent takes the owner's address; siblings share it.
    owner_contacts = BillableContact.objects.filter(email='owner.inbox@example.com')
    assert owner_contacts.count() == 2
    assert 'e2e.manager@maplekeytest.com' in output
    assert 'stage: switch' in output


LESSON_PRICE = Decimal('75.00')


def _draft(first_name):
    """The student's draft as the management page shows it."""
    client = APIClient()
    client.force_authenticate(User.objects.get(user_type='management'))
    invoice = PreBillingInvoice.objects.get(student__first_name=first_name, status='draft')
    return client.get(
        reverse('management_pre_billing_detail', kwargs={'invoice_id': invoice.id})
    ).data


def test_seed_family_drafts_stage_is_idempotent():
    _seed(stage='drafts')
    first = _counts()
    output = _seed(stage='drafts')

    assert _counts() == first
    assert first['PreBillingInvoice'] == 2  # nothing sent, nothing for Hank
    switched_on = User.objects.filter(student_billing_enabled=True)
    assert set(switched_on.values_list('first_name', flat=True)) == {'Ava', 'Ben'}
    month = MonthlyInvoiceBatch.objects.get()
    assert month.teacher.first_name == 'Alex'
    for name in ('Ava', 'Ben'):
        draft = _draft(name)
        rows = month.lesson_items.filter(student__first_name=name, status='confirmed')
        assert [line['id'] for line in draft['lessons']] == [row.pk for row in rows]
        assert Decimal(draft['amount']) == LESSON_PRICE * rows.count()
        assert f"{name} Tester ${draft['amount']}" in output


def test_seed_family_unspent_prepayment_does_not_lower_the_draft():
    _seed('--with-unspent-prepayment', stage='drafts')
    first = _counts()
    _seed('--with-unspent-prepayment', stage='drafts')

    assert _counts() == first
    paid = PreBillingInvoice.objects.get(status='paid')
    assert paid.student.first_name == 'Ava'
    assert paid.amount == LESSON_PRICE * 2
    assert paid.student.credit_accounts.get().balance == paid.amount
    draft = _draft('Ava')
    assert Decimal(draft['amount']) == LESSON_PRICE * len(draft['lessons'])
    assert draft['balance_owing'] == '0.00'


def test_seed_family_prepayment_flag_needs_the_drafts_stage():
    with pytest.raises(CommandError):
        _seed('--with-unspent-prepayment')


@pytest.fixture
def helcim():
    """Helcim and the email mocked at the send service: the seed never reaches the network here."""
    client = MagicMock()
    client.create_customer.return_value = {'id': 5150}
    client.create_invoice.side_effect = lambda **kw: {
        'invoiceId': kw['invoice_number'], 'invoiceNumber': kw['invoice_number'],
        'token': f"tok-{kw['invoice_number']}",
    }
    with patch('billing.services.invoice_sending.HelcimClient', return_value=client), \
            patch('billing.services.invoice_sending.PreBillingEmailService.send_payment_request',
                  return_value=(True, '')):
        yield client


def test_seed_family_sent_stage(helcim):
    output = _seed(stage='sent')

    sent = PreBillingInvoice.objects.filter(status='sent').order_by('student__first_name')
    assert [i.student.first_name for i in sent] == ['Ava', 'Ben']
    assert helcim.create_invoice.call_count == 2
    for invoice in sent:
        rows = list(BatchLessonItem.objects.filter(
            student=invoice.student,
            scheduled_date__year=invoice.period_start.year,
            scheduled_date__month=invoice.period_start.month,
        ).order_by('scheduled_date'))
        # First Sunday skipped, the rest issued and asked for.
        assert rows[0].billing_excluded
        assert [line['id'] for line in invoice.issued_items] == [r.pk for r in rows[1:]]
        assert invoice.amount == LESSON_PRICE * (len(rows) - 1)
        assert invoice.helcim_invoice_number in output
    # Idempotent: a second run resets and sends again.
    _seed(stage='sent')
    assert PreBillingInvoice.objects.filter(status='sent').count() == 2


@override_settings(HELCIM_API_TOKEN='')
def test_seed_family_sent_stage_needs_helcim_credentials(helcim):
    _seed(stage='drafts')
    before = _counts()

    with pytest.raises(CommandError, match='Helcim'):
        _seed(stage='sent')

    assert _counts() == before
    helcim.create_invoice.assert_not_called()


def test_seed_pay_flag_posts_the_same_ledger_rows_as_a_payment(helcim):
    _seed('--pay', stage='sent')

    invoices = PreBillingInvoice.objects.filter(student__first_name__in=('Ava', 'Ben'))
    assert {i.status for i in invoices} == {'paid'}
    for invoice in invoices:
        event = HelcimWebhookEvent.objects.get(invoice_id=invoice.helcim_invoice_number)
        assert event.processing_status == 'credited'
        # The ledger row a card payment writes: one payment credit, tied to the event.
        payment = CreditTransaction.objects.get(account__student=invoice.student)
        assert (payment.type, payment.amount, payment.source_event) == (
            'pre_billing_payment', invoice.amount, event,
        )
        assert invoice.student.credit_accounts.get().balance == invoice.amount
        assert invoice.paid_via == 'card'
    # A second run resets the events with the invoices.
    _seed('--pay', stage='sent')
    assert HelcimWebhookEvent.objects.count() == 2


def test_seed_pay_flag_needs_the_sent_stage():
    with pytest.raises(CommandError):
        _seed('--pay', stage='drafts')


@pytest.mark.parametrize('args, stage', [
    ((), 'switch'),
    (('--with-unspent-prepayment',), 'drafts'),
    (('--pay',), 'sent'),
])
def test_teardown_removes_seed_family(helcim, args, stage):
    _seed(*args, stage=stage)

    call_command('teardown_billing_test', stdout=StringIO())

    assert not User.objects.filter(user_type__in=('teacher', 'student')).exists()
    assert not BillableContact.objects.exists()
    assert not RecurringLessonsSchedule.objects.exists()
    assert not Lesson.objects.exists()
    assert not PreBillingInvoice.objects.exists()
    assert not MonthlyInvoiceBatch.objects.exists()
    assert not CreditTransaction.objects.exists()
    assert not HelcimWebhookEvent.objects.exists()
    # The school and the management login are the bootstrap, not the family.
    assert School.objects.count() == 1
    assert User.objects.filter(user_type='management').count() == 1

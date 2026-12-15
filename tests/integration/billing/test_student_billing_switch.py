"""
MAP-399 — per-student "Student Billing: On / Off" switch.

Off = the office bills the family by hand: no draft, no send, no wallet rows
at approval. On = the prepaid behaviour that existed before the switch.
Rates and amounts come from the fixtures; nothing here asserts a literal rate.
"""
from datetime import date, time
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from billing.models import (
    BatchLessonItem,
    BillableContact,
    CreditTransaction,
    InvoiceSendItem,
    InvoiceSendRun,
    Lesson,
    MonthlyInvoiceBatch,
    PreBillingInvoice,
    RecurringLessonsSchedule,
    StudentCreditAccount,
    StudentInvoice,
    User,
)
from billing.services import ledger

pytestmark = pytest.mark.django_db

LESSON_HOURS = Decimal('1.00')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def management_client(management_user):
    client = APIClient()
    client.force_authenticate(user=management_user)
    return client


@pytest.fixture
def next_period():
    today = date.today()
    if today.month == 12:
        return date(today.year + 1, 1, 1)
    return date(today.year, today.month + 1, 1)


def _student(school, teacher, name, *, enabled, with_contact=True):
    """A billable student with lesson history (so no row is auto-marked trial)."""
    student = User.objects.create_user(
        email=f'{name}@switch.test',
        password='testpass123',
        user_type='student',
        first_name=name.capitalize(),
        last_name='Switch',
        school=school,
        is_approved=True,
        student_billing_enabled=enabled,
    )
    student.assigned_teachers.add(teacher)
    Lesson.objects.create(
        teacher=teacher, student=student, school=school, lesson_type='in_person',
        is_trial=True, teacher_rate=teacher.hourly_rate, student_rate=Decimal('0.00'),
        scheduled_date=timezone.now() - timezone.timedelta(days=60),
        duration=LESSON_HOURS, status='completed',
    )
    if with_contact:
        BillableContact.objects.create(
            student=student, school=school, contact_type='parent',
            first_name='Parent', last_name=name.capitalize(),
            email=f'parent.{name}@switch.test', phone='4165550100',
            street_address='1 Switch St', city='Toronto', province='ON',
            postal_code='M5H 2N2', is_primary=True,
        )
    return student


def _weekly_schedule(student, teacher, school):
    """Weekly in-person schedule; rates resolve from the fixtures on save."""
    return RecurringLessonsSchedule.objects.create(
        teacher=teacher, student=student, school=school,
        day_of_week=6, start_time=time(16, 30), duration=LESSON_HOURS,
        lesson_type='in_person', start_date=date(2026, 1, 4),
    )


def _draft(student, school, period_start, amount):
    return PreBillingInvoice.objects.create(
        student=student, school=school, status='draft', amount=amount,
        period_start=period_start, period_end=period_start.replace(day=28),
    )


def _batch_with_lessons(teacher, school, students, school_settings, status='completed'):
    """A submitted batch with one lesson per student at the fixture rates."""
    batch = MonthlyInvoiceBatch.objects.create(
        teacher=teacher, school=school, month=6, year=2026, status='submitted',
    )
    items = {
        student: BatchLessonItem.objects.create(
            batch=batch, student=student, scheduled_date=date(2026, 6, 14),
            start_time=time(16, 30), duration=LESSON_HOURS, lesson_type='in_person',
            teacher_rate=teacher.hourly_rate,
            student_rate=school_settings.inperson_student_rate, status=status,
        )
        for student in students
    }
    return batch, items


def _lesson_price(school_settings):
    return school_settings.inperson_student_rate * LESSON_HOURS


def _generate(client, period_start):
    return client.post(
        reverse('management_pre_billing_generate'),
        {'month': period_start.month, 'year': period_start.year},
        format='json',
    )


# ---------------------------------------------------------------------------
# Generate Drafts
# ---------------------------------------------------------------------------

def test_generate_skips_disabled_students_and_counts_them(
    management_client, school, school_settings, teacher_user, next_period,
):
    on = [_student(school, teacher_user, n, enabled=True) for n in ('ava', 'ben')]
    off = [_student(school, teacher_user, n, enabled=False) for n in ('hank', 'ida')]
    for student in on + off:
        _weekly_schedule(student, teacher_user, school)
    # A draft made before the switch existed must not be refreshed.
    stale_amount = _lesson_price(school_settings) + Decimal('1.00')
    stale = _draft(off[0], school, next_period, stale_amount)

    response = _generate(management_client, next_period)

    assert response.status_code == 200
    assert response.data['skipped_not_enabled'] == len(off)
    assert response.data['generated'] == len(on)
    drafted = set(
        PreBillingInvoice.objects.filter(period_start=next_period)
        .exclude(pk=stale.pk).values_list('student_id', flat=True)
    )
    assert drafted == {s.id for s in on}
    stale.refresh_from_db()
    assert stale.amount == stale_amount
    assert stale.status == 'draft'


# ---------------------------------------------------------------------------
# Send All / send run / single send
# ---------------------------------------------------------------------------

def test_send_all_and_send_run_exclude_disabled_students(
    management_client, school, school_settings, teacher_user, next_period,
):
    on = _student(school, teacher_user, 'ava', enabled=True)
    off = _student(school, teacher_user, 'hank', enabled=False)
    price = _lesson_price(school_settings)
    on_draft = _draft(on, school, next_period, price)
    off_draft = _draft(off, school, next_period, price)
    body = {'month': next_period.month, 'year': next_period.year}

    response = management_client.post(
        reverse('management_pre_billing_send_all'), body, format='json',
    )

    assert response.status_code == 202
    run = InvoiceSendRun.objects.get(pk=response.data['id'])
    assert run.item_count == 1
    assert list(run.items.values_list('invoice_id', flat=True)) == [on_draft.id]
    assert not InvoiceSendItem.objects.filter(invoice=off_draft).exists()


def test_send_all_with_only_disabled_drafts_queues_nothing(
    management_client, school, school_settings, teacher_user, next_period,
):
    off = _student(school, teacher_user, 'hank', enabled=False)
    _draft(off, school, next_period, _lesson_price(school_settings))

    response = management_client.post(
        reverse('management_pre_billing_send_all'),
        {'month': next_period.month, 'year': next_period.year}, format='json',
    )

    assert response.status_code == 400
    assert not InvoiceSendRun.objects.exists()


def test_single_send_refused_for_disabled_student(
    management_client, school, school_settings, teacher_user, next_period,
):
    off = _student(school, teacher_user, 'hank', enabled=False)
    draft = _draft(off, school, next_period, _lesson_price(school_settings))
    url = reverse('management_pre_billing_send', kwargs={'invoice_id': draft.id})

    with patch('billing.services.helcim_client.requests.post') as helcim_post, \
         patch('billing.services.helcim_client.requests.put') as helcim_put, \
         patch('billing.services.email_service.PreBillingEmailService.send_payment_request') as email:
        response = management_client.post(url)

    assert response.status_code == 400
    assert response.data == {'error': 'Student Billing is off for this student.'}
    draft.refresh_from_db()
    assert draft.status == 'draft'
    assert not helcim_post.called
    assert not helcim_put.called
    assert not email.called


# ---------------------------------------------------------------------------
# Approve Invoice
# ---------------------------------------------------------------------------

def _approve(client, batch):
    return client.post(reverse('management_approve_batch', kwargs={'batch_id': batch.id}))


def test_approval_posts_no_ledger_rows_for_disabled_student(
    management_client, school, school_settings, teacher_user,
):
    off = _student(school, teacher_user, 'hank', enabled=False)
    off_with_wallet = _student(school, teacher_user, 'ida', enabled=False)
    price = _lesson_price(school_settings)
    wallet = StudentCreditAccount.objects.create(
        student=off_with_wallet, school=school, balance=price,
    )
    batch, items = _batch_with_lessons(
        teacher_user, school, [off, off_with_wallet], school_settings,
    )

    response = _approve(management_client, batch)

    assert response.status_code == 200
    # No ledger rows, no account created, nothing flagged, no money moved.
    assert not CreditTransaction.objects.filter(
        source_batch_item__in=items.values()
    ).exists()
    assert not StudentCreditAccount.objects.filter(student=off).exists()
    wallet.refresh_from_db()
    assert wallet.balance == price
    assert wallet.needs_attention is False

    # Lesson rows and the StudentInvoice audit record are created as before.
    for student, item in items.items():
        item.refresh_from_db()
        assert item.created_lesson is not None
        assert item.created_lesson.status == 'confirmed'
        invoice = StudentInvoice.objects.get(batch=batch, student=student)
        assert invoice.amount == price

    # Teacher pay is unchanged: every delivered lesson at the teacher's rate.
    payroll = management_client.post(
        reverse('management_generate_teacher_invoice', kwargs={'batch_id': batch.id})
    )
    assert payroll.status_code == 200
    expected_pay = teacher_user.hourly_rate * LESSON_HOURS * len(items)
    assert Decimal(payroll.data['total_amount']) == expected_pay


def test_generate_teacher_invoice_posts_no_forfeited_row_for_disabled_student(
    management_client, school, school_settings, teacher_user,
):
    """A hand-billed student gets no Credits record at all; the no-show record
    of a student on Student Billing is still written."""
    on = _student(school, teacher_user, 'ava', enabled=True)
    off = _student(school, teacher_user, 'hank', enabled=False)
    batch, items = _batch_with_lessons(
        teacher_user, school, [on, off], school_settings, status='forfeited',
    )
    assert _approve(management_client, batch).status_code == 200

    response = management_client.post(
        reverse('management_generate_teacher_invoice', kwargs={'batch_id': batch.id})
    )

    assert response.status_code == 200
    assert CreditTransaction.objects.filter(
        type='forfeited', source_batch_item=items[on]
    ).count() == 1
    assert response.data['forfeited_credits_written'] == 1
    assert not CreditTransaction.objects.filter(source_batch_item=items[off]).exists()
    assert not StudentCreditAccount.objects.filter(student=off).exists()
    # Teacher is paid for both no-shows either way.
    expected_pay = teacher_user.hourly_rate * LESSON_HOURS * len(items)
    assert Decimal(response.data['total_amount']) == expected_pay


REFUND_TYPES = {'waived': 'waived_rollover', 'teacher_cancelled': 'teacher_cancel_refund'}


def _set_switch(student, enabled):
    student.student_billing_enabled = enabled
    student.save(update_fields=['student_billing_enabled'])


def _refund_after_approval(client, teacher, school, school_settings, *,
                           on_at_approval, on_at_generation, exception, balance,
                           late_payment=None):
    """Approve a delivered lesson, optionally let the family pay late, mark the
    exception afterwards (the teacher's adjustment window), optionally flip the
    switch, generate the teacher invoice. Returns (student, item, response)."""
    student = _student(school, teacher, 'ava', enabled=on_at_approval)
    if balance is not None:
        StudentCreditAccount.objects.create(student=student, school=school, balance=balance)
    batch, items = _batch_with_lessons(teacher, school, [student], school_settings)
    assert _approve(client, batch).status_code == 200
    item = items[student]
    if late_payment is not None:
        ledger.post(
            StudentCreditAccount.objects.get(student=student),
            type='pre_billing_payment', amount=late_payment,
            source_invoice=_draft(student, school, date(2026, 6, 1), late_payment),
        )
    BatchLessonItem.objects.filter(pk=item.pk).update(status=exception)
    _set_switch(student, on_at_generation)

    response = client.post(
        reverse('management_generate_teacher_invoice', kwargs={'batch_id': batch.id})
    )
    assert response.status_code == 200
    return student, item, response


@pytest.mark.parametrize('exception', ['waived', 'teacher_cancelled'])
def test_generate_teacher_invoice_posts_no_refund_for_disabled_student(
    management_client, school, school_settings, teacher_user, exception,
):
    """Off at approval, Off at generation."""
    student, item, _ = _refund_after_approval(
        management_client, teacher_user, school, school_settings,
        on_at_approval=False, on_at_generation=False, exception=exception, balance=None,
    )

    assert not CreditTransaction.objects.filter(source_batch_item=item).exists()
    assert not StudentCreditAccount.objects.filter(student=student).exists()


@pytest.mark.parametrize('exception', ['waived', 'teacher_cancelled'])
def test_no_free_credit_when_switched_on_after_an_uncharged_approval(
    management_client, school, school_settings, teacher_user, exception,
):
    """Off at approval, On at generation: never charged, so nothing to refund."""
    price = _lesson_price(school_settings)
    student, item, _ = _refund_after_approval(
        management_client, teacher_user, school, school_settings,
        on_at_approval=False, on_at_generation=True, exception=exception, balance=price,
    )

    assert not CreditTransaction.objects.filter(source_batch_item=item).exists()
    assert StudentCreditAccount.objects.get(student=student).balance == price


@pytest.mark.parametrize('on_at_generation', [False, True])
@pytest.mark.parametrize('exception', ['waived', 'teacher_cancelled'])
def test_charged_lesson_is_refunded_whatever_the_switch_says_now(
    management_client, school, school_settings, teacher_user, exception, on_at_generation,
):
    """On at approval: the posted charge is refunded, Off or On at generation."""
    price = _lesson_price(school_settings)
    student, item, _ = _refund_after_approval(
        management_client, teacher_user, school, school_settings,
        on_at_approval=True, on_at_generation=on_at_generation,
        exception=exception, balance=price,
    )

    assert CreditTransaction.objects.filter(
        type='lesson_charge', source_batch_item=item
    ).count() == 1
    refund = CreditTransaction.objects.get(
        type=REFUND_TYPES[exception], source_batch_item=item
    )
    assert refund.amount == price
    assert StudentCreditAccount.objects.get(student=student).balance == price


@pytest.mark.parametrize('exception', ['waived', 'teacher_cancelled'])
def test_partly_covered_lesson_refunds_only_the_covered_part(
    management_client, school, school_settings, teacher_user, exception,
):
    """The wallet covers a quarter of the lesson: that quarter comes back, the
    shortfall does not."""
    covered = _lesson_price(school_settings) / 4
    student, item, response = _refund_after_approval(
        management_client, teacher_user, school, school_settings,
        on_at_approval=True, on_at_generation=True, exception=exception, balance=covered,
    )

    assert CreditTransaction.objects.filter(type='shortfall', source_batch_item=item).exists()
    refund = CreditTransaction.objects.get(
        type=REFUND_TYPES[exception], source_batch_item=item
    )
    assert refund.amount == covered
    assert StudentCreditAccount.objects.get(student=student).balance == covered
    assert response.data['waived_credits_written'] == (1 if exception == 'waived' else 0)


@pytest.mark.parametrize('exception', ['waived', 'teacher_cancelled'])
def test_empty_wallet_at_approval_gets_no_refund(
    management_client, school, school_settings, teacher_user, exception,
):
    """Only a shortfall was posted: nothing was taken, so nothing comes back."""
    student, item, response = _refund_after_approval(
        management_client, teacher_user, school, school_settings,
        on_at_approval=True, on_at_generation=True, exception=exception,
        balance=Decimal('0.00'),
    )

    assert set(
        CreditTransaction.objects.filter(source_batch_item=item).values_list('type', flat=True)
    ) == {'shortfall'}
    assert StudentCreditAccount.objects.get(student=student).balance == Decimal('0.00')
    assert response.data['waived_credits_written'] == 0


@pytest.mark.parametrize('exception', ['waived', 'teacher_cancelled'])
def test_late_payment_is_not_doubled_by_a_refund(
    management_client, school, school_settings, teacher_user, exception,
):
    """Empty wallet at approval, the family pays the lesson afterwards, then it is
    excepted: the family holds the one payment it made, not two."""
    price = _lesson_price(school_settings)
    student, item, _ = _refund_after_approval(
        management_client, teacher_user, school, school_settings,
        on_at_approval=True, on_at_generation=True, exception=exception,
        balance=Decimal('0.00'), late_payment=price,
    )

    assert not CreditTransaction.objects.filter(
        type=REFUND_TYPES[exception], source_batch_item=item
    ).exists()
    assert StudentCreditAccount.objects.get(student=student).balance == price


def test_approval_charges_only_enabled_students_in_a_mixed_batch(
    management_client, school, school_settings, teacher_user,
):
    """The ticket's drill: 4 students, 2 on — only the 2 enabled wallets move."""
    on = [_student(school, teacher_user, n, enabled=True) for n in ('ava', 'ben')]
    off = [_student(school, teacher_user, n, enabled=False) for n in ('hank', 'ida')]
    price = _lesson_price(school_settings)
    for student in on + off:
        StudentCreditAccount.objects.create(student=student, school=school, balance=price)
    batch, items = _batch_with_lessons(teacher_user, school, on + off, school_settings)

    assert _approve(management_client, batch).status_code == 200

    for student in on:
        account = StudentCreditAccount.objects.get(student=student)
        assert account.balance == Decimal('0.00')
        assert CreditTransaction.objects.filter(
            type='lesson_charge', source_batch_item=items[student]
        ).count() == 1
    for student in off:
        account = StudentCreditAccount.objects.get(student=student)
        assert account.balance == price
        assert not CreditTransaction.objects.filter(account=account).exists()
    assert not StudentCreditAccount.objects.filter(needs_attention=True).exists()


def test_enabled_student_behaves_as_before(
    management_client, school, school_settings, teacher_user, next_period,
):
    student = _student(school, teacher_user, 'ava', enabled=True)
    _weekly_schedule(student, teacher_user, school)
    price = _lesson_price(school_settings)
    covered = price / 2
    StudentCreditAccount.objects.create(student=student, school=school, balance=covered)

    # Generate Drafts drafts the student.
    generated = _generate(management_client, next_period)
    assert generated.status_code == 200
    assert generated.data['skipped_not_enabled'] == 0
    assert PreBillingInvoice.objects.filter(
        student=student, period_start=next_period, status='draft'
    ).exists()

    # Approval charges the wallet, records the uncovered rest and flags it.
    batch, items = _batch_with_lessons(teacher_user, school, [student], school_settings)
    assert _approve(management_client, batch).status_code == 200

    item = items[student]
    charge = CreditTransaction.objects.get(type='lesson_charge', source_batch_item=item)
    shortfall = CreditTransaction.objects.get(type='shortfall', source_batch_item=item)
    assert charge.amount == covered
    assert shortfall.amount == price - covered
    account = StudentCreditAccount.objects.get(student=student)
    assert account.balance == Decimal('0.00')
    assert account.needs_attention is True


# ---------------------------------------------------------------------------
# The switch on the student record
# ---------------------------------------------------------------------------

def _student_url(student):
    return reverse('management_student_detail', kwargs={'pk': student.id})


def test_enable_refused_without_primary_contact(
    management_client, school, teacher_user,
):
    student = _student(school, teacher_user, 'nocontact', enabled=False, with_contact=False)

    response = management_client.put(
        _student_url(student), {'student_billing_enabled': True}, format='json',
    )

    assert response.status_code == 400
    assert response.data == {
        'student_billing_enabled': [
            'Add a primary billing contact before turning Student Billing on.'
        ],
    }
    student.refresh_from_db()
    assert student.student_billing_enabled is False


def test_management_turns_switch_on_and_off_with_primary_contact(
    management_client, school, teacher_user,
):
    student = _student(school, teacher_user, 'ava', enabled=False)

    assert management_client.get(_student_url(student)).data['student_billing_enabled'] is False

    on = management_client.put(
        _student_url(student), {'student_billing_enabled': True}, format='json',
    )
    assert on.status_code == 200
    assert on.data['student_billing_enabled'] is True
    student.refresh_from_db()
    assert student.student_billing_enabled is True

    off = management_client.put(
        _student_url(student), {'student_billing_enabled': False}, format='json',
    )
    assert off.status_code == 200
    student.refresh_from_db()
    assert student.student_billing_enabled is False


def test_teacher_cannot_change_the_switch(school, teacher_user):
    student = _student(school, teacher_user, 'ava', enabled=False)
    client = APIClient()
    client.force_authenticate(user=teacher_user)

    response = client.put(
        _student_url(student), {'student_billing_enabled': True}, format='json',
    )

    assert response.status_code == 403
    student.refresh_from_db()
    assert student.student_billing_enabled is False


def test_switch_is_not_writable_on_a_teacher(management_client, teacher_user):
    response = management_client.put(
        reverse('management_update_teacher', kwargs={'pk': teacher_user.id}),
        {'student_billing_enabled': True}, format='json',
    )

    assert response.status_code == 200
    teacher_user.refresh_from_db()
    assert teacher_user.student_billing_enabled is False


# ---------------------------------------------------------------------------
# clear_drafts_for_disabled_students
# ---------------------------------------------------------------------------

def test_clear_drafts_command_dry_run_and_apply(
    school, school_settings, teacher_user, next_period,
):
    on = _student(school, teacher_user, 'ava', enabled=True)
    off = _student(school, teacher_user, 'hank', enabled=False)
    off_sent = _student(school, teacher_user, 'ida', enabled=False)
    price = _lesson_price(school_settings)
    on_draft = _draft(on, school, next_period, price)
    off_draft = _draft(off, school, next_period, price)
    sent = _draft(off_sent, school, next_period, price)
    PreBillingInvoice.objects.filter(pk=sent.pk).update(status='sent')

    call_command('clear_drafts_for_disabled_students', stdout=StringIO())
    assert PreBillingInvoice.objects.filter(pk=off_draft.pk).exists()

    call_command('clear_drafts_for_disabled_students', '--apply', stdout=StringIO())
    assert not PreBillingInvoice.objects.filter(pk=off_draft.pk).exists()
    assert PreBillingInvoice.objects.filter(pk=on_draft.pk, status='draft').exists()
    assert PreBillingInvoice.objects.filter(pk=sent.pk, status='sent').exists()

"""
MAP-400 — the teacher's rows are the one list of lessons.

A family's draft is a view of BatchLessonItem rows; Skip locks the row; the
amount is made of rows and ledger entries only; a sent invoice is frozen.

Months are relative to today: `last` and `this` are earlier billed months,
`nxt` is the month being invoiced. Prices come from the school's settings.
"""
import calendar
import threading
import uuid
from datetime import date, time, timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone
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
    SchoolSettings,
    StudentCreditAccount,
)
from billing.services import ledger, lesson_rows
from billing.services.helcim_client import HelcimAPIError
from billing.waive_policy import get_waive_usage

pytestmark = pytest.mark.django_db
User = get_user_model()

LOCKED_ERROR = {
    'error': "This lesson was left off the family's invoice by management. "
             'Ask management to change it.'
}
HELCIM = 'billing.services.invoice_sending.HelcimClient'
EMAIL = 'billing.services.invoice_sending.PreBillingEmailService.send_payment_request'


def _shift(first, months):
    index = first.year * 12 + first.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


THIS = date.today().replace(day=1)
LAST, NEXT = _shift(THIS, -1), _shift(THIS, 1)


class World:
    """One teacher, one student on Student Billing, and the two logins."""

    def __init__(self, school, settings, teacher, manager):
        self.school, self.teacher, self.manager = school, teacher, manager
        self.rate = settings.online_student_rate
        self.teacher_rate = settings.online_teacher_rate
        self.student = self.add_student('one')
        self.mgmt = APIClient()
        self.mgmt.force_authenticate(manager)
        self.as_teacher = APIClient()
        self.as_teacher.force_authenticate(teacher)

    def add_student(self, tag, enabled=True):
        student = User.objects.create_user(
            email=f'{tag}@rows.test', password='x', user_type='student', first_name=tag,
            last_name='Rows', school=self.school, is_approved=True,
            student_billing_enabled=enabled,
        )
        student.assigned_teachers.add(self.teacher)
        BillableContact.objects.create(
            student=student, school=self.school, is_primary=True, first_name='P',
            last_name=tag, email=f'parent.{tag}@rows.test', phone='4165550100',
            street_address='1 Test St', city='Toronto', province='ON',
            postal_code='M5H 2N2', helcim_customer_id='cust-1',
        )
        # History, so the first row is not an automatic free trial.
        Lesson.objects.create(
            teacher=self.teacher, student=student, school=self.school, lesson_type='online',
            scheduled_date=timezone.now() - timedelta(days=200), duration=Decimal('1.00'),
            status='completed',
        )
        return student

    def weekly(self, student=None, teacher=None, start=NEXT, **kwargs):
        return RecurringLessonsSchedule.objects.create(**{
            'teacher': teacher or self.teacher, 'student': student or self.student,
            'school': self.school, 'day_of_week': 0, 'start_time': time(15, 0),
            'duration': Decimal('1.00'), 'lesson_type': 'online',
            'teacher_rate': self.teacher_rate, 'student_rate': self.rate,
            'is_active': True, 'start_date': start, **kwargs,
        })

    def month(self, first, status=None):
        batch, _ = MonthlyInvoiceBatch.objects.get_or_create(
            teacher=self.teacher, school=self.school, month=first.month, year=first.year,
        )
        if status:
            batch.status = status
            batch.save()
        return batch

    def row(self, first, day=10, student=None, **kwargs):
        return BatchLessonItem.objects.create(**{
            'batch': self.month(first), 'student': student or self.student,
            'scheduled_date': first.replace(day=day), 'start_time': time(15, 0),
            'duration': Decimal('1.00'), 'lesson_type': 'online',
            'teacher_rate': self.teacher_rate, 'student_rate': self.rate,
            'status': 'confirmed' if first == NEXT else 'completed', 'is_one_off': True,
            **kwargs,
        })

    def rows(self, first=NEXT, student=None):
        return list(BatchLessonItem.objects.filter(
            student=student or self.student, batch__month=first.month, batch__year=first.year,
        ).order_by('scheduled_date', 'start_time'))

    # money
    def account(self, student=None):
        return StudentCreditAccount.objects.get_or_create(
            student=student or self.student, school=self.school,
        )[0]

    def post(self, type, amount, **source):
        with transaction.atomic():
            ledger.post(self.account(), type=type, amount=amount, **source)

    def invoice(self, first, status, amount, student=None, **kwargs):
        return PreBillingInvoice.objects.create(
            student=student or self.student, school=self.school, status=status, amount=amount,
            period_start=first,
            period_end=first.replace(day=calendar.monthrange(first.year, first.month)[1]),
            **kwargs,
        )

    def paid_invoice(self, first, amount, status='paid'):
        invoice = self.invoice(first, status, amount)
        self.post('pre_billing_payment', amount, source_invoice=invoice)
        return invoice

    # requests
    def generate(self, first=NEXT):
        response = self.mgmt.post(
            reverse('management_pre_billing_generate'),
            {'month': first.month, 'year': first.year}, format='json',
        )
        assert response.status_code == 200, response.data
        return response.data

    def draft(self, first=NEXT, student=None):
        self.generate(first)
        return PreBillingInvoice.objects.get(student=student or self.student, period_start=first)

    def open(self, invoice):
        response = self._invoice_request('get', 'management_pre_billing_detail', invoice)
        assert response.status_code == 200, response.data
        return response.data

    def toggle(self, action, invoice, row=None, **body):
        if row is not None:
            body = {'date': row.scheduled_date.isoformat(), 'lesson_id': row.pk, **body}
        return self._invoice_request('post', f'management_pre_billing_{action}_date', invoice, body)

    def _invoice_request(self, method, name, invoice, body=None):
        url = reverse(name, kwargs={'invoice_id': invoice.pk})
        return getattr(self.mgmt, method)(url, body, format='json')

    def send(self, invoice):
        """Send with Helcim and email mocked; returns (response, Helcim kwargs, email call)."""
        with mock.patch(HELCIM) as client, mock.patch(EMAIL, return_value=(True, 'sent')) as email:
            client.return_value.create_invoice.return_value = {
                'invoiceId': 1, 'invoiceNumber': 'x', 'token': 'tok',
            }
            response = self._invoice_request('post', 'management_pre_billing_send', invoice)
        assert response.status_code == 200, response.data
        return response, client.return_value.create_invoice.call_args.kwargs, email.call_args

    def approve(self, first):
        batch = self.month(first, 'submitted')
        response = self.mgmt.post(reverse('management_approve_batch', kwargs={'batch_id': batch.pk}))
        assert response.status_code == 200, response.content
        return batch

    def open_month_as_teacher(self, first):
        response = self.as_teacher.post(
            reverse('teacher_monthly_batches'),
            {'month': first.month, 'year': first.year}, format='json',
        )
        assert response.status_code in (200, 201), response.data
        return response.data


@pytest.fixture
def world(school, school_settings, teacher_user, management_user):
    return World(school, school_settings, teacher_user, management_user)


def _helcim_total(kwargs):
    lines = sum(Decimal(str(li['price'])) * li['quantity'] for li in kwargs['line_items'])
    return lines - Decimal(str((kwargs.get('discount') or {}).get('amount', 0)))


# ---------------------------------------------------------------------------
# The rows
# ---------------------------------------------------------------------------

def test_generate_creates_teacher_rows_for_the_month(world):
    schedule = world.weekly()
    assert not MonthlyInvoiceBatch.objects.exists()

    world.generate()

    batch = MonthlyInvoiceBatch.objects.get()
    assert (batch.teacher, batch.status) == (world.teacher, 'draft')
    assert [r.scheduled_date for r in world.rows()] == schedule.generate_lessons_for_month(
        NEXT.year, NEXT.month)


def test_draft_lines_are_the_students_billable_rows(world, school):
    world.weekly()
    other_teacher = User.objects.create_user(
        email='second@rows.test', password='x', user_type='teacher', first_name='Second',
        last_name='Teacher', school=school, is_approved=True,
    )
    world.weekly(teacher=other_teacher, day_of_week=2)
    world.weekly(student=world.add_student('two'), start_time=time(17, 0))
    draft = world.draft()
    one_off = world.row(NEXT, day=28, start_time=time(9, 0))
    longer = world.rows()[0]
    longer.duration = Decimal('1.50')
    longer.save()

    view = world.open(draft)

    rows = world.rows()
    assert [line['id'] for line in view['lessons']] == [r.pk for r in rows]
    assert one_off.pk in {line['id'] for line in view['lessons']}
    line = next(line for line in view['lessons'] if line['id'] == longer.pk)
    assert line == {
        'id': longer.pk, 'scheduled_date': longer.scheduled_date.isoformat(),
        'duration': '1.50', 'student_rate': str(world.rate),
        'charge': str((world.rate * Decimal('1.50')).quantize(Decimal('0.01'))),
        'teacher_name': world.teacher.get_full_name(),
    }
    assert {line['teacher_name'] for line in view['lessons']} == {
        world.teacher.get_full_name(), 'Second Teacher'}
    assert Decimal(view['amount']) == sum(Decimal(line['charge']) for line in view['lessons'])
    assert view['is_projected'] is True


def test_teacher_cancelled_and_waived_rows_leave_the_draft_forfeited_stays(world):
    by_status = {
        status: world.row(NEXT, day=day, status=status)
        for day, status in enumerate(
            ('confirmed', 'forfeited', 'waived', 'teacher_cancelled', 'cancelled'), start=3)
    }
    view = world.open(world.draft())

    assert [line['id'] for line in view['lessons']] == [
        by_status['confirmed'].pk, by_status['forfeited'].pk]
    assert view['teacher_cancelled_dates'] == [
        by_status[s].scheduled_date.isoformat()
        for s in ('waived', 'teacher_cancelled', 'cancelled')]
    assert view['excluded_lessons'] == [] and view['excluded_dates'] == []
    assert Decimal(view['amount']) == 2 * world.rate


def test_generate_for_current_month_uses_rows(world):
    row = world.row(THIS)

    view = world.open(world.draft(THIS))

    assert [line['id'] for line in view['lessons']] == [row.pk]
    assert Decimal(view['amount']) == world.rate


def test_disabled_student_untouched(world):
    student = world.add_student('off', enabled=False)
    schedule = world.weekly(student=student)
    old_draft = world.invoice(NEXT, 'draft', world.rate, student=student)

    world.generate()
    view = world.open(old_draft)

    assert not BatchLessonItem.objects.filter(student=student).exists()
    dates = [d.isoformat() for d in schedule.generate_lessons_for_month(NEXT.year, NEXT.month)]
    assert [line['scheduled_date'] for line in view['lessons']] == dates
    old_draft.refresh_from_db()
    assert old_draft.amount == world.rate
    # An old draft still skips by date alone.
    response = world.toggle('skip', old_draft, date=dates[0])
    assert response.status_code == 200
    assert response.data['excluded_dates'] == dates[:1]


def test_opening_twice_never_duplicates_rows(world):
    world.weekly()
    draft = world.draft()
    ids = [r.pk for r in world.rows()]

    world.open(draft)
    world.open(draft)
    world.open_month_as_teacher(NEXT)

    assert [r.pk for r in world.rows()] == ids
    assert MonthlyInvoiceBatch.objects.count() == 1


def test_list_creates_no_rows(world):
    world.weekly()
    world.invoice(NEXT, 'draft', world.rate)

    assert world.mgmt.get(reverse('management_pre_billing_list')).status_code == 200

    assert not BatchLessonItem.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_two_opens_at_once_create_one_month_and_no_duplicate_rows(world):
    schedule = world.weekly()
    barrier = threading.Barrier(2)
    errors = []

    def opener():
        try:
            barrier.wait()
            lesson_rows.ensure_month_rows(world.teacher, world.school, NEXT.year, NEXT.month)
        except Exception as exc:  # noqa: BLE001 — surfaced in the assertion below
            errors.append(repr(exc))
        finally:
            connection.close()

    threads = [threading.Thread(target=opener) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert MonthlyInvoiceBatch.objects.count() == 1
    assert [r.scheduled_date for r in world.rows()] == schedule.generate_lessons_for_month(
        NEXT.year, NEXT.month)


# ---------------------------------------------------------------------------
# Skip, Restore and the lock
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('first, restored', [(NEXT, 'confirmed'), (LAST, 'completed')])
def test_skip_locks_the_teacher_row_and_restore_unlocks_it(world, first, restored):
    row, kept = world.row(first, day=10), world.row(first, day=17)
    draft = world.draft(first)

    skipped = world.toggle('skip', draft, row)

    assert skipped.status_code == 200, skipped.data
    row.refresh_from_db()
    assert (row.status, row.billing_excluded) == ('cancelled', True)
    assert row.cancellation_reason == (
        'Student cancellation — not billed (left off the family invoice)')
    assert [line['id'] for line in skipped.data['lessons']] == [kept.pk]
    assert skipped.data['excluded_lessons'] == [{
        'id': row.pk, 'scheduled_date': row.scheduled_date.isoformat(),
        'duration': str(row.duration), 'teacher_name': world.teacher.get_full_name(),
    }]
    assert skipped.data['excluded_dates'] == [row.scheduled_date.isoformat()]
    assert skipped.data['teacher_cancelled_dates'] == []
    assert Decimal(skipped.data['amount']) == world.rate
    draft.refresh_from_db()
    assert draft.excluded_dates == []
    teacher_rows = {r['id']: r for r in world.open_month_as_teacher(first)['lesson_items']}
    assert teacher_rows[row.pk]['billing_excluded'] is True
    assert teacher_rows[kept.pk]['billing_excluded'] is False

    back = world.toggle('restore', draft, row)

    assert back.status_code == 200, back.data
    row.refresh_from_db()
    assert (row.status, row.billing_excluded, row.cancellation_reason) == (restored, False, '')
    assert back.data['excluded_lessons'] == []
    assert Decimal(back.data['amount']) == 2 * world.rate


def test_skip_survives_generate_and_restore_is_not_undone(world):
    world.weekly()
    draft = world.draft()
    row = world.rows()[0]
    world.toggle('skip', draft, row)
    world.generate()
    row.refresh_from_db()
    assert row.billing_excluded is True

    world.toggle('restore', draft, row)
    world.generate()
    row.refresh_from_db()
    assert row.billing_excluded is False


def test_skip_and_restore_touch_only_the_named_lesson(world):
    first = world.row(NEXT, day=10, start_time=time(15, 0))
    second = world.row(NEXT, day=10, start_time=time(16, 0))
    other_month = world.row(THIS, day=10)
    sibling_row = world.row(NEXT, day=10, start_time=time(17, 0), student=world.add_student('two'))
    draft = world.draft()

    for refused in (sibling_row, other_month):
        response = world.toggle('skip', draft, refused)
        assert response.status_code == 400 and set(response.data) == {'error'}
    assert world.toggle('skip', draft, date=first.scheduled_date.isoformat()).status_code == 400
    assert world.toggle('restore', draft, first).status_code == 400  # not skipped

    response = world.toggle('skip', draft, second)
    assert response.status_code == 200
    assert [line['id'] for line in response.data['lessons']] == [first.pk]
    assert world.toggle('skip', draft, second).status_code == 400  # no longer a line
    for untouched in (first, sibling_row, other_month):
        untouched.refresh_from_db()
        assert untouched.billing_excluded is False


def test_teacher_cancelled_lesson_cannot_be_restored(world):
    row = world.row(NEXT, status='teacher_cancelled')
    world.row(NEXT, day=17)
    draft = world.draft()

    assert world.toggle('restore', draft, row).status_code == 400
    row.refresh_from_db()
    assert row.status == 'teacher_cancelled'


def _teacher_item(world, method, row, body=None):
    url = reverse('batch_lesson_item', kwargs={'batch_id': row.batch_id, 'item_id': row.pk})
    return getattr(world.as_teacher, method)(url, body, format='json')


def test_teacher_cannot_edit_delete_bulk_or_adjust_locked_row(world):
    row, free = world.row(THIS, day=1), world.row(THIS, day=2)
    world.toggle('skip', world.draft(THIS), row)
    kwargs = {'batch_id': row.batch_id}

    responses = [
        _teacher_item(world, 'put', row, {'status': 'completed'}),
        _teacher_item(world, 'delete', row),
        world.as_teacher.put(
            reverse('batch_lesson_items_bulk', kwargs=kwargs),
            {'item_ids': [free.pk, row.pk], 'status': 'forfeited'}, format='json'),
    ]
    world.month(THIS, 'approved')
    responses.append(world.as_teacher.patch(
        reverse('teacher_batch_adjustment_item', kwargs={**kwargs, 'item_id': row.pk}),
        {'status': 'completed'}, format='json'))

    assert [(r.status_code, r.data) for r in responses] == [(400, LOCKED_ERROR)] * 4
    row.refresh_from_db()
    free.refresh_from_db()
    assert (row.status, row.billing_excluded) == ('cancelled', True)
    assert free.status == 'completed'  # the bulk request changed nothing


def test_lock_check_sees_a_skip_made_after_the_row_was_loaded(world):
    """A teacher save that started before the Skip must not write over it."""
    stale = world.row(NEXT)
    world.toggle('skip', world.draft(), stale)
    assert stale.billing_excluded is False

    with transaction.atomic(), pytest.raises(lesson_rows.LessonLocked):
        lesson_rows.refuse_if_locked(stale)


def test_teacher_cannot_delete_a_month_holding_a_locked_row(world):
    """Decision 8: deleting the month would delete the lock."""
    row = world.row(NEXT)
    draft = world.draft()
    world.toggle('skip', draft, row)
    url = reverse('batch_detail', kwargs={'batch_id': row.batch_id})

    refused = world.as_teacher.delete(url)
    assert (refused.status_code, refused.data) == (400, LOCKED_ERROR)

    world.toggle('restore', draft, row)
    assert world.as_teacher.delete(url).status_code == 204


def _management_edit(world, row, bulk, body):
    if bulk:
        return world.mgmt.put(
            reverse('management_batch_lesson_items_bulk', kwargs={'batch_id': row.batch_id}),
            {'item_ids': [row.pk], **body}, format='json')
    return world.mgmt.patch(
        reverse('management_edit_lesson_notes',
                kwargs={'batch_id': row.batch_id, 'item_id': row.pk}),
        body, format='json')


@pytest.mark.parametrize('bulk', [False, True])
def test_management_edit_clears_lock(world, bulk):
    row = world.row(NEXT)
    world.toggle('skip', world.draft(), row)
    world.month(NEXT, 'submitted')

    response = _management_edit(world, row, bulk, {'status': 'completed'})

    assert response.status_code == 200, response.data
    row.refresh_from_db()
    assert (row.status, row.billing_excluded, row.cancellation_reason) == ('completed', False, '')


def test_management_edit_that_keeps_cancelled_keeps_the_lock_and_a_reason(world):
    row = world.row(NEXT)
    world.toggle('skip', world.draft(), row)
    world.month(NEXT, 'submitted')

    response = _management_edit(
        world, row, False, {'status': 'cancelled', 'cancellation_reason': '', 'admin_notes': 'x'})

    assert response.status_code == 200, response.data
    row.refresh_from_db()
    assert row.billing_excluded is True
    assert row.cancellation_reason
    assert row.admin_notes == 'x'


def test_locked_row_not_charged_not_paid_not_counted(world):
    SchoolSettings.objects.filter(school=world.school).update(waive_limit_enabled=True)
    row, held = world.row(THIS, day=1), world.row(THIS, day=2)
    used_before = get_waive_usage(world.student, world.school, on_date=row.scheduled_date)['used']
    world.toggle('skip', world.draft(THIS), row)
    world.post('pre_billing_payment', 2 * world.rate,
               source_invoice=world.invoice(LAST, 'paid', 2 * world.rate))

    world.approve(THIS)

    row.refresh_from_db()
    assert not CreditTransaction.objects.filter(source_batch_item=row).exists()
    assert CreditTransaction.objects.get(source_batch_item=held).amount == world.rate
    assert row.calculate_teacher_payment() == 0
    usage = get_waive_usage(world.student, world.school, on_date=row.scheduled_date)
    assert usage['used'] == used_before


@pytest.mark.parametrize('action', ['skip', 'restore'])
def test_skip_and_restore_refused_once_the_month_is_approved(world, action):
    """Decision 5: the wallet was already charged."""
    row = world.row(NEXT)
    world.row(NEXT, day=17)
    draft = world.draft()
    if action == 'restore':
        world.toggle('skip', draft, row)
    world.month(NEXT, 'submitted')
    row.refresh_from_db()
    locked_before = row.billing_excluded
    world.month(NEXT, 'approved')

    response = world.toggle(action, draft, row)

    assert response.status_code == 400
    assert 'already approved' in response.data['error']
    row.refresh_from_db()
    assert row.billing_excluded is locked_before


# ---------------------------------------------------------------------------
# The amount
# ---------------------------------------------------------------------------

def test_amount_not_reduced_by_prepayment_for_uncharged_month(world):
    world.row(THIS, day=10), world.row(THIS, day=17)
    world.paid_invoice(THIS, 2 * world.rate)
    world.row(NEXT, day=10), world.row(NEXT, day=17), world.row(NEXT, day=24)

    view = world.open(world.draft())

    assert Decimal(view['amount']) == 3 * world.rate
    assert view['balance_owing'] == '0.00'


def test_amount_reduced_by_real_credit(world):
    world.row(THIS, day=1)
    world.row(THIS, day=2, status='waived')
    world.paid_invoice(THIS, 2 * world.rate)
    world.approve(THIS)
    world.row(NEXT, day=10), world.row(NEXT, day=17)

    assert Decimal(world.open(world.draft())['amount']) == world.rate


def test_amount_ignores_money_already_asked_for_on_an_unpaid_invoice(world):
    world.row(THIS)
    world.invoice(THIS, 'sent', world.rate)
    world.row(NEXT)

    view = world.open(world.draft())

    assert Decimal(view['amount']) == world.rate
    assert view['balance_owing'] == '0.00'


@pytest.mark.parametrize('share', [Decimal('0'), Decimal('0.4')])
def test_earlier_lesson_adds_only_what_was_not_taken(world, share):
    """11A: a partly covered lesson adds the rest; nothing taken adds its price."""
    earlier = world.row(THIS)
    world.invoice(THIS, 'paid', world.rate)
    taken = (world.rate * share).quantize(Decimal('0.01'))
    if taken:
        world.post('pre_billing_payment', taken,
                   source_invoice=PreBillingInvoice.objects.get(period_start=THIS))
        world.post('lesson_charge', taken, source_batch_item=earlier)
    world.row(NEXT)

    view = world.open(world.draft())

    assert Decimal(view['balance_owing']) == world.rate - taken
    assert Decimal(view['amount']) == 2 * world.rate - taken


def test_hand_billed_months_before_the_first_sent_invoice_add_nothing(world):
    """12A: switching On never bills a past lesson."""
    world.row(LAST), world.row(THIS)
    world.row(NEXT)

    view = world.open(world.draft())
    assert Decimal(view['amount']) == world.rate
    assert view['balance_owing'] == '0.00'

    # From the first invoiced month on, uncharged lessons count; before it, never.
    world.invoice(THIS, 'paid', world.rate)
    assert Decimal(world.open(world.draft())['balance_owing']) == world.rate


def test_month_already_charged_at_approval_is_not_billed_again(world):
    charged, late = world.row(THIS, day=1), world.row(THIS, day=2)
    world.post('waived_rollover', world.rate, source_batch_item=late)
    world.post('lesson_charge', world.rate, source_batch_item=charged)

    view = world.open(world.draft(THIS))

    assert len(view['lessons']) == 2
    assert Decimal(view['amount']) == world.rate


def test_part_paid_invoice_counts_only_what_is_still_missing(world):
    """Decision 1: the paid part is in the wallet, only the rest is outstanding."""
    world.row(THIS, day=1), world.row(THIS, day=2)
    part_paid = world.invoice(THIS, 'sent', 2 * world.rate)
    world.post('pre_billing_payment', world.rate, source_invoice=part_paid)
    world.row(NEXT)

    view = world.open(world.draft())

    assert Decimal(view['amount']) == world.rate
    assert view['balance_owing'] == '0.00'


def test_returned_payment_is_outstanding_again(world):
    """Decision 1: charged lessons stay charged; the returned money is owed on that invoice."""
    row = world.row(THIS, day=1)
    invoice = world.invoice(THIS, 'sent', world.rate, helcim_invoice_number='MK-ROWS-1')
    event = HelcimWebhookEvent.objects.create(
        school=world.school, rail='ach', helcim_transaction_id='rows-1', raw_payload={},
        invoice_id=invoice.helcim_invoice_number, amount=world.rate,
    )
    world.post('pre_billing_payment', world.rate, source_event=event)
    assert lesson_rows.amount_due(world.student, world.school, NEXT).outstanding == 0

    world.post('reversal', world.rate, source_event=event)

    due = lesson_rows.amount_due(world.student, world.school, NEXT)
    assert due.outstanding == world.rate
    assert due.earlier_uncharged == lesson_rows.row_price(row)
    assert due.balance_owing == 0


def test_invoice_stuck_in_sending_starts_the_billed_months(world):
    """Decision 2."""
    world.row(THIS)
    world.invoice(THIS, 'sending', world.rate, send_outcome='unknown', send_attempt_id=uuid.uuid4())
    world.row(NEXT)

    assert Decimal(world.open(world.draft())['amount']) == world.rate


def test_later_unpaid_invoice_does_not_lower_an_earlier_draft(world):
    """Decision 3."""
    world.row(THIS), world.row(NEXT)
    world.invoice(NEXT, 'sent', world.rate)

    assert Decimal(world.open(world.draft(THIS))['amount']) == world.rate


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

def _earlier_lesson_owed(world):
    world.row(THIS)
    world.invoice(THIS, 'paid', world.rate)


def _credit(world):
    world.post('waived_rollover', world.rate / 2, source_batch_item=world.row(LAST, status='waived'))


@pytest.mark.parametrize('arrange, owing, discount', [
    (_earlier_lesson_owed, True, False),
    (_credit, False, True),
    (lambda world: None, False, False),
])
def test_helcim_total_equals_amount_equals_emailed_amount(world, arrange, owing, discount):
    arrange(world)
    world.row(NEXT, day=10), world.row(NEXT, day=17)
    draft = world.draft()
    expected = world.open(draft)

    _, helcim, email = world.send(draft)

    draft.refresh_from_db()
    assert str(draft.amount) == expected['amount']
    assert _helcim_total(helcim) == draft.amount
    assert email.args[4] == draft.amount
    assert str(email.kwargs['balance_owing']) == expected['balance_owing']
    descriptions = [li['description'] for li in helcim['line_items']]
    assert ('Balance owing from earlier lessons' in descriptions) is owing
    assert bool(helcim.get('discount')) is discount
    assert len(world.open(draft)['lessons']) == 2  # the owing item is not a lesson


def test_helcim_total_equals_amount_after_a_lesson_is_removed(world):
    """Remove works on invoices made from Lesson records, which carry no owing item."""
    lessons = [
        Lesson.objects.create(
            teacher=world.teacher, student=world.student, school=world.school,
            lesson_type='online', scheduled_date=timezone.now() + timedelta(days=n),
            duration=Decimal('1.00'), status='confirmed',
        ) for n in (1, 2, 3)
    ]
    for lesson in lessons:
        Lesson.objects.filter(pk=lesson.pk).update(student_rate=world.rate)
    invoice = world.invoice(NEXT, 'draft', 3 * world.rate - world.rate / 2)
    invoice.lessons.set(lessons)
    world.send(invoice)

    with mock.patch('billing.views.pre_billing.HelcimClient') as client, \
         mock.patch('billing.views.pre_billing.PreBillingEmailService.send_payment_request',
                    return_value=(True, 'sent')) as email:
        client.return_value.create_invoice.return_value = {
            'invoiceId': 2, 'invoiceNumber': 'y', 'token': 'tok2'}
        response = world._invoice_request(
            'post', 'management_pre_billing_remove_lesson', invoice, {'lesson_id': lessons[0].pk})

    assert response.status_code == 200, response.data
    amount = Decimal(response.data['amount'])
    assert amount == 2 * world.rate - world.rate / 2
    assert _helcim_total(client.return_value.create_invoice.call_args.kwargs) == amount
    assert email.call_args.args[4] == amount
    assert response.data['balance_owing'] == '0.00'


def test_sent_invoice_unchanged_by_later_row_edit(world):
    _earlier_lesson_owed(world)
    row, skipped = world.row(NEXT, day=10), world.row(NEXT, day=17)
    draft = world.draft()
    world.toggle('skip', draft, skipped)
    world.send(draft)
    sent = world.open(draft)
    assert Decimal(sent['balance_owing']) == world.rate
    assert [lesson['id'] for lesson in sent['excluded_lessons']] == [skipped.pk]
    assert sent['is_projected'] is True and sent['teacher_cancelled_dates'] == []

    row.status = 'teacher_cancelled'
    row.save()
    BatchLessonItem.objects.filter(pk=skipped.pk).update(
        status='confirmed', billing_excluded=False)
    world.post('waived_rollover', world.rate, source_batch_item=row)
    world.generate()

    after = world.open(draft)
    assert {k: v for k, v in after.items() if k != 'updated_at'} == {
        k: v for k, v in sent.items() if k != 'updated_at'}


def test_balance_owing_is_stored_when_part_of_the_month_was_already_charged(world):
    """Decision 4: amount minus the issued charges would give 0.00 here."""
    _earlier_lesson_owed(world)
    charged = world.row(NEXT, day=10)
    world.row(NEXT, day=17)
    world.post('waived_rollover', world.rate, source_batch_item=charged)
    world.post('lesson_charge', world.rate, source_batch_item=charged)
    draft = world.draft()

    _, helcim, _ = world.send(draft)

    sent = world.open(draft)
    assert Decimal(sent['amount']) == 2 * world.rate
    assert Decimal(sent['balance_owing']) == world.rate
    assert _helcim_total(helcim) == 2 * world.rate


def test_retry_of_an_unresolved_send_uses_what_the_claim_stored(world):
    row = world.row(NEXT)
    draft = world.draft()
    with mock.patch(HELCIM) as client:
        client.return_value.create_invoice.side_effect = HelcimAPIError('timeout')
        world._invoice_request('post', 'management_pre_billing_send', draft)
    draft.refresh_from_db()
    assert draft.status == 'sending'
    row.duration = row.duration * 2
    row.save()

    with mock.patch(HELCIM) as client, mock.patch(EMAIL, return_value=(True, 'sent')):
        client.return_value.get_invoice_by_number.return_value = None
        client.return_value.create_invoice.return_value = {
            'invoiceId': 1, 'invoiceNumber': 'x', 'token': 'tok'}
        assert world._invoice_request(
            'post', 'management_pre_billing_send', draft).status_code == 200

    assert _helcim_total(client.return_value.create_invoice.call_args.kwargs) == world.rate
    assert Decimal(world.open(draft)['amount']) == world.rate


def test_send_includes_a_schedule_added_after_the_draft(world):
    world.row(NEXT, day=10, start_time=time(9, 0))
    draft = world.draft()
    schedule = world.weekly()

    _, helcim, _ = world.send(draft)

    added = len(schedule.generate_lessons_for_month(NEXT.year, NEXT.month))
    assert len(helcim['line_items']) == 1 + added


def test_resend_email_repeats_what_was_issued(world):
    _earlier_lesson_owed(world)
    world.weekly()
    draft = world.draft()
    _, _, first = world.send(draft)
    BatchLessonItem.objects.filter(batch=world.month(NEXT)).delete()
    RecurringLessonsSchedule.objects.all().delete()

    with mock.patch('billing.views.pre_billing.PreBillingEmailService.send_payment_request',
                    return_value=(True, 'sent')) as again:
        response = world._invoice_request('post', 'management_pre_billing_resend_email', draft)

    assert response.status_code == 200
    assert again.call_args.args[4:6] == first.args[4:6]
    assert again.call_args.kwargs['balance_owing'] == world.rate


# ---------------------------------------------------------------------------
# Keeping rows in step with schedules, and the switch-over
# ---------------------------------------------------------------------------

def test_schedule_time_change_adds_no_second_row_for_past_lessons(world):
    """Decision 6: the lessons already held stay as they are."""
    schedule = world.weekly(start=LAST)
    world.open_month_as_teacher(LAST)
    ids = [r.pk for r in world.rows(LAST)]
    schedule.start_time = time(17, 0)
    schedule.save()

    world.open_month_as_teacher(LAST)

    assert [r.pk for r in world.rows(LAST)] == ids


def test_approved_month_gains_no_rows(world):
    """Decision 6."""
    world.month(NEXT, 'approved')
    world.weekly()

    world.open_month_as_teacher(NEXT)

    assert world.rows() == []


def test_schedule_length_change_updates_open_future_rows_not_edited_ones(world):
    """Decision 7."""
    schedule = world.weekly()
    world.draft()
    edited, *others = world.rows()
    edited.duration = Decimal('0.50')
    edited.save()

    response = world.mgmt.put(
        reverse('recurring_schedule_detail',
                kwargs={'student_id': world.student.pk, 'schedule_id': schedule.pk}),
        {'duration': '1.50'}, format='json')

    assert response.status_code == 200, response.data
    assert [r.duration for r in world.rows()] == (
        [Decimal('0.50')] + [Decimal('1.50')] * len(others))


def test_dates_skipped_the_old_way_become_locked_rows_once(world):
    """Decision 9: on the draft being generated and on an earlier paid invoice."""
    this_dates = world.weekly(start=THIS).generate_lessons_for_month(THIS.year, THIS.month)
    paid = world.invoice(
        THIS, 'paid', world.rate, excluded_dates=[d.isoformat() for d in this_dates[1:]])
    world.post('pre_billing_payment', world.rate, source_invoice=paid)

    draft = world.draft()

    assert [r.scheduled_date for r in world.rows(THIS) if r.billing_excluded] == this_dates[1:]
    assert world.open(draft)['balance_owing'] == '0.00'
    paid.refresh_from_db()
    assert paid.excluded_dates == []
    assert world.open(paid)['excluded_dates'] == [d.isoformat() for d in this_dates[1:]]


def test_old_skips_in_an_approved_month_stay_as_they_were(world):
    """Decision 9: that month was charged and paid."""
    world.weekly(start=THIS)
    world.open_month_as_teacher(THIS)
    row = world.rows(THIS)[0]
    world.month(THIS, 'approved')
    world.invoice(THIS, 'paid', world.rate, excluded_dates=[row.scheduled_date.isoformat()])
    status = row.status

    world.draft()

    row.refresh_from_db()
    assert (row.status, row.billing_excluded) == (status, False)


def test_earlier_month_never_opened_by_the_teacher_is_created(world):
    """Decision 10: otherwise its payment looks like spare credit."""
    schedule = world.weekly(start=THIS)
    held = len(schedule.generate_lessons_for_month(THIS.year, THIS.month))
    world.paid_invoice(THIS, held * world.rate)

    view = world.open(world.draft())

    assert len(world.rows(THIS)) == held
    assert Decimal(view['amount']) == len(view['lessons']) * world.rate


def test_draft_made_from_lesson_records_converts_on_generate(world):
    """Decision 11."""
    row = world.row(THIS)
    old_lesson = Lesson.objects.filter(student=world.student).first()
    draft = world.invoice(THIS, 'draft', world.rate)
    draft.lessons.add(old_lesson)
    assert [line['id'] for line in world.open(draft)['lessons']] == [old_lesson.pk]

    world.generate(THIS)

    assert not draft.lessons.exists()
    assert [line['id'] for line in world.open(draft)['lessons']] == [row.pk]

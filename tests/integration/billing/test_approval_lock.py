"""
MAP-439 — approving a teacher's Monthly Invoice takes the month's lock.

Apart from the last test, every test runs two or three requests at the same
moment, each on a database connection of its own (Postgres, real commits).
Nothing is timed with a sleep:

- A request "in progress" has run to its end inside a transaction that stays
  open, so everything it locked stays locked until the test lets it commit.
- An approval "between two rows" waits for a row that another connection
  holds, after it has locked the month and read the rows.
- A request "waits" when Postgres reports its session as waiting for a lock.

A request that waited for an approval must get the answer an approved month
gives. The tests send the same request once more afterwards and compare.

The month is the one being invoiced (`NEXT`), so the family's invoice is still
a draft and Skip is allowed. Prices come from the school's settings.
"""
import threading
import time as clock

import pytest
from django.db import connection, transaction
from django.urls import reverse
from rest_framework.test import APIClient

from billing.models import (
    BatchLessonItem,
    BillableContact,
    CreditTransaction,
    Lesson,
    MonthlyInvoiceBatch,
    RecurringLessonsSchedule,
    StudentInvoice,
)
from billing.services.lesson_rows import MONTH_APPROVED_ERROR
from tests.integration.billing.test_lesson_rows_truth import LAST, NEXT, THIS, World

WAIT = 20  # seconds before a stuck thread or a missing wait fails the test
NOT_SUBMITTED = {'error': 'Batch must be in submitted status'}


class _Session:
    """`fn` on a thread of its own, so on a database connection of its own."""

    def __init__(self, fn, hold):
        self._result = self._error = None
        self._ran, self._go_on = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._run, args=(fn, hold))
        self._thread.start()
        if hold:
            assert self._ran.wait(WAIT), 'the held request never returned'

    def _run(self, fn, hold):
        try:
            if hold:
                # The request's own transaction is a savepoint of this one:
                # what it locked stays locked until finish().
                with transaction.atomic():
                    self._result = fn()
                    self._ran.set()
                    self._go_on.wait(WAIT)
            else:
                self._result = fn()
        except Exception as exc:  # noqa: BLE001 — raised again in finish()
            self._error = exc
        finally:
            self._ran.set()
            connection.close()

    def let_go(self):
        self._go_on.set()

    def join(self):
        self._thread.join(WAIT)

    def finish(self):
        """Let a held transaction commit, then return what `fn` returned."""
        self.let_go()
        self.join()
        assert not self._thread.is_alive(), 'the request never finished'
        if self._error is not None:
            raise self._error
        return self._result


@pytest.fixture
def session():
    """
    session(fn) starts fn on a connection of its own. With hold=True the call
    returns once fn has run, and fn's transaction stays open until .finish().
    """
    started = []

    def start(fn, hold=False):
        started.append(_Session(fn, hold))
        return started[-1]

    yield start
    # A failed assertion must not leave a lock behind: the database is
    # flushed after the test.
    for one in started:
        one.let_go()
    for one in started:
        one.join()


@pytest.fixture
def world(school, school_settings, teacher_user, management_user):
    return World(school, school_settings, teacher_user, management_user)


def _wait_until_blocked(count):
    """Return once `count` sessions of this database wait for a lock."""
    deadline = clock.monotonic() + WAIT
    while clock.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT count(*) FROM pg_stat_activity '
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0] >= count:
                return
        clock.sleep(0.02)
    pytest.fail(f'{count} session(s) should be waiting for a lock')


# ---------------------------------------------------------------------------
# Requests. A client per call: each thread needs its own.
# ---------------------------------------------------------------------------

def _manager(world):
    client = APIClient()
    client.force_authenticate(world.manager)
    return client


def _approve(world, batch):
    return _manager(world).post(
        reverse('management_approve_batch', kwargs={'batch_id': batch.pk}))


def _reject(world, batch):
    return _manager(world).post(
        reverse('management_reject_batch', kwargs={'batch_id': batch.pk}),
        {'rejection_reason': 'Two lessons are missing'}, format='json')


def _skip(world, draft, row):
    return _manager(world).post(
        reverse('management_pre_billing_skip_date', kwargs={'invoice_id': draft.pk}),
        {'date': row.scheduled_date.isoformat(), 'lesson_id': row.pk}, format='json')


def _cancel_one(world, batch, row):
    """Invoice Review, one lesson: management sets it to cancelled."""
    return _manager(world).patch(
        reverse('management_edit_lesson_notes',
                kwargs={'batch_id': batch.pk, 'item_id': row.pk}),
        {'status': 'cancelled', 'cancellation_reason': 'Family away'}, format='json')


def _cancel_many(world, batch, row):
    """Invoice Review, the bulk action."""
    return _manager(world).put(
        reverse('management_batch_lesson_items_bulk', kwargs={'batch_id': batch.pk}),
        {'item_ids': [row.pk], 'status': 'cancelled', 'cancellation_reason': 'Family away'},
        format='json')


def _rate_modal(world, rate):
    return _manager(world).patch(
        reverse('management_teacher_detail', kwargs={'pk': world.teacher.pk}),
        {'hourly_rate': str(rate), 'apply_to_schedules': True}, format='json')


def _edit_teacher_form(world, rate):
    return _manager(world).put(
        reverse('management_update_teacher', kwargs={'pk': world.teacher.pk}),
        {'hourly_rate': str(rate), 'apply_to_schedules': True}, format='json')


def _add_lesson(world, row):
    """The family page, Add lesson (MAP-401): one more lesson in the row's month."""
    return _manager(world).post(
        reverse('management_batch_item_one_off'),
        {'student': world.student.pk, 'teacher': world.teacher.pk,
         'scheduled_date': row.scheduled_date.replace(day=24).isoformat(),
         'start_time': '10:00', 'duration': '0.50', 'lesson_type': 'online'},
        format='json')


def _change_length(world, row):
    """The family page, Change length (MAP-401)."""
    return _manager(world).patch(
        reverse('management_batch_item_length', kwargs={'item_id': row.pk}),
        {'duration': '0.25'}, format='json')


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

def _submitted_month(world, **row):
    """
    Two lessons of one student in a submitted month and a wallet that covers
    both. Returns (batch, first row, second row).
    """
    first, second = world.row(NEXT, day=10, **row), world.row(NEXT, day=17, **row)
    world.paid_invoice(LAST, first.calculate_student_charge() + second.calculate_student_charge())
    return world.month(NEXT, 'submitted'), first, second


def _charges(row):
    """What the wallet paid for the row."""
    return list(
        CreditTransaction.objects
        .filter(type='lesson_charge', source_batch_item=row)
        .values_list('amount', flat=True)
    )


def _as_saved(row):
    """The row's billing facts as the database has them now."""
    return BatchLessonItem.objects.values(
        'status', 'billing_excluded', 'cancellation_reason', 'scheduled_date',
        'duration', 'lesson_type', 'teacher_rate', 'student_rate',
    ).get(pk=row.pk)


# ---------------------------------------------------------------------------
# The four cases of the ticket
# ---------------------------------------------------------------------------

@pytest.mark.django_db(transaction=True)
def test_approval_waits_for_a_skip_in_progress_and_charges_the_changed_rows(world, session):
    """Requirement 2: the Skip started first, so the approval charges without that lesson."""
    batch, first, second = _submitted_month(world)
    draft = world.draft()
    price = first.calculate_student_charge()
    balance = world.account().balance

    skip = session(lambda: _skip(world, draft, second), hold=True)
    approval = session(lambda: _approve(world, batch))
    _wait_until_blocked(1)
    skipped, approved = skip.finish(), approval.finish()

    assert skipped.status_code == 200, skipped.content
    assert approved.status_code == 200, approved.content
    invoice = StudentInvoice.objects.get(batch=batch)
    assert list(invoice.lesson_items.all()) == [first]
    assert (_charges(first), _charges(second)) == ([price], [])
    assert BatchLessonItem.objects.get(pk=second.pk).created_lesson is None
    assert world.account().balance == balance - price


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('approval_is', ['finished_not_committed', 'between_two_rows'])
def test_skip_started_during_approval_is_refused_and_changes_nothing(world, session, approval_is):
    """Requirement 3: the Skip waits, then gets the answer of an approved month."""
    batch, first, second = _submitted_month(world)
    draft = world.draft()
    price = second.calculate_student_charge()
    balance = world.account().balance
    row = _as_saved(second)

    if approval_is == 'finished_not_committed':
        approval = session(lambda: _approve(world, batch), hold=True)
        skip = session(lambda: _skip(world, draft, second))
        _wait_until_blocked(1)
    else:
        # The approval has locked the month and read both rows, and waits to
        # write the first one. The Skip is for the second.
        first_row = session(
            lambda: BatchLessonItem.objects.select_for_update().get(pk=first.pk), hold=True)
        approval = session(lambda: _approve(world, batch))
        _wait_until_blocked(1)
        skip = session(lambda: _skip(world, draft, second))
        _wait_until_blocked(2)
        first_row.finish()
    approved, skipped = approval.finish(), skip.finish()

    assert approved.status_code == 200, approved.content
    afterwards = _skip(world, draft, second)
    assert (skipped.status_code, skipped.data) == (400, afterwards.data)
    assert _as_saved(second) == row
    assert _charges(second) == [price]
    assert world.account().balance == balance - 2 * price


@pytest.mark.django_db(transaction=True)
def test_two_approvals_at_once_charge_the_wallets_once(world, session):
    """Requirements 1 and 4: one approval succeeds, the other is refused."""
    batch, first, second = _submitted_month(world)
    price = first.calculate_student_charge()
    balance = world.account().balance
    lessons = Lesson.objects.count()

    # Both approvals have read the month as submitted and wait for its lock.
    month = session(
        lambda: MonthlyInvoiceBatch.objects.select_for_update().get(pk=batch.pk), hold=True)
    approvals = [session(lambda: _approve(world, batch)) for _ in range(2)]
    _wait_until_blocked(2)
    month.finish()
    approved, refused = sorted(
        (approval.finish() for approval in approvals), key=lambda r: r.status_code)

    assert approved.status_code == 200, approved.content
    assert (refused.status_code, refused.data) == (400, NOT_SUBMITTED)
    assert StudentInvoice.objects.filter(batch=batch).count() == 1
    assert Lesson.objects.count() == lessons + 2
    assert (_charges(first), _charges(second)) == ([price], [price])
    assert world.account().balance == balance - 2 * price


@pytest.mark.django_db(transaction=True)
def test_approval_of_a_month_rejected_meanwhile_writes_nothing(world, session):
    """Requirement 1: the status is read again under the lock."""
    batch, first, second = _submitted_month(world)
    balance = world.account().balance
    lessons, ledger = Lesson.objects.count(), CreditTransaction.objects.count()
    rows = [_as_saved(first), _as_saved(second)]

    reject = session(lambda: _reject(world, batch), hold=True)
    approval = session(lambda: _approve(world, batch))
    _wait_until_blocked(1)
    rejected, approved = reject.finish(), approval.finish()

    assert rejected.status_code == 200, rejected.content
    assert (approved.status_code, approved.data) == (400, NOT_SUBMITTED)
    assert MonthlyInvoiceBatch.objects.get(pk=batch.pk).status == 'draft'
    assert not StudentInvoice.objects.exists()
    assert (Lesson.objects.count(), CreditTransaction.objects.count()) == (lessons, ledger)
    assert world.account().balance == balance
    assert [_as_saved(first), _as_saved(second)] == rows
    assert not BatchLessonItem.objects.filter(created_lesson__isnull=False).exists()


@pytest.mark.django_db(transaction=True)
def test_approval_of_a_month_deleted_meanwhile_is_not_found(world, session):
    """Read again under the lock and gone: the answer of a month that does not exist."""
    batch, first, second = _submitted_month(world)
    lessons, ledger = Lesson.objects.count(), CreditTransaction.objects.count()

    deletion = session(
        lambda: MonthlyInvoiceBatch.objects.select_for_update().get(pk=batch.pk).delete(),
        hold=True)
    approval = session(lambda: _approve(world, batch))
    _wait_until_blocked(1)
    deletion.finish()
    approved = approval.finish()

    afterwards = _approve(world, batch)
    assert (approved.status_code, approved.data) == (404, afterwards.data)
    assert not StudentInvoice.objects.exists()
    assert (Lesson.objects.count(), CreditTransaction.objects.count()) == (lessons, ledger)


# ---------------------------------------------------------------------------
# The other writers of a submitted month's rows
# ---------------------------------------------------------------------------

EDITS = pytest.mark.parametrize('cancel', [_cancel_one, _cancel_many])


@pytest.mark.django_db(transaction=True)
@EDITS
def test_management_edit_started_during_approval_is_refused_and_changes_nothing(
    world, session, cancel,
):
    """Requirement 3, Invoice Review: single edit and bulk action."""
    batch, first, second = _submitted_month(world)
    price = second.calculate_student_charge()
    row = _as_saved(second)

    approval = session(lambda: _approve(world, batch), hold=True)
    edit = session(lambda: cancel(world, batch, second))
    _wait_until_blocked(1)
    approved, edited = approval.finish(), edit.finish()

    assert approved.status_code == 200, approved.content
    afterwards = cancel(world, batch, second)
    assert (edited.status_code, edited.data) == (400, afterwards.data)
    assert _as_saved(second) == row
    assert _charges(second) == [price]


@pytest.mark.django_db(transaction=True)
@EDITS
def test_approval_charges_from_a_management_edit_in_progress(world, session, cancel):
    """Requirement 2, Invoice Review: the edit started first."""
    batch, first, second = _submitted_month(world)
    price = first.calculate_student_charge()
    balance = world.account().balance

    edit = session(lambda: cancel(world, batch, second), hold=True)
    approval = session(lambda: _approve(world, batch))
    _wait_until_blocked(1)
    edited, approved = edit.finish(), approval.finish()

    assert edited.status_code == 200, edited.content
    assert approved.status_code == 200, approved.content
    assert _as_saved(second)['status'] == 'cancelled'
    assert (_charges(first), _charges(second)) == ([price], [])
    assert world.account().balance == balance - price


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('trial_month', [NEXT, THIS], ids=['same_month', 'another_month'])
def test_trial_lesson_added_during_approval_is_refused(world, session, trial_month):
    """
    Requirement 3, trial lesson. The approved month holds the student's
    automatic trial with this teacher: a trial lesson entered for that month is
    refused because the month is approved, and one for another month because
    the automatic trial is now final.
    """
    teacher = world.add_teacher('two')
    batch = MonthlyInvoiceBatch.objects.create(
        teacher=teacher, school=world.school, month=NEXT.month, year=NEXT.year,
        status='submitted')
    automatic = world.row(NEXT, day=10, batch=batch, status='trial')

    def add_trial():
        return _manager(world).post(
            reverse('management_student_trial_lesson', kwargs={'student_id': world.student.pk}),
            {'teacher': teacher.pk, 'date': trial_month.replace(day=5).isoformat(),
             'start_time': '16:00:00', 'duration': '0.50', 'lesson_type': 'online'},
            format='json')

    approval = session(lambda: _approve(world, batch), hold=True)
    trial = session(add_trial)
    _wait_until_blocked(1)
    approved, added = approval.finish(), trial.finish()

    assert approved.status_code == 200, approved.content
    afterwards = add_trial()
    assert (added.status_code, added.data) == (400, afterwards.data)
    assert list(BatchLessonItem.objects.filter(student=world.student)) == [automatic]
    assert _as_saved(automatic)['status'] == 'trial'
    assert list(MonthlyInvoiceBatch.objects.filter(teacher=teacher)) == [batch]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('apply_rate', [_rate_modal, _edit_teacher_form])
def test_rate_applied_during_approval_leaves_the_approved_month_alone(
    world, session, apply_rate,
):
    """Requirement 3, teacher rate with "apply to schedules": both routes."""
    paid = world.teacher.hourly_rate
    batch, first, second = _submitted_month(world, lesson_type='in_person', teacher_rate=paid)

    approval = session(lambda: _approve(world, batch), hold=True)
    rate = session(lambda: apply_rate(world, paid + 5))
    _wait_until_blocked(1)
    approved, applied = approval.finish(), rate.finish()

    assert approved.status_code == 200, approved.content
    assert applied.status_code == 200, applied.content
    assert [r.teacher_rate for r in world.rows()] == [paid, paid]
    assert [r.created_lesson.teacher_rate for r in world.rows()] == [paid, paid]
    world.teacher.refresh_from_db()
    assert world.teacher.hourly_rate == paid + 5


@pytest.mark.django_db(transaction=True)
def test_schedule_deleted_during_approval_leaves_the_approved_month_alone(world, session):
    """Requirement 3, schedule delete: it removes future lessons of open months only."""
    schedule = world.weekly()
    held = len(schedule.generate_lessons_for_month(NEXT.year, NEXT.month))
    world.paid_invoice(LAST, held * world.rate)
    world.draft()
    batch = world.month(NEXT, 'submitted')
    rows = world.rows()

    approval = session(lambda: _approve(world, batch), hold=True)
    delete = session(lambda: _manager(world).delete(world.schedule_url(schedule)))
    _wait_until_blocked(1)
    approved, deleted = approval.finish(), delete.finish()

    assert approved.status_code == 200, approved.content
    assert deleted.status_code == 200, deleted.content
    assert not RecurringLessonsSchedule.objects.filter(pk=schedule.pk).exists()
    assert len(rows) == held and world.rows() == rows
    assert [_charges(row) for row in rows] == [[row.calculate_student_charge()] for row in rows]


@pytest.mark.django_db(transaction=True)
def test_two_deletes_of_one_schedule_at_once_delete_it_once(world, session):
    """The schedule is locked first: the second delete waits and finds it gone."""
    schedule = world.weekly()
    world.draft()
    assert world.rows()

    def delete():
        return _manager(world).delete(world.schedule_url(schedule))

    # Both deletes have found the schedule and wait for its lock.
    held = session(
        lambda: RecurringLessonsSchedule.objects.select_for_update().get(pk=schedule.pk),
        hold=True)
    deletes = [session(delete) for _ in range(2)]
    _wait_until_blocked(2)
    held.finish()
    deleted, refused = sorted((d.finish() for d in deletes), key=lambda r: r.status_code)

    afterwards = delete()
    assert deleted.status_code == 200, deleted.content
    assert (refused.status_code, refused.data) == (404, afterwards.data)
    assert world.rows() == []


@pytest.mark.django_db(transaction=True)
def test_old_skipped_date_moved_during_approval_leaves_the_approved_month_alone(world, session):
    """
    A draft that still lists a skipped date the old way (before MAP-400) turns
    it into a skipped row when the draft is opened. Opened while the month is
    being approved, it waits and leaves the row as approved and charged.
    """
    ended = world.weekly(is_active=False)
    batch, first, second = _submitted_month(world, recurring_schedule=ended, is_one_off=False)
    draft = world.invoice(
        NEXT, 'draft', first.calculate_student_charge(),
        excluded_dates=[second.scheduled_date.isoformat()])
    price = second.calculate_student_charge()
    row = _as_saved(second)

    first_row = session(
        lambda: BatchLessonItem.objects.select_for_update().get(pk=first.pk), hold=True)
    approval = session(lambda: _approve(world, batch))
    _wait_until_blocked(1)
    opened = session(lambda: _manager(world).get(
        reverse('management_pre_billing_detail', kwargs={'invoice_id': draft.pk})))
    _wait_until_blocked(2)
    first_row.finish()

    assert approval.finish().status_code == 200
    assert opened.finish().status_code == 200
    assert _as_saved(second) == row
    assert _charges(second) == [price]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('edit', [_add_lesson, _change_length])
def test_family_page_edit_started_during_approval_is_refused_and_changes_nothing(
    world, session, edit,
):
    """
    MAP-401, Add lesson and Change length on the family page. Each takes the
    month's lock before it reads or writes a row, so it waits for the approval
    and then gets the sentence of an approved month.
    """
    batch, first, second = _submitted_month(world)
    world.draft()
    price = second.calculate_student_charge()
    balance = world.account().balance
    row, rows = _as_saved(second), BatchLessonItem.objects.count()

    approval = session(lambda: _approve(world, batch), hold=True)
    edited = session(lambda: edit(world, second))
    _wait_until_blocked(1)
    approved, refused = approval.finish(), edited.finish()

    assert approved.status_code == 200, approved.content
    afterwards = edit(world, second)
    assert (refused.status_code, refused.data) == (400, {'error': MONTH_APPROVED_ERROR})
    assert afterwards.data == refused.data
    assert BatchLessonItem.objects.count() == rows
    assert _as_saved(second) == row
    assert _charges(second) == [price]
    assert world.account().balance == balance - 2 * price


# ---------------------------------------------------------------------------
# One approval alone
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_one_approval_alone_gets_the_same_answers_in_the_same_order(world):
    """
    Requirement 6. The contact check moved under the lock; for one request the
    answers and their order are as before: not found, then the status, then
    the contacts, then the approval.
    """
    batch, first, second = _submitted_month(world)
    contact = BillableContact.objects.get(student=world.student)
    contact.is_primary = False
    contact.save()
    lessons = Lesson.objects.count()

    world.month(NEXT, 'draft')
    assert _approve(world, MonthlyInvoiceBatch(pk=batch.pk + 1)).status_code == 404
    not_submitted = _approve(world, batch)
    assert (not_submitted.status_code, not_submitted.data) == (400, NOT_SUBMITTED)

    world.month(NEXT, 'submitted')
    incomplete = _approve(world, batch)
    assert incomplete.status_code == 400
    assert incomplete.data['error'] == 'Cannot approve batch - incomplete student data'
    assert [e['student_id'] for e in incomplete.data['validation_errors']] == [world.student.pk]
    assert MonthlyInvoiceBatch.objects.get(pk=batch.pk).status == 'submitted'
    assert Lesson.objects.count() == lessons and not StudentInvoice.objects.exists()

    contact.is_primary = True
    contact.save()
    approved = _approve(world, batch)
    assert (approved.status_code, approved.data) == (
        200, {'status': 'approved', 'batch_id': batch.pk, 'invoice_count': 1})
    again = _approve(world, batch)
    assert (again.status_code, again.data) == (400, NOT_SUBMITTED)

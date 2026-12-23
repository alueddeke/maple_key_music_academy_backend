"""
The teacher's rows are the one list of lessons (MAP-400).

A family's draft invoice is a view of that student's BatchLessonItem rows for
the month, across all teachers. Nothing here keeps a second copy:

  which lessons exist   -> BatchLessonItem (synced from the schedules, or
                           added by hand: is_one_off)
  what a lesson costs   -> BatchLessonItem.calculate_student_charge: its
                           price_override, else student_rate × duration
  is a lesson skipped   -> BatchLessonItem.billing_excluded
  what a lesson took    -> its `lesson_charge` ledger rows
  what an invoice got   -> its `pre_billing_payment` / `reversal` ledger rows

Reading functions never write. Writing functions are: ensure_month_rows,
sync_student_months, refresh_draft, skip_lesson, restore_lesson,
add_one_off_lesson, change_lesson_length, release_lock_on_edit,
follow_schedule_duration, follow_schedule_type, land_moved_lessons,
store_draft_amounts.

Lock order of management's edits to a draft (Skip, Restore, Add lesson,
Change length): the family invoice, then the teacher's Monthly Invoice, then
the row. The month's status is read under its lock, so an approved month is
never written.

Applies to students on Student Billing. Students who are off keep the
schedule projection (invoice_sending.projected_items).
"""
import calendar
import logging
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Case, DecimalField, F, Min, Q, Sum, When
from django.utils import timezone

from ..models import (
    BatchLessonItem,
    CreditTransaction,
    Lesson,
    MonthlyInvoiceBatch,
    PreBillingInvoice,
    RecurringLessonsSchedule,
    StudentCreditAccount,
)
from .rates import resolve_rates

logger = logging.getLogger(__name__)
User = get_user_model()

# The school's calendar date (TIME_ZONE is UTC; MAP-312 owner ruling).
SCHOOL_TZ = ZoneInfo('America/Toronto')

ZERO = Decimal('0.00')
CENT = Decimal('0.01')

CHARGED_STATUSES = ('confirmed', 'completed', 'forfeited')
NOT_HELD_STATUSES = ('waived', 'teacher_cancelled', 'cancelled')
# A lesson that did not take place, charged or not. A move to another teacher
# keeps the mark (MAP-426).
KEPT_ON_TEACHER_MOVE = NOT_HELD_STATUSES + ('forfeited',)
# A Monthly Invoice a schedule edit may still change (MAP-426).
OPEN_MONTH_STATUSES = ('draft', 'submitted')
# An invoice the family has, or may have ('sending' = Helcim may hold it).
ISSUED_STATUSES = ('sending', 'sent', 'adjusted', 'paid')
UNPAID_STATUSES = ('sending', 'sent', 'adjusted')

SKIPPED_REASON = 'Student cancellation — not billed (left off the family invoice)'
LOCKED_FOR_TEACHER_ERROR = (
    "This lesson was left off the family's invoice by management. "
    'Ask management to change it.'
)
# One sentence for every management edit of a draft's lessons (MAP-401,
# Requirement 9). An approved month was charged to the wallet: a change is a
# month-end exception now.
MONTH_APPROVED_ERROR = (
    "This teacher's month is already approved — use Mark Exceptions on Payroll."
)
NOT_ON_INVOICE_ERROR = 'Lesson is not on this invoice'
SLOT_TAKEN_ERROR = (
    'This student already has a lesson at that date and time with this teacher.'
)


def _school_today():
    return timezone.localdate(timezone=SCHOOL_TZ)


class LessonLocked(Exception):
    """A teacher write reached a row management left off the family's invoice."""

    def __init__(self):
        super().__init__(LOCKED_FOR_TEACHER_ERROR)


class LessonToggleError(Exception):
    """
    A management edit of a draft's lessons (Skip, Restore, Add lesson, Change
    length) does not apply; the text is for management.
    """


# ---------------------------------------------------------------------------
# Reading the rows
# ---------------------------------------------------------------------------

def reads_rows(invoice):
    """
    True when this invoice is billed from the teacher's rows. False for a
    student who is off Student Billing, and for a draft made from Lesson
    records before MAP-400 (Generate Drafts converts it).
    """
    return invoice.student.student_billing_enabled and not invoice.lessons.exists()


def _month_rows(student, school, year, month):
    return (
        BatchLessonItem.objects
        .filter(student=student, batch__school=school, batch__year=year, batch__month=month)
        .select_related('batch__teacher')
        .order_by('scheduled_date', 'start_time', 'id')
    )


def billable_rows(student, school, year, month):
    """The lines of a draft: this student's charged rows of the month, all teachers."""
    return list(_month_rows(student, school, year, month).filter(status__in=CHARGED_STATUSES))


def excluded_rows(student, school, year, month):
    """Lessons management skipped in the month."""
    return list(_month_rows(student, school, year, month).filter(billing_excluded=True))


def teacher_cancelled_dates(student, school, year, month):
    """Sorted unique ISO dates of rows not held and not skipped by management."""
    rows = _month_rows(student, school, year, month).filter(
        status__in=NOT_HELD_STATUSES, billing_excluded=False,
    )
    return sorted({row.scheduled_date.isoformat() for row in rows})


def row_price(row):
    """What the row costs the family, in cents as the ledger stores it."""
    return row.calculate_student_charge().quantize(CENT, rounding=ROUND_HALF_UP)


def row_line(row):
    """One invoice line, in the API's `lessons` shape. The id is the row's."""
    return {
        'id': row.id,
        'scheduled_date': row.scheduled_date.isoformat(),
        'duration': str(row.duration),
        'student_rate': str(row.student_rate),
        'charge': str(row_price(row)),
        'teacher_name': row.batch.teacher.get_full_name(),
    }


def excluded_lesson(row):
    """One skipped lesson, in the API's `excluded_lessons` shape."""
    line = row_line(row)
    return {key: line[key] for key in ('id', 'scheduled_date', 'duration', 'teacher_name')}


# ---------------------------------------------------------------------------
# The amount
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AmountDue:
    """The four figures an amount is made of. Each comes from one record."""
    this_month: Decimal         # rows of the month, minus what the ledger took
    earlier_uncharged: Decimal  # the same for earlier billed months
    wallet: Decimal             # StudentCreditAccount.balance
    outstanding: Decimal        # asked for on earlier invoices, not received

    @property
    def _earlier_net(self):
        return self.earlier_uncharged - self.wallet - self.outstanding

    @property
    def amount(self):
        return max(ZERO, self.this_month + self._earlier_net)

    @property
    def balance_owing(self):
        """Owed from earlier lessons. Already part of `amount`."""
        return max(ZERO, self._earlier_net)


def _uncharged(rows):
    """Σ price − Σ lesson_charge over the rows. `shortfall` rows moved no money."""
    rows = list(rows)
    taken = CreditTransaction.objects.filter(
        type='lesson_charge', source_batch_item__in=[row.pk for row in rows],
    ).aggregate(total=Sum('amount'))['total'] or ZERO
    return sum((row_price(row) for row in rows), ZERO) - taken


def first_billed_month(student, school):
    """
    First day of the first month this student was invoiced for, or None.
    Lessons before it were billed by hand and are never billed again (12A).
    """
    return PreBillingInvoice.objects.filter(
        student=student, school=school, status__in=ISSUED_STATUSES,
    ).aggregate(first=Min('period_start'))['first']


def _earlier_rows(student, school, period_start):
    first = first_billed_month(student, school)
    if first is None:
        return []
    return (
        BatchLessonItem.objects
        .filter(student=student, batch__school=school, status__in=CHARGED_STATUSES)
        .filter(
            Q(batch__year__gt=first.year)
            | Q(batch__year=first.year, batch__month__gte=first.month),
        )
        .filter(
            Q(batch__year__lt=period_start.year)
            | Q(batch__year=period_start.year, batch__month__lt=period_start.month),
        )
    )


def _credited(invoice):
    """Payments on this invoice that are still credited: payments − reversals."""
    source = Q(source_invoice=invoice)
    if invoice.helcim_invoice_number:
        source |= Q(source_event__invoice_id=invoice.helcim_invoice_number)
    return CreditTransaction.objects.filter(
        source, type__in=('pre_billing_payment', 'reversal'),
    ).aggregate(total=Sum(
        Case(
            When(type='reversal', then=-F('amount')),
            default=F('amount'),
            output_field=DecimalField(max_digits=10, decimal_places=2),
        ),
    ))['total'] or ZERO


def _outstanding(student, school, period_start):
    """What earlier unpaid invoices still ask for; a part payment is in the wallet."""
    invoices = PreBillingInvoice.objects.filter(
        student=student, school=school,
        status__in=UNPAID_STATUSES, period_start__lt=period_start,
    )
    return sum((max(ZERO, inv.amount - _credited(inv)) for inv in invoices), ZERO)


def amount_due(student, school, period_start, rows=None):
    """
    What the student's invoice for the month asks for, with its parts. Reads
    only. Pass the month's billable_rows as `rows` when the same rows are also
    shown or issued, so the lines and the amount cannot come from two reads.
    """
    if rows is None:
        rows = billable_rows(student, school, period_start.year, period_start.month)
    wallet = StudentCreditAccount.objects.filter(
        student=student, school=school,
    ).values_list('balance', flat=True).first()
    return AmountDue(
        this_month=_uncharged(rows),
        earlier_uncharged=_uncharged(_earlier_rows(student, school, period_start)),
        wallet=wallet if wallet is not None else ZERO,
        outstanding=_outstanding(student, school, period_start),
    )


def balance_owing(student, school, period_start):
    """Owed from lessons before the month, after wallet and unpaid invoices."""
    return amount_due(student, school, period_start).balance_owing


# ---------------------------------------------------------------------------
# Keeping the rows in step with the schedules
# ---------------------------------------------------------------------------

def ensure_month_rows(teacher, school, year, month):
    """
    Get or create the teacher's Monthly Invoice for the month and add the
    schedule's missing lessons. Returns (batch, created).

    Runs every time the month is opened, by anyone, so a schedule added later
    still appears. Existing rows are never changed. Rules:
      - A moved row (MAP-263) stands for the slot it came from, the same key
        as reconcile_open_batches_for_student.
      - A schedule that already has rows in the month only gains future dates:
        when its day or time changes, the lessons already held stay as they are.
      - An approved month is closed and gains nothing.
    The batch row is locked while adding, so two opens never add a lesson twice.
    """
    with transaction.atomic():
        batch, created = MonthlyInvoiceBatch.objects.get_or_create(
            teacher=teacher,
            school=school,
            month=month,
            year=year,
            defaults={'status': 'draft'},
        )
        batch = MonthlyInvoiceBatch.objects.select_for_update().get(pk=batch.pk)
        if batch.status != 'approved':
            _add_missing_rows(batch)
    return batch, created


def _add_missing_rows(batch):
    today = _school_today()
    started_schedules = set(
        BatchLessonItem.objects
        .filter(
            batch__year=batch.year, batch__month=batch.month,
            recurring_schedule__isnull=False,
        )
        .values_list('recurring_schedule_id', flat=True)
    )
    # Students already given their automatic trial in this run.
    trial_students = set()

    for lesson in batch.get_scheduled_lessons_data():
        slot_date, slot_time = lesson['scheduled_date'], lesson['start_time']
        student = lesson['student']
        if lesson['recurring_schedule'].pk in started_schedules and slot_date <= today:
            continue
        if BatchLessonItem.objects.filter(
            Q(original_scheduled_date=slot_date, original_start_time=slot_time)
            | Q(
                original_scheduled_date__isnull=True,
                scheduled_date=slot_date,
                start_time=slot_time,
            ),
            batch=batch,
            student=student,
        ).exists():
            continue

        # Only the very first lesson of a student with no history is a trial.
        item_status = lesson['status']
        if (
            student.id not in trial_students
            and not Lesson.objects.filter(student=student).exists()
            and not BatchLessonItem.objects.filter(student=student).exists()
        ):
            item_status = 'trial'
            trial_students.add(student.id)

        BatchLessonItem.objects.create(
            batch=batch,
            student=student,
            scheduled_date=slot_date,
            start_time=slot_time,
            duration=lesson['duration'],
            lesson_type=lesson['lesson_type'],
            teacher_rate=lesson['teacher_rate'],
            student_rate=lesson['student_rate'],
            status=item_status,
            recurring_schedule=lesson['recurring_schedule'],
            is_one_off=False,
        )


def _months(first, last):
    year, month = first.year, first.month
    while (year, month) <= (last.year, last.month):
        yield year, month
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def sync_student_months(student, school, period_start, synced=None):
    """
    Make the rows this student's invoice for the month is read from exist: the
    month itself, and earlier months back to the first one invoiced, because
    the amount counts their uncharged lessons.

    `synced` is an optional set of (teacher_id, year, month) already done, so a
    run over many students syncs each teacher's month once.
    """
    synced = set() if synced is None else synced
    if User.objects.billable_students(school).filter(pk=student.pk).exists():
        _ensure_student_months(student, school, period_start, synced)
    _move_old_skips_to_rows(student, school, period_start)


def _ensure_student_months(student, school, period_start, synced):
    first = first_billed_month(student, school)
    start = min(first, period_start) if first is not None else period_start
    schedules = list(
        RecurringLessonsSchedule.objects
        .filter(student=student, school=school, is_active=True)
        .select_related('teacher')
        .order_by('teacher_id', 'id')
    )
    for year, month in _months(start, period_start):
        for schedule in schedules:
            key = (schedule.teacher_id, year, month)
            if key in synced or not schedule.generate_lessons_for_month(year, month):
                continue
            ensure_month_rows(schedule.teacher, school, year, month)
            synced.add(key)


def _move_old_skips_to_rows(student, school, period_start):
    """
    One-time conversion of dates skipped before MAP-400, when a skip was a date
    on the invoice: lock the matching rows, then empty the list so there is one
    record. An issued invoice keeps what it showed as its own snapshot. Rows of
    an approved month are left alone: they were charged and paid.
    """
    pending = (
        PreBillingInvoice.objects
        .filter(student=student, school=school, period_start__lte=period_start)
        .exclude(excluded_dates=[])
        .exclude(status='sending')  # its retry still reads excluded_dates
        .values_list('pk', flat=True)
    )
    for pk in list(pending):
        with transaction.atomic():
            invoice = PreBillingInvoice.objects.select_for_update().get(pk=pk)
            if not invoice.excluded_dates or invoice.status == 'sending':
                continue
            skipped = _month_rows(
                student, school, invoice.period_start.year, invoice.period_start.month,
            ).filter(
                scheduled_date__in=invoice.excluded_dates,
                recurring_schedule__isnull=False,
            )
            # The rows' Monthly Invoices are locked before the rows are read
            # (MAP-439): a month being approved is seen as approved, or its
            # approval waits and reads the rows as they are left here.
            list(
                MonthlyInvoiceBatch.objects.select_for_update()
                .filter(pk__in=skipped.values('batch_id')).order_by('pk')
            )
            rows = list(skipped)
            for row in rows:
                if row.status in ('confirmed', 'completed') and row.batch.status != 'approved':
                    _lock_row(row)
            if invoice.status != 'draft' and invoice.issued_excluded_lessons is None:
                invoice.issued_excluded_lessons = [excluded_lesson(row) for row in rows]
            logger.info(
                'Invoice %s: skipped dates %s moved to lesson rows %s',
                invoice.pk, invoice.excluded_dates, [row.pk for row in rows],
            )
            invoice.excluded_dates = []
            invoice.save(update_fields=['excluded_dates', 'issued_excluded_lessons', 'updated_at'])


def refresh_draft(student, school, period_start, synced=None):
    """
    Create the student's draft for the month from the rows, or refresh it.
    Returns (invoice, refreshed); (None, False) when the month has no line,
    and (invoice, False) when the invoice is past draft and was left alone.
    """
    sync_student_months(student, school, period_start, synced)
    rows = billable_rows(student, school, period_start.year, period_start.month)
    if not rows:
        return None, False

    last_day = calendar.monthrange(period_start.year, period_start.month)[1]
    period_end = period_start.replace(day=last_day)
    amount = amount_due(student, school, period_start, rows).amount
    with transaction.atomic():
        invoice, created = PreBillingInvoice.objects.get_or_create(
            student=student,
            school=school,
            period_start=period_start,
            defaults={'status': 'draft', 'amount': amount, 'period_end': period_end},
        )
        if created:
            return invoice, True
        invoice = PreBillingInvoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.status != 'draft':
            return invoice, False
        invoice.amount = amount
        invoice.period_end = period_end
        invoice.save(update_fields=['amount', 'period_end', 'updated_at'])
        # A draft made from Lesson records before MAP-400 becomes a view of the rows.
        invoice.lessons.clear()
    return invoice, True


# ---------------------------------------------------------------------------
# The lock: management left this lesson off the family's invoice
# ---------------------------------------------------------------------------

def _lock_row(row):
    row.status = 'cancelled'
    row.billing_excluded = True
    row.cancellation_reason = SKIPPED_REASON
    row.save(update_fields=['status', 'billing_excluded', 'cancellation_reason'])


def _unlock_row(row):
    row.status = 'confirmed' if row.scheduled_date > _school_today() else 'completed'
    row.billing_excluded = False
    row.cancellation_reason = ''
    row.save(update_fields=['status', 'billing_excluded', 'cancellation_reason'])


def _row_for_toggle(invoice, lesson_id, lesson_date, missing_error):
    """
    The named row, locked: this student, school, month and date.

    Its Monthly Invoice is locked first, then the row (MAP-439), the order the
    approval takes them in. Row first would stop an approval that holds the
    month and waits for this row, while this waits for the month.
    """
    named = _month_rows(
        invoice.student, invoice.school,
        invoice.period_start.year, invoice.period_start.month,
    ).filter(pk=lesson_id, scheduled_date=lesson_date)
    list(MonthlyInvoiceBatch.objects.select_for_update().filter(pk__in=named.values('batch_id')))
    row = named.select_for_update(of=('self',)).first()
    if row is None:
        raise LessonToggleError(missing_error)
    return row


def _require_open_month(row):
    # An approved month was charged to the wallet, and a skipped lesson is
    # never refunded: skipping it here would cost the family the lesson.
    if row.batch.status == 'approved':
        raise LessonToggleError(MONTH_APPROVED_ERROR)


def skip_lesson(invoice, lesson_id, lesson_date):
    """Leave one line off the draft: lock its row. Call inside transaction.atomic()."""
    row = _row_for_toggle(invoice, lesson_id, lesson_date, NOT_ON_INVOICE_ERROR)
    if row.status not in CHARGED_STATUSES:
        raise LessonToggleError(NOT_ON_INVOICE_ERROR)
    _require_open_month(row)
    _lock_row(row)
    return row


def restore_lesson(invoice, lesson_id, lesson_date):
    """Put a skipped lesson back on the draft. Call inside transaction.atomic()."""
    row = _row_for_toggle(invoice, lesson_id, lesson_date, 'Lesson is not skipped')
    if not row.billing_excluded:
        raise LessonToggleError('Lesson is not skipped')
    _require_open_month(row)
    _unlock_row(row)
    return row


# ---------------------------------------------------------------------------
# Management adds a lesson, or changes the length of one (MAP-401)
# ---------------------------------------------------------------------------

def one_off_rates(school, teacher, lesson_type):
    """
    (teacher_rate, student_rate) of a lesson management adds by hand: the
    school's current rates for this teacher and lesson type, as the teacher's
    own Add Lesson and the trial route use (owner ruling 2026-12-22). A price
    locked on one of the student's schedules is not used. This is the one
    place that decides the standard price of an added lesson.
    """
    return resolve_rates(school, teacher, lesson_type)


def add_one_off_lesson(
    student, teacher, school, *, scheduled_date, start_time, duration, lesson_type,
    price_override=None,
):
    """
    Add one lesson to the teacher's month, outside any schedule. Call inside
    transaction.atomic(), after lock_student_drafts.

    The teacher's Monthly Invoice for the month of the date is created when
    there is none, then locked; an approved month refuses. A second lesson of
    the student at the same date and time with this teacher refuses too, so a
    repeated request never bills twice. `price_override` None = the standard
    price. The lesson is paid for whatever the student's history: trials have
    their own route.
    """
    batch, _ = ensure_month_rows(teacher, school, scheduled_date.year, scheduled_date.month)
    if batch.status == 'approved':
        raise LessonToggleError(MONTH_APPROVED_ERROR)
    if BatchLessonItem.objects.filter(
        batch=batch, student=student, scheduled_date=scheduled_date, start_time=start_time,
    ).exists():
        raise LessonToggleError(SLOT_TAKEN_ERROR)

    teacher_rate, student_rate = one_off_rates(school, teacher, lesson_type)
    status = 'confirmed' if scheduled_date > _school_today() else 'completed'
    row = BatchLessonItem.objects.create(
        batch=batch,
        student=student,
        scheduled_date=scheduled_date,
        start_time=start_time,
        duration=duration,
        lesson_type=lesson_type,
        teacher_rate=teacher_rate,
        student_rate=student_rate,
        status=status,
        recurring_schedule=None,
        is_one_off=True,
        price_override=price_override,
    )
    if row.status != status:
        # BatchLessonItem.save() made the student's very first row a free trial.
        row.status = status
        row.save(update_fields=['status'])
    return row


def change_lesson_length(row, duration):
    """
    Change the length of one line of a draft: the row only, never its
    schedule. Call inside transaction.atomic(), after lock_student_drafts.
    `row` was read without a lock; the month is locked, then the row, and both
    are read again. Returns the locked row. A price_override stays as it is.
    """
    batch = MonthlyInvoiceBatch.objects.select_for_update().filter(pk=row.batch_id).first()
    locked = (
        BatchLessonItem.objects.select_for_update().filter(pk=row.pk, batch=batch).first()
        if batch is not None else None
    )
    if locked is None or locked.status not in CHARGED_STATUSES:
        raise LessonToggleError(NOT_ON_INVOICE_ERROR)
    if batch.status == 'approved':
        raise LessonToggleError(MONTH_APPROVED_ERROR)
    locked.duration = duration
    locked.save(update_fields=['duration'])
    return locked


def refuse_if_locked(row):
    """
    Guard for a teacher write to a row. Call inside transaction.atomic(): the
    flag is read again under the row lock, so a Skip that landed after `row`
    was loaded is seen and not overwritten.
    """
    if BatchLessonItem.objects.select_for_update().values_list(
        'billing_excluded', flat=True,
    ).get(pk=row.pk):
        raise LessonLocked()


def release_lock_on_edit(row, update_data):
    """
    Management edit of a row: any status other than 'cancelled' clears the lock
    and the automatic reason. Sets the flag on `row` (the serializer's save
    writes it) and returns the data to save. While the lock stays, a blank
    reason is not accepted: a locked row always says why.
    """
    if not row.billing_excluded:
        return update_data
    update_data = dict(update_data)
    if update_data.get('status', 'cancelled') == 'cancelled':
        if not str(update_data.get('cancellation_reason') or '').strip():
            update_data.pop('cancellation_reason', None)
        return update_data
    row.billing_excluded = False
    if update_data.get('cancellation_reason', row.cancellation_reason) == SKIPPED_REASON:
        update_data['cancellation_reason'] = ''
    return update_data


def follow_schedule_duration(schedule, old_duration):
    """
    A schedule's lesson length changed: future rows of open months that still
    have the old length follow it. A length edited by hand is kept.
    """
    if schedule.duration == old_duration:
        return
    BatchLessonItem.objects.filter(
        recurring_schedule=schedule,
        batch__status__in=('draft', 'submitted'),
        scheduled_date__gt=_school_today(),
        duration=old_duration,
    ).update(duration=schedule.duration)


def follow_schedule_type(schedule, old_type, old_teacher_rate, old_student_rate):
    """
    A schedule's lesson type changed and its rates were resolved again: future
    rows of open months that still have the old type and both old rates take
    the new ones. A type or rate edited by hand is kept. A skipped row follows
    too, so Restore brings back the new price. A lesson moved out of a slot
    that has already passed (MAP-263) never changes.
    """
    if schedule.lesson_type == old_type:
        return
    today = _school_today()
    BatchLessonItem.objects.filter(
        recurring_schedule=schedule,
        batch__status__in=OPEN_MONTH_STATUSES,
        scheduled_date__gt=today,
        lesson_type=old_type,
        teacher_rate=old_teacher_rate,
        student_rate=old_student_rate,
    ).exclude(original_scheduled_date__lte=today).update(
        lesson_type=schedule.lesson_type,
        teacher_rate=schedule.teacher_rate,
        student_rate=schedule.student_rate,
    )


def land_moved_lessons(schedule, removed):
    """
    A schedule moved to another teacher. `removed` are its rows the old
    teacher's open months lost. Call inside transaction.atomic().

    Every month that lost lessons gets the new teacher's Monthly Invoice and
    rows: the month is created when the teacher has none, and an approved
    month gains nothing. A lesson that was skipped by management or marked as
    not held stays that way on the new teacher's row with the same date and
    time (owner ruling 2026-12-22). Another day or time is a new lesson.
    """
    months = sorted({(row.batch.year, row.batch.month) for row in removed})
    for year, month in months:
        ensure_month_rows(schedule.teacher, schedule.school, year, month)
    for old in removed:
        if old.status not in KEPT_ON_TEACHER_MOVE:
            continue
        BatchLessonItem.objects.filter(
            recurring_schedule=schedule,
            batch__teacher=schedule.teacher,
            batch__status__in=OPEN_MONTH_STATUSES,
            scheduled_date=old.scheduled_date,
            start_time=old.start_time,
            original_scheduled_date__isnull=True,
            billing_excluded=False,
        ).exclude(status__in=KEPT_ON_TEACHER_MOVE).update(
            status=old.status,
            cancellation_reason=old.cancellation_reason,
            billing_excluded=old.billing_excluded,
        )


def lock_student_drafts(student, school):
    """
    The student's draft family invoices, locked. Call inside
    transaction.atomic() before any Monthly Invoice or row is locked: Skip,
    Restore and Send take the invoice first too.
    """
    return list(
        PreBillingInvoice.objects
        .select_for_update(of=('self',)).select_related('student', 'school')
        .filter(student=student, school=school, status='draft')
        .order_by('pk')
    )


def store_draft_amounts(drafts):
    """
    The rows under these locked drafts changed: store the amount the rows now
    give, so the list, the invoice page and the record agree (as Skip and
    Restore do). A draft that is not read from the rows is left alone.
    """
    for invoice in drafts:
        if not reads_rows(invoice):
            continue
        amount = amount_due(invoice.student, invoice.school, invoice.period_start).amount
        if amount != invoice.amount:
            invoice.amount = amount
            invoice.save(update_fields=['amount', 'updated_at'])

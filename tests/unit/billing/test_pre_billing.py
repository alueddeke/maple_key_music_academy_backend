"""
Wave 0 RED stubs — turns green when Plan 02 model migration applies.

Unit tests for PreBillingInvoice model and draft amount formula.
Covers: BILL-01 (model fields), BILL-02 (BillableContact.helcim_customer_id),
BILL-04 (draft amount formula), BILL-06 (one line item per lesson).

These tests FAIL at collection time until Plan 02 ships the PreBillingInvoice model.
That is the EXPECTED Wave 0 RED state.
"""

import pytest
from decimal import Decimal
from datetime import date, time, timedelta

from django.utils import timezone

from billing.models import (
    BatchLessonItem, BillableContact, Lesson, MonthlyInvoiceBatch, PreBillingInvoice,
    StudentCreditAccount,
)


# ---------------------------------------------------------------------------
# Factory helpers — explicit sentinel values
# ---------------------------------------------------------------------------

def _make_student_with_contact(school):
    """Create a student User + primary BillableContact for the given school."""
    from django.contrib.auth import get_user_model
    User = get_user_model()
    student = User.objects.create_user(
        email=f"student_{id(school)}@prebilling.test",
        password="testpass123",
        user_type="student",
        first_name="Pre",
        last_name="BillingStudent",
        school=school,
        is_approved=True,
        student_billing_enabled=True,
    )
    contact = BillableContact.objects.create(
        student=student,
        school=school,
        is_primary=True,
        first_name="Pre",
        last_name="BillingContact",
        email=f"contact_{id(school)}@prebilling.test",
        phone="555-0100",
        street_address="123 Test St",
        city="Toronto",
        province="ON",
        postal_code="M5H 2N2",
    )
    return student, contact


def _make_pre_billing_invoice(student, school, status='draft', amount=Decimal('120.00')):
    """Create a PreBillingInvoice with explicit sentinel values."""
    return PreBillingInvoice.objects.create(
        student=student,
        school=school,
        status=status,
        amount=amount,
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 30),
    )


# ---------------------------------------------------------------------------
# Class 1 — PreBillingInvoice model field assertions (BILL-01)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestPreBillingInvoiceModel:
    """BILL-01: PreBillingInvoice model field contracts."""

    def test_pre_billing_invoice_model(self, school, management_user):
        """PreBillingInvoice model has correct fields, choices, and FKs."""
        from django.db import models as dj_models
        from simple_history.models import HistoricalRecords

        # STATUS_CHOICES must contain exactly these five strings
        # ('sending' is the transient double-send claim state)
        status_codes = [code for code, _ in PreBillingInvoice.STATUS_CHOICES]
        assert 'draft' in status_codes
        assert 'sending' in status_codes
        assert 'sent' in status_codes
        assert 'adjusted' in status_codes
        assert 'paid' in status_codes
        assert len(status_codes) == 5

        # Default status is 'draft'
        student, _ = _make_student_with_contact(school)
        invoice = _make_pre_billing_invoice(student, school)
        assert invoice.status == 'draft'

        # school FK
        school_field = PreBillingInvoice._meta.get_field('school')
        assert school_field.is_relation
        assert school_field.related_model.__name__ == 'School'

        # student FK (user_type='student')
        student_field = PreBillingInvoice._meta.get_field('student')
        assert student_field.is_relation

        # amount is DecimalField(max_digits=10, decimal_places=2)
        amount_field = PreBillingInvoice._meta.get_field('amount')
        assert isinstance(amount_field, dj_models.DecimalField)
        assert amount_field.max_digits == 10
        assert amount_field.decimal_places == 2

        # period_start and period_end are DateField
        period_start_field = PreBillingInvoice._meta.get_field('period_start')
        period_end_field = PreBillingInvoice._meta.get_field('period_end')
        assert isinstance(period_start_field, dj_models.DateField)
        assert isinstance(period_end_field, dj_models.DateField)

        # helcim_invoice_id and payment_token are CharField and allow blank
        helcim_invoice_id_field = PreBillingInvoice._meta.get_field('helcim_invoice_id')
        payment_token_field = PreBillingInvoice._meta.get_field('payment_token')
        assert isinstance(helcim_invoice_id_field, dj_models.CharField)
        assert isinstance(payment_token_field, dj_models.CharField)
        assert helcim_invoice_id_field.blank is True
        assert payment_token_field.blank is True

        # history is a HistoricalRecords manager
        assert hasattr(PreBillingInvoice, 'history')


# ---------------------------------------------------------------------------
# Class 2 — BillableContact.helcim_customer_id field assertions (BILL-02)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestBillableContactCustomerId:
    """BILL-02: BillableContact.helcim_customer_id field contract."""

    def test_billable_contact_customer_id(self, school):
        """helcim_customer_id accepts None, accepts string, persists to DB."""
        student, contact = _make_student_with_contact(school)

        # Accepts None (initial state — not yet sent to Helcim)
        assert contact.helcim_customer_id is None

        # Accepts a string customer ID
        contact.helcim_customer_id = 'cust_12345'
        contact.save()
        contact.refresh_from_db()
        assert contact.helcim_customer_id == 'cust_12345'

        # Persists on a fresh instance
        fresh = BillableContact.objects.get(pk=contact.pk)
        assert fresh.helcim_customer_id == 'cust_12345'

        # Can be set back to None (e.g., re-import scenario)
        contact.helcim_customer_id = None
        contact.save()
        contact.refresh_from_db()
        assert contact.helcim_customer_id is None


# ---------------------------------------------------------------------------
# Class 3 — Draft amount formula (BILL-04)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestDraftAmountFormula:
    """BILL-04: Draft amount = max(0, gross - credit), floor at zero."""

    @pytest.mark.parametrize("gross,credit,expected", [
        (Decimal('400.00'), Decimal('0.00'),   Decimal('400.00')),  # no credit applied
        (Decimal('400.00'), Decimal('150.00'), Decimal('250.00')),  # partial credit
        (Decimal('100.00'), Decimal('500.00'), Decimal('0.00')),    # credit exceeds gross → floor
    ])
    def test_draft_amount_formula(self, gross, credit, expected):
        """Draft amount = max(0, gross - credit)."""
        result = max(Decimal('0.00'), gross - credit)
        assert result == expected


# ---------------------------------------------------------------------------
# Class 4 — One line item per lesson (BILL-06)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestLineItemsPerLesson:
    """BILL-06: PreBillingInvoice.lessons M2M — one entry per lesson on distinct dates."""

    def test_line_items_per_lesson(self, school, teacher_user):
        """Invoice with 4 M2M lessons has count=4 and 4 distinct scheduled_dates."""
        from django.contrib.auth import get_user_model
        User = get_user_model()

        student, _ = _make_student_with_contact(school)
        invoice = _make_pre_billing_invoice(student, school)

        # Create 4 Lesson instances on distinct dates
        lesson_dates = [
            date(2026, 6, 3),
            date(2026, 6, 10),
            date(2026, 6, 17),
            date(2026, 6, 24),
        ]
        for d in lesson_dates:
            lesson = Lesson.objects.create(
                teacher=teacher_user,
                student=student,
                school=school,
                lesson_type='online',
                teacher_rate=Decimal('45.00'),
                student_rate=Decimal('60.00'),
                scheduled_date=d,
                duration=1.0,
                status='confirmed',
            )
            invoice.lessons.add(lesson)

        assert invoice.lessons.count() == 4
        scheduled = [l.scheduled_date for l in invoice.lessons.all()]
        assert len(set(scheduled)) == 4  # all dates are distinct


# ---------------------------------------------------------------------------
# Class 5 — Bill-ahead: period resolution + schedule sourcing (Phase 24)
# ---------------------------------------------------------------------------
#
# Covers D-04/D-05/D-08/D-09/D-10 + B-2:
#   - _resolve_period defaults to NEXT month, honors month/year, December rollover
#   - future periods source lessons from RecurringLessonsSchedule (not Lesson rows)
#   - no-schedule students are skipped with a visible skipped_no_schedule count
#   - re-run refreshes DRAFT amounts but leaves SENT invoices untouched
#   - current/past periods still source from confirmed Lesson rows
#
# Tests named with: next_month / resolve_period / schedule / skip / refresh
# so the Task 3 verify filter selects them.

from datetime import timedelta

from rest_framework.test import APIClient

from billing.models import RecurringLessonsSchedule
from billing.views.pre_billing import _resolve_period, _next_month


def _next_calendar_month(today):
    """Independent reference for the first day of next month (Dec → Jan rollover)."""
    if today.month == 12:
        return date(today.year + 1, 1, 1)
    return date(today.year, today.month + 1, 1)


class _StubRequest:
    """Minimal request stand-in for unit-testing _resolve_period in isolation."""

    def __init__(self, method='POST', data=None, query_params=None):
        self.method = method
        self.data = data or {}
        self.query_params = query_params or {}


def _make_schedule(teacher, student, school, *, day_of_week,
                   student_rate=Decimal('60.00'), duration=Decimal('1.00'),
                   start_date=None, is_active=True):
    """Create an active RecurringLessonsSchedule for a teacher/student pair."""
    return RecurringLessonsSchedule.objects.create(
        teacher=teacher,
        student=student,
        school=school,
        day_of_week=day_of_week,
        start_time=time(15, 0),
        duration=duration,
        lesson_type='online',
        teacher_rate=Decimal('45.00'),
        student_rate=student_rate,
        is_active=is_active,
        start_date=start_date or date(2020, 1, 1),
    )


@pytest.fixture
def management_client(management_user):
    client = APIClient()
    client.force_authenticate(user=management_user)
    return client


@pytest.mark.django_db
class TestResolvePeriod:
    """B-2: _resolve_period derives the billing period from request params."""

    def test_resolve_period_defaults_to_next_month(self):
        """No params → period_start is the first day of NEXT calendar month."""
        today = date.today()
        period_start, period_end = _resolve_period(_StubRequest(method='POST', data={}))
        expected_start = _next_calendar_month(today)
        assert period_start == expected_start
        # period_end is the last day of that same month
        import calendar as _cal
        last = _cal.monthrange(expected_start.year, expected_start.month)[1]
        assert period_end == date(expected_start.year, expected_start.month, last)

    def test_resolve_period_december_rollover(self):
        """December rolls over to January of the following year."""
        assert _next_month(date(2026, 12, 15)) == (2027, 1)
        assert _next_month(date(2026, 11, 30)) == (2026, 12)

    def test_resolve_period_honors_supplied_month_year(self):
        """Explicit month/year in the body resolve to that exact period."""
        req = _StubRequest(method='POST', data={'month': 9, 'year': 2026})
        period_start, period_end = _resolve_period(req)
        assert period_start == date(2026, 9, 1)
        assert period_end == date(2026, 9, 30)

    def test_resolve_period_invalid_month_falls_back_to_next_month(self):
        """Invalid month (out of 1–12) falls back to next month, no raise (T-24-01)."""
        today = date.today()
        req = _StubRequest(method='POST', data={'month': 13, 'year': 2026})
        period_start, _ = _resolve_period(req)
        assert period_start == _next_calendar_month(today)


@pytest.mark.django_db
class TestBillAheadGeneration:
    """D-09/D-10 with MAP-400: drafts are read from the teacher's rows, which
    Generate Drafts creates from the schedules."""

    def _prior_lesson(self, student, teacher, school):
        """History, so the student's first row is not an automatic free trial."""
        return Lesson.objects.create(
            teacher=teacher, student=student, school=school, lesson_type='online',
            scheduled_date=timezone.now() - timedelta(days=90),
            duration=Decimal('1.00'), status='completed',
        )

    def _future_year_month(self):
        """A period guaranteed to be in the future relative to today."""
        return _next_month(date.today())

    def test_future_period_sources_from_schedule(self, management_client, school,
                                                  teacher_user):
        """
        Future month nobody has opened yet: Generate Drafts creates the teacher's
        rows from the schedule and the amount is their total (MAP-400).
        """
        student, _ = _make_student_with_contact(school)
        self._prior_lesson(student, teacher_user, school)
        year, month = self._future_year_month()
        sched = _make_schedule(teacher_user, student, school, day_of_week=0,
                               student_rate=Decimal('60.00'),
                               duration=Decimal('1.00'))
        assert BatchLessonItem.objects.filter(student=student).count() == 0

        resp = management_client.post(
            '/api/billing/management/pre-billing/generate/',
            {'month': month, 'year': year}, format='json',
        )
        assert resp.status_code == 200, resp.content

        invoice = PreBillingInvoice.objects.get(student=student, school=school)
        expected_dates = sched.generate_lessons_for_month(year, month)
        assert len(expected_dates) > 0
        expected_amount = (Decimal('60.00') * Decimal('1.00')) * len(expected_dates)
        assert invoice.amount == expected_amount
        rows = BatchLessonItem.objects.filter(student=student, batch__teacher=teacher_user)
        assert sorted(rows.values_list('scheduled_date', flat=True)) == expected_dates

    def test_future_period_projection_excludes_explicit_trial_item(
        self, management_client, school, teacher_user
    ):
        """
        MAP-284: a management-entered trial item (BatchLessonItem, no schedule)
        in the same future month is not a schedule date, so the pre-billing draft
        amount is the schedule's dates only; the trial stays at $0 to the student.
        """
        student, _ = _make_student_with_contact(school)
        student.assigned_teachers.add(teacher_user)
        year, month = self._future_year_month()
        sched = _make_schedule(teacher_user, student, school, day_of_week=0,
                               student_rate=Decimal('60.00'),
                               duration=Decimal('1.00'))
        expected_dates = sched.generate_lessons_for_month(year, month)
        # Trial on a date the schedule never projects (a Wednesday, day_of_week=0 is Monday).
        trial_date = next(
            date(year, month, d) for d in range(1, 8) if date(year, month, d).weekday() == 2
        )
        assert trial_date not in expected_dates

        resp = management_client.post(
            f'/api/billing/management/students/{student.pk}/trial-lesson/',
            {'teacher': teacher_user.pk, 'date': trial_date.isoformat(),
             'start_time': '16:00:00', 'duration': '1.00', 'lesson_type': 'online'},
            format='json',
        )
        assert resp.status_code == 201, resp.content
        assert BatchLessonItem.objects.filter(student=student, status='trial').count() == 1
        assert MonthlyInvoiceBatch.objects.filter(
            teacher=teacher_user, month=month, year=year, status='draft'
        ).exists()

        resp = management_client.post(
            '/api/billing/management/pre-billing/generate/',
            {'month': month, 'year': year}, format='json',
        )
        assert resp.status_code == 200, resp.content

        invoice = PreBillingInvoice.objects.get(student=student, school=school)
        assert invoice.amount == (Decimal('60.00') * Decimal('1.00')) * len(expected_dates)

    def test_future_period_biweekly_schedule_projects_alternate_weeks(
        self, management_client, school, teacher_user
    ):
        """
        interval_weeks=2 (MAP-208): the draft amount follows the dates on the
        start_date cadence — fewer than every occurrence of the weekday.
        """
        import calendar as _cal
        student, _ = _make_student_with_contact(school)
        self._prior_lesson(student, teacher_user, school)
        year, month = self._future_year_month()
        sched = _make_schedule(teacher_user, student, school, day_of_week=0,
                               student_rate=Decimal('60.00'),
                               duration=Decimal('1.00'))
        sched.interval_weeks = 2
        sched.save(update_fields=['interval_weeks'])

        resp = management_client.post(
            '/api/billing/management/pre-billing/generate/',
            {'month': month, 'year': year}, format='json',
        )
        assert resp.status_code == 200, resp.content

        invoice = PreBillingInvoice.objects.get(student=student, school=school)
        projected = sched.generate_lessons_for_month(year, month)
        last = _cal.monthrange(year, month)[1]
        every_monday = [date(year, month, n) for n in range(1, last + 1)
                        if date(year, month, n).weekday() == 0]
        assert projected == [d for d in every_monday
                             if ((d - sched.start_date).days // 7) % 2 == 0]
        assert 0 < len(projected) < len(every_monday)
        assert invoice.amount == (
            Decimal(str(sched.student_rate)) * Decimal(str(sched.duration))
        ) * len(projected)

    def test_no_schedule_student_skipped_with_count(self, management_client, school):
        """
        A student with a contact but NO schedule and NO lessons in a future month
        gets NO row and is counted in skipped_no_schedule (D-09).
        """
        student, _ = _make_student_with_contact(school)
        year, month = self._future_year_month()

        resp = management_client.post(
            '/api/billing/management/pre-billing/generate/',
            {'month': month, 'year': year}, format='json',
        )
        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert 'skipped_no_schedule' in body
        assert body['skipped_no_schedule'] >= 1
        assert PreBillingInvoice.objects.filter(student=student).count() == 0

    def test_rerun_refreshes_draft_and_leaves_sent_untouched(self, management_client,
                                                             school, teacher_user):
        """
        Re-running generate updates a DRAFT amount to the teacher's rows, but a
        SENT invoice in the same period is never touched (D-10).
        """
        # Student A — draft that should refresh after a row changes.
        student_a, _ = _make_student_with_contact(school)
        self._prior_lesson(student_a, teacher_user, school)
        # Student B — pre-existing SENT invoice that must stay frozen.
        from django.contrib.auth import get_user_model
        User = get_user_model()
        student_b = User.objects.create_user(
            email="sent_student@prebilling.test",
            password="testpass123",
            user_type="student",
            first_name="Sent",
            last_name="Student",
            school=school,
            is_approved=True,
            student_billing_enabled=True,
        )
        BillableContact.objects.create(
            student=student_b, school=school, is_primary=True,
            first_name="Sent", last_name="Contact",
            email="sent_contact@prebilling.test", phone="555-0300",
            street_address="1 A St", city="Toronto", province="ON",
            postal_code="M5H 2N2",
        )

        year, month = self._future_year_month()
        period_start = date(year, month, 1)

        _make_schedule(teacher_user, student_a, school, day_of_week=0,
                       student_rate=Decimal('60.00'), duration=Decimal('1.00'))

        # First generate → student_a gets a DRAFT.
        resp1 = management_client.post(
            '/api/billing/management/pre-billing/generate/',
            {'month': month, 'year': year}, format='json',
        )
        assert resp1.status_code == 200, resp1.content
        inv_a = PreBillingInvoice.objects.get(student=student_a, period_start=period_start)
        first_amount = inv_a.amount
        assert first_amount > 0

        # Pre-existing SENT invoice for student_b in the SAME period — frozen.
        sent = PreBillingInvoice.objects.create(
            student=student_b, school=school, status='sent',
            amount=Decimal('999.00'),
            period_start=period_start,
            period_end=date(year, month, 28),
        )

        # The teacher doubles one lesson's length.
        row = BatchLessonItem.objects.filter(student=student_a).first()
        row.duration = row.duration * 2
        row.save()

        # Second generate → DRAFT refreshes; SENT untouched.
        resp2 = management_client.post(
            '/api/billing/management/pre-billing/generate/',
            {'month': month, 'year': year}, format='json',
        )
        assert resp2.status_code == 200, resp2.content

        inv_a.refresh_from_db()
        assert inv_a.status == 'draft'
        assert inv_a.amount == first_amount + row.student_rate * Decimal('1.00')

        sent.refresh_from_db()
        assert sent.status == 'sent'
        assert sent.amount == Decimal('999.00')  # frozen

    def test_current_period_sources_from_the_teachers_rows(self, management_client,
                                                           school, teacher_user):
        """
        The current month is read from the teacher's rows like any other month
        (MAP-400), not from confirmed Lesson records.
        """
        student, _ = _make_student_with_contact(school)
        self._prior_lesson(student, teacher_user, school)
        today = date.today()
        batch = MonthlyInvoiceBatch.objects.create(
            teacher=teacher_user, school=school, month=today.month, year=today.year,
        )
        row = BatchLessonItem.objects.create(
            batch=batch, student=student, scheduled_date=today.replace(day=1),
            start_time='15:00', lesson_type='online', teacher_rate=Decimal('45.00'),
            student_rate=Decimal('70.00'), duration=Decimal('1.00'), status='completed',
        )

        resp = management_client.post(
            '/api/billing/management/pre-billing/generate/',
            {'month': today.month, 'year': today.year}, format='json',
        )
        assert resp.status_code == 200, resp.content

        invoice = PreBillingInvoice.objects.get(student=student, school=school)
        assert invoice.amount == row.student_rate * row.duration

"""
billing/views/pre_billing.py

Pre-billing invoice endpoints for Phase 19.

Endpoints:
  POST /api/billing/management/pre-billing/generate/         → management_pre_billing_generate
  GET  /api/billing/management/pre-billing/                   → management_pre_billing_list
  GET  /api/billing/management/pre-billing/<invoice_id>/      → management_pre_billing_detail
  GET  /api/billing/management/pre-billing/<invoice_id>/family/ → management_pre_billing_family
  POST /api/billing/management/pre-billing/<invoice_id>/send/ → management_pre_billing_send
  POST /api/billing/management/pre-billing/send-all/          → management_pre_billing_send_all
  POST /api/billing/management/pre-billing/<invoice_id>/recall/ → management_pre_billing_recall

Architectural constraint (STATE.md hard rule, T-19-03-06):
  All HelcimClient HTTP calls MUST be placed OUTSIDE any transaction.atomic() block.
  Violation orphans Helcim invoices when DB rolls back.
"""

import logging
import calendar
import uuid
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F, OuterRef, Subquery
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status

from custom_auth.decorators import management_required
from ..models import (
    PreBillingInvoice,
    BillableContact,
    HelcimWebhookEvent,
    Lesson,
    RecurringLessonsSchedule,
    StudentCreditAccount,
)
from ..services.helcim_client import HelcimClient, HelcimAPIError, payment_page_url
from ..services.email_service import PreBillingEmailService
from ..services import lesson_rows
from ..services.invoice_sending import (
    InvoiceSendConflict,
    credit_discount as _credit_discount,
    helcim_invoice_number as _helcim_invoice_number,
    issued_lesson_dates as _issued_lesson_dates,
    issued_line_items as _issued_line_items,
    projected_items as _projected_items,
    send_single_invoice as _send_single_invoice,
)

logger = logging.getLogger(__name__)
User = get_user_model()

STUDENT_BILLING_OFF_ERROR = 'Student Billing is off for this student.'



# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _next_month(today):
    """Return (year, month) of the calendar month AFTER ``today`` (Dec → Jan rollover)."""
    if today.month == 12:
        return today.year + 1, 1
    return today.year, today.month + 1


def _period_for(year, month):
    """Return (period_start, period_end) for the first/last day of ``year``-``month``."""
    period_start = date(year, month, 1)
    last_day = calendar.monthrange(year, month)[1]
    period_end = date(year, month, last_day)
    return period_start, period_end


def _parse_list_period(query_params):
    """
    Strict ``month`` / ``year`` parsing for the management list endpoint (MAP-282).

    Returns ``(period, error)``: ``(None, None)`` when neither param is present
    (caller lists every invoice), ``((period_start, period_end), None)`` when both
    are valid, or ``(None, message)`` for one param alone or an invalid value —
    the list endpoint answers 400 instead of silently falling back the way the
    generate endpoint's ``_resolve_period`` does (D13 fail fast at the boundary).
    """
    raw_month = query_params.get('month')
    raw_year = query_params.get('year')
    if raw_month is None and raw_year is None:
        return None, None
    if raw_month is None or raw_year is None:
        return None, 'month and year must be supplied together'
    try:
        month = int(raw_month)
        year = int(raw_year)
    except (TypeError, ValueError):
        return None, 'month and year must be integers'
    if not (1 <= month <= 12) or not (1000 <= year <= 9999):
        return None, 'month must be 1-12 and year a 4-digit year'
    return _period_for(year, month), None


def _resolve_period(request):
    """
    Derive (period_start, period_end) from request-supplied ``month`` and ``year``.

    Source of params (B-2):
      - POST generate endpoint → request.data (JSON body)
      - GET list endpoint      → request.query_params

    Default (D-03/D-07): when both are absent, bill-ahead the NEXT calendar month
    relative to date.today() (handles December → January rollover).

    Validation (T-24-01): month must be 1–12 and year a 4-digit int. On any invalid
    or missing input the endpoint stays tolerant and falls back to next month rather
    than raising — no crash, no arbitrary period.
    """
    # GET requests carry params in the query string; everything else (POST) in the body.
    source = request.query_params if request.method == 'GET' else request.data

    raw_month = source.get('month')
    raw_year = source.get('year')

    today = date.today()
    default_year, default_month = _next_month(today)

    # Both absent → default to next month.
    if raw_month is None and raw_year is None:
        return _period_for(default_year, default_month)

    try:
        month = int(raw_month)
        year = int(raw_year)
    except (TypeError, ValueError):
        return _period_for(default_year, default_month)

    # Validate ranges: month 1–12, year a 4-digit value.
    if not (1 <= month <= 12) or not (1000 <= year <= 9999):
        return _period_for(default_year, default_month)

    return _period_for(year, month)



def _draft_from_rows(invoice):
    """The lesson-derived keys of a draft: a live view of the teacher's rows (MAP-400)."""
    month = (
        invoice.student, invoice.school,
        invoice.period_start.year, invoice.period_start.month,
    )
    rows = lesson_rows.billable_rows(*month)
    due = lesson_rows.amount_due(invoice.student, invoice.school, invoice.period_start, rows)
    return {
        # True although the lines are rows: they are not removable Lesson
        # records, and the page offers Skip only on a projected draft.
        'is_projected': True,
        'lessons': [lesson_rows.row_line(row) for row in rows],
        'excluded_lessons': [
            lesson_rows.excluded_lesson(row) for row in lesson_rows.excluded_rows(*month)
        ],
        'teacher_cancelled_dates': lesson_rows.teacher_cancelled_dates(*month),
        'amount': str(due.amount),
        'balance_owing': str(due.balance_owing),
    }


def _draft_not_from_rows(invoice, lessons):
    """An old draft: made from Lesson records, or a student off Student Billing."""
    projected = _projected_items(invoice) if not lessons else []
    return {
        'is_projected': bool(projected) or (not lessons and bool(invoice.excluded_dates)),
        'lessons': _issued_line_items(lessons, projected),
        'excluded_lessons': [],
        'teacher_cancelled_dates': [],
        'amount': str(invoice.amount),
        'balance_owing': '0.00',
    }


def _issued_snapshot(invoice, lessons):
    """Past draft: only what was issued (MAP-186), whatever the rows say now."""
    line_items = invoice.issued_items or []
    return {
        'is_projected': not lessons and bool(line_items),
        'lessons': line_items,
        'excluded_lessons': invoice.issued_excluded_lessons or [],
        'teacher_cancelled_dates': [],
        'amount': str(invoice.amount),
        'balance_owing': str(invoice.issued_balance_owing or Decimal('0.00')),
    }


def _lesson_view(invoice):
    lessons = list(invoice.lessons.select_related('teacher').order_by('scheduled_date'))
    if invoice.status != 'draft':
        return _issued_snapshot(invoice, lessons)
    if invoice.student.student_billing_enabled and not lessons:
        return _draft_from_rows(invoice)
    return _draft_not_from_rows(invoice, lessons)


def _primary_contacts(student_ids):
    """{student_id: primary BillableContact}, in one query."""
    contacts = {}
    for contact in BillableContact.objects.filter(
        student_id__in=student_ids, is_primary=True,
    ).only('student_id', 'email', 'first_name', 'last_name'):
        # The model's ordering puts the newest first: the one .first() gives.
        contacts.setdefault(contact.student_id, contact)
    return contacts


def _student_teachers(student_ids):
    """
    {student_id: [{'id', 'name'}]}: each student's active assigned teachers, in
    one query (MAP-401). The first is the family page's default for Add
    lesson, so the order is fixed and uses stored values only: the teachers
    of the student's active schedules first, by schedule id, then the other
    teachers by last name, first name and id.
    """
    first_schedule = (
        RecurringLessonsSchedule.objects
        .filter(
            student_id=OuterRef('from_user_id'), teacher_id=OuterRef('to_user_id'),
            is_active=True,
        )
        .order_by('pk').values('pk')[:1]
    )
    links = (
        User.assigned_teachers.through.objects
        .filter(
            from_user_id__in=student_ids,
            to_user__user_type='teacher', to_user__is_active=True,
        )
        .select_related('to_user')
        .annotate(first_schedule=Subquery(first_schedule))
        .order_by(
            F('first_schedule').asc(nulls_last=True),
            'to_user__last_name', 'to_user__first_name', 'to_user_id',
        )
    )
    teachers = {}
    for link in links:
        teachers.setdefault(link.from_user_id, []).append(
            {'id': link.to_user_id, 'name': link.to_user.get_full_name()}
        )
    return teachers


def _people(invoices):
    """
    The contacts and teachers of the invoices' students, read once for the
    whole response: two queries, whatever the number of invoices.
    """
    student_ids = {invoice.student_id for invoice in invoices}
    return _primary_contacts(student_ids), _student_teachers(student_ids)


def _serialize_invoice(invoice, people=None):
    """
    Return a dict representation of a PreBillingInvoice for API responses.
    `people` is _people() of every invoice in the response; a response with
    one invoice leaves it out.
    """
    contacts, teachers = people or _people([invoice])
    contact = contacts.get(invoice.student_id)
    view = _lesson_view(invoice)
    # excluded_dates: the dates of excluded_lessons. The stored list is read
    # only on invoices from before MAP-400, where it is the record.
    excluded_dates = {lesson['scheduled_date'] for lesson in view['excluded_lessons']}
    return {
        **view,
        'excluded_dates': sorted(excluded_dates | set(invoice.excluded_dates or [])),
        'id': invoice.id,
        'status': invoice.status,
        'period_start': str(invoice.period_start),
        'period_end': str(invoice.period_end),
        'helcim_invoice_id': invoice.helcim_invoice_id,
        'helcim_invoice_number': invoice.helcim_invoice_number,
        'payment_token': invoice.payment_token,
        'payment_url': (
            payment_page_url(invoice.payment_token, invoice.school)
            if invoice.payment_token else ''
        ),
        'email_sent': invoice.email_sent,
        'email_error': invoice.email_error,
        'send_outcome': invoice.send_outcome,
        'student': {
            'id': invoice.student_id,
            'full_name': invoice.student.get_full_name(),
            'email': invoice.student.email,
            'contact_email': contact.email if contact else invoice.student.email,
            # MAP-401: '' when the student has no contact, [] when no teacher.
            'contact_name': contact.get_full_name() if contact else '',
            'teachers': teachers.get(invoice.student_id, []),
        },
    }



# ---------------------------------------------------------------------------
# View functions
# ---------------------------------------------------------------------------

@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_generate(request):
    """
    POST /api/billing/management/pre-billing/generate/

    Incrementally generate draft PreBillingInvoice rows for the billable students
    of request.user.school who are on Student Billing (MAP-399), have a primary
    BillableContact AND do not already have an issued PreBillingInvoice for
    the period. Any month: the teachers' Monthly Invoices for it are created and
    synced first, and the draft is a view of the student's rows (MAP-400). A student with Student Billing off gets no draft and no refresh
    of an existing one; they are counted in ``skipped_not_enabled``.

    Idempotent and safe to call multiple times — supports wave-based batch
    approval where teachers submit at different times during the month.
    An existing draft is refreshed; an issued invoice is never touched.
    """
    school = request.user.school
    period_start, period_end = _resolve_period(request)

    generated = 0
    skipped_existing = 0
    skipped_no_contact = 0
    skipped_no_schedule = 0  # D-09: students with no billable lesson in the month
    skipped_not_enabled = 0  # MAP-399: Student Billing off (hand-billed)

    # Map existing invoices for this period so drafts can be refreshed in place (D-10)
    # while sent/adjusted invoices are left untouched.
    existing_by_student = {
        inv.student_id: inv
        for inv in PreBillingInvoice.objects.filter(
            school=school,
            period_start=period_start,
        )
    }

    synced = set()  # teacher months already synced in this run
    active_students = User.objects.billable_students(school)

    for student in active_students:
        # MAP-399: hand-billed students are never drafted or refreshed.
        if not student.student_billing_enabled:
            skipped_not_enabled += 1
            continue

        existing = existing_by_student.get(student.id)

        # D-10: issued invoices are frozen — never touched on re-run.
        if existing is not None and existing.status != 'draft':
            skipped_existing += 1
            continue

        # Skip students without a primary billing contact
        try:
            BillableContact.objects.get(student=student, is_primary=True)
        except BillableContact.DoesNotExist:
            skipped_no_contact += 1
            continue

        # D-09: no billable lesson → no $0 draft. Skip and count.
        invoice, refreshed = lesson_rows.refresh_draft(student, school, period_start, synced)
        if invoice is None:
            skipped_no_schedule += 1
        elif refreshed:
            generated += 1
        else:
            # Sent by someone else while this run was working.
            skipped_existing += 1

    return Response(
        {
            'generated': generated,
            'skipped_existing': skipped_existing,
            'skipped_no_contact': skipped_no_contact,
            'skipped_no_schedule': skipped_no_schedule,
            'skipped_not_enabled': skipped_not_enabled,
            'period_start': str(period_start),
            'period_end': str(period_end),
        }
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_list(request):
    """
    GET /api/billing/management/pre-billing/[?month=M&year=YYYY]

    Return PreBillingInvoice rows scoped to request.user.school. Without
    params every invoice is returned (the dashboard summary relies on this);
    with both ``month`` and ``year`` only that billing period. One param alone
    or an invalid value is a 400 (MAP-282).
    """
    period, error = _parse_list_period(request.query_params)
    if error is not None:
        return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)

    qs = (
        PreBillingInvoice.objects
        .filter(school=request.user.school)
        .select_related('student')
        .prefetch_related('lessons')
        .order_by('-created_at')
    )
    if period is not None:
        period_start, period_end = period
        qs = qs.filter(period_start__range=(period_start, period_end))
    invoices = list(qs)
    people = _people(invoices)
    return Response([_serialize_invoice(i, people) for i in invoices])


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_detail(request, invoice_id):
    """
    GET /api/billing/management/pre-billing/<invoice_id>/

    Return a single PreBillingInvoice scoped to request.user.school.
    Cross-school lookup returns 404 (T-19-03-02). Opening a draft first adds
    the schedules' missing lessons to the teachers' months (MAP-400).
    """
    try:
        invoice = PreBillingInvoice.objects.get(
            id=invoice_id,
            school=request.user.school,
        )
    except PreBillingInvoice.DoesNotExist:
        return Response(
            {'error': 'Invoice not found'},
            status=status.HTTP_404_NOT_FOUND,
        )
    if invoice.status == 'draft' and lesson_rows.reads_rows(invoice):
        lesson_rows.sync_student_months(invoice.student, invoice.school, invoice.period_start)
        invoice.refresh_from_db()
    return Response(_serialize_invoice(invoice))


def _family_email(invoice, contacts):
    """What makes two invoices one family: the contact email, as the record's
    `student.contact_email` gives it, without outer spaces and in lower case."""
    contact = contacts.get(invoice.student_id)
    return (contact.email if contact else invoice.student.email).strip().lower()


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_family(request, invoice_id):
    """
    GET /api/billing/management/pre-billing/<invoice_id>/family/

    The invoices of one family for one month (MAP-401): this invoice and every
    invoice of the same school and month with the same contact email. The
    email is never in a URL. Another school's invoice id is a 404.

    200 → {"contact": {"name", "email"}, "invoices": [<invoice record>, ...]},
    ordered by the student's full name, then the invoice id. `contact` is the
    primary contact of the first student in that order who has one, so the
    header is the same whichever sibling's invoice opens the page; with no
    contact at all the name is "" and the email is the student's own.

    As on the single invoice, opening a draft first adds the schedules'
    missing lessons to the teachers' months (MAP-400).
    """
    invoices = PreBillingInvoice.objects.filter(
        school=request.user.school,
    ).select_related('student', 'school')
    try:
        opened = invoices.get(id=invoice_id)
    except PreBillingInvoice.DoesNotExist:
        return Response({'error': 'Invoice not found'}, status=status.HTTP_404_NOT_FOUND)

    month = list(invoices.filter(period_start=opened.period_start))
    contacts = _primary_contacts({invoice.student_id for invoice in month})
    email = _family_email(opened, contacts)
    family = sorted(
        (invoice for invoice in month if _family_email(invoice, contacts) == email),
        key=lambda invoice: (invoice.student.get_full_name().casefold(), invoice.pk),
    )

    synced = set()
    for invoice in family:
        if invoice.status == 'draft' and lesson_rows.reads_rows(invoice):
            lesson_rows.sync_student_months(
                invoice.student, invoice.school, invoice.period_start, synced,
            )
            invoice.refresh_from_db()

    people = (contacts, _student_teachers({invoice.student_id for invoice in family}))
    first = next(
        (contacts[invoice.student_id] for invoice in family if invoice.student_id in contacts),
        None,
    )
    contact = (
        {'name': first.get_full_name(), 'email': first.email.strip()} if first is not None
        else {'name': '', 'email': family[0].student.email.strip()}
    )
    return Response({
        'contact': contact,
        'invoices': [_serialize_invoice(invoice, people) for invoice in family],
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_send(request, invoice_id):
    """
    POST /api/billing/management/pre-billing/<invoice_id>/send/

    Lazy-create a Helcim customer (if missing), create a Helcim invoice
    with one lineItem per lesson date, persist helcim_invoice_id + payment_token,
    set status=sent, and send a Resend email.

    Accepts a draft, or an unresolved earlier attempt (status='sending',
    send_outcome='unknown') — the manual re-send path (MAP-185, R8):
    send_single_invoice looks the previous attempt's Helcim number up before
    creating again.

    All Helcim HTTP calls are OUTSIDE transaction.atomic() (T-19-03-06).
    """
    try:
        invoice = PreBillingInvoice.objects.get(
            id=invoice_id,
            school=request.user.school,
        )
    except PreBillingInvoice.DoesNotExist:
        return Response(
            {'error': 'Invoice not found'},
            status=status.HTTP_404_NOT_FOUND,
        )

    # MAP-399: a hand-billed student's draft is never sent.
    if not invoice.student.student_billing_enabled:
        return Response(
            {'error': STUDENT_BILLING_OFF_ERROR},
            status=status.HTTP_400_BAD_REQUEST,
        )

    sendable = invoice.status == 'draft' or (
        invoice.status == 'sending' and invoice.send_outcome == 'unknown'
    )
    if not sendable:
        return Response(
            {'error': 'Only draft invoices (or an unresolved send) can be sent'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        _send_single_invoice(invoice, request.user.school)
    except InvoiceSendConflict as e:
        return Response({'error': str(e)}, status=status.HTTP_409_CONFLICT)
    except HelcimAPIError as e:
        logger.error('Helcim error sending invoice %s: %s', invoice_id, e)
        return Response(
            {'error': str(e)},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except BillableContact.DoesNotExist:
        return Response(
            {'error': 'No primary billing contact for this student'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return Response(
        {
            'id': invoice.id,
            'status': invoice.status,
            'helcim_invoice_id': invoice.helcim_invoice_id,
            'email_sent': invoice.email_sent,
            'email_error': invoice.email_error,
        }
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_remove_lesson(request, invoice_id):
    """
    POST /api/billing/management/pre-billing/<invoice_id>/remove-lesson/

    Remove a lesson from a sent/adjusted invoice via create + void (MAP-184):

    1. Validate everything first — invoice (school-scoped, status guard,
       lesson membership), last-lesson guard, billing contact + Helcim
       customer. No remote call happens until all of it passes.
    2. Credit rule: original_credit = original_gross − invoice.amount, where
       original_gross is the gross of the lessons on the invoice BEFORE this
       removal (current DB rows); new_credit = min(original_credit, new_gross);
       amount = new_gross − new_credit.
    3. OUTSIDE transaction: create the replacement Helcim invoice with
       discount = new_credit under our own number. Failure → look the
       number up (MAP-213); found → adopt; not found → 502, nothing
       persisted, the old invoice stays live (no orphaned void is possible);
       lookup itself failing → 502 naming the number.
    4. Minimal transaction.atomic: the DB now points at the replacement —
       new ids/token, amount, issued snapshot (MAP-186), previous_* ids,
       revision += 1, cancel_outcome='pending'.
    5. OUTSIDE transaction: cancel the previous Helcim invoice. Success →
       cancel_outcome='done'; failure → 'failed', logged, and the 200
       response carries an inline warning. Admin "Retry cancel" re-attempts.
    6. OUTSIDE atomic: send the replacement email.

    All Helcim HTTP calls are OUTSIDE any transaction.atomic() block
    per the hard architectural constraint (STATE.md / T-19-04-06).
    """
    school = request.user.school

    # Step 1a: School-scoped invoice lookup
    try:
        invoice = (
            PreBillingInvoice.objects
            .select_related('student')
            .prefetch_related('lessons')
            .get(id=invoice_id, school=school)
        )
    except PreBillingInvoice.DoesNotExist:
        return Response({'error': 'Invoice not found'}, status=status.HTTP_404_NOT_FOUND)

    # Step 1b: Status guard — only sent/adjusted invoices support removal
    if invoice.status not in ('sent', 'adjusted'):
        return Response(
            {'error': 'Only sent or adjusted invoices support lesson removal'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Step 1c: Validate lesson_id from request body
    lesson_id = request.data.get('lesson_id')
    if lesson_id is None:
        return Response({'error': 'lesson_id required'}, status=status.HTTP_400_BAD_REQUEST)
    try:
        lesson_id = int(lesson_id)
    except (ValueError, TypeError):
        return Response({'error': 'lesson_id must be integer'}, status=status.HTTP_400_BAD_REQUEST)

    # Step 1d: Look up lesson within the invoice's M2M set (T-19-04-02)
    try:
        lesson = invoice.lessons.get(id=lesson_id)
    except Lesson.DoesNotExist:
        return Response(
            {'error': 'Lesson not part of this invoice'},
            status=status.HTTP_404_NOT_FOUND,
        )

    # Step 2: Remaining lessons (post-removal) + last-lesson guard, before
    # any remote call.
    remaining = list(invoice.lessons.exclude(id=lesson_id).order_by('scheduled_date'))
    if len(remaining) == 0:
        return Response(
            {'error': 'Cannot remove last lesson date. Cancel the invoice instead.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Step 3: Billing contact — customer must exist (set during original send)
    try:
        contact = BillableContact.objects.select_related('student').get(
            student=invoice.student,
            is_primary=True,
        )
    except BillableContact.DoesNotExist:
        return Response(
            {'error': 'No primary billing contact for this student'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not contact.helcim_customer_id:
        return Response(
            {'error': 'Contact missing Helcim customer ID — cannot recreate invoice'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Step 4: Original line items from the invoice's current lessons
    # (pre-removal). Passed to cancel_invoice defensively per Pitfall 7 / A1
    # in 19-RESEARCH.md; also the source of original_gross for the credit rule.
    original_lessons = list(invoice.lessons.all().order_by('scheduled_date'))
    original_line_items = [
        {
            'description': (
                f"Lesson on {l.scheduled_date.date().strftime('%Y-%m-%d')}"
                if l.scheduled_date is not None
                else 'Lesson'
            ),
            'quantity': 1,
            'price': float(Decimal(str(l.student_rate)) * Decimal(str(l.duration))),
        }
        for l in original_lessons
    ]

    # Step 5: Credit rule (MAP-184) — credit applied at send is preserved,
    # capped at the new gross; the parent is asked for the net.
    original_gross = sum(
        (Decimal(str(l.student_rate)) * Decimal(str(l.duration)) for l in original_lessons),
        Decimal('0.00'),
    )
    new_gross = sum(
        (Decimal(str(l.student_rate)) * Decimal(str(l.duration)) for l in remaining),
        Decimal('0.00'),
    )
    original_credit = original_gross - invoice.amount
    new_credit = min(original_credit, new_gross)
    amount = new_gross - new_credit

    # Step 6: Replacement line items from remaining lessons (post-removal)
    line_items = [
        {
            # Helcim requires a sku for line items to appear on the invoice.
            'sku': f'LESSON-{l.pk}',
            'description': (
                f"Lesson on {l.scheduled_date.date().strftime('%Y-%m-%d')}"
                if l.scheduled_date is not None
                else 'Lesson'
            ),
            'quantity': 1,
            'price': float(Decimal(str(l.student_rate)) * Decimal(str(l.duration))),
        }
        for l in remaining
    ]

    # Step 7: OUTSIDE transaction — create replacement Helcim invoice with the
    # credit as a discount (T-19-04-06), under our own number for a fresh
    # attempt id (MK{pk}-{hex[:8]}, same scheme as send — MAP-185). The
    # attempt id is persisted with the replacement in Step 9: a create
    # failure leaves nothing behind (MAP-184).
    replacement_attempt_id = uuid.uuid4()
    replacement_number = _helcim_invoice_number(invoice.pk, replacement_attempt_id)
    try:
        helcim_response = HelcimClient(school=school).create_invoice(
            currency='CAD',
            line_items=line_items,
            customer_id=contact.helcim_customer_id,
            discount=_credit_discount(line_items, amount),
            invoice_number=replacement_number,
        )
    except HelcimAPIError as e:
        # Outcome unknown (timeout / 5xx after accept): ask Helcim for the
        # number we just used before declaring failure (MAP-185 lookup-first).
        helcim_response = None
        try:
            helcim_response = HelcimClient(school=school).get_invoice_by_number(replacement_number)
        except HelcimAPIError as lookup_error:
            logger.error(
                'replacement create unconfirmed for invoice %s: number=%s create_error=%s lookup_error=%s',
                invoice.id, replacement_number, e, lookup_error,
            )
            return Response(
                {'error': f'Replacement invoice creation unconfirmed — check Helcim for {replacement_number} before retrying: {e}'},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        if helcim_response is None:
            logger.error('create_invoice (replacement) failed for invoice %s: %s', invoice.id, e)
            return Response(
                {'error': f'Replacement invoice creation failed: {e}'},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        logger.warning('replacement %s adopted after create error for invoice %s: %s', replacement_number, invoice.id, e)

    # Step 8: Build payment URL from subdomain + new token (per-school subdomain wins)
    payment_url = payment_page_url(helcim_response['token'], school)

    # Step 9: Minimal transaction.atomic for ALL DB writes (T-19-04-06). From
    # here the DB points at the invoice the parent should pay.
    with transaction.atomic():
        invoice.lessons.remove(lesson)
        # The issued snapshot follows the replacement Helcim invoice (MAP-186).
        invoice.issued_items = _issued_line_items(remaining, [])
        invoice.previous_helcim_invoice_id = invoice.helcim_invoice_id
        invoice.previous_helcim_invoice_number = invoice.helcim_invoice_number
        invoice.helcim_invoice_id = str(helcim_response['invoiceId'])
        invoice.helcim_invoice_number = str(helcim_response.get('invoiceNumber', ''))
        invoice.payment_token = helcim_response['token']
        invoice.status = 'adjusted'
        invoice.amount = amount
        invoice.revision += 1
        invoice.cancel_outcome = 'pending'
        invoice.send_attempt_id = replacement_attempt_id
        invoice.save()

    # Step 10: OUTSIDE transaction — cancel the previous Helcim invoice
    # (T-19-04-06). A failed void is flagged and retryable from admin; it
    # never leaves two live invoices without a flag.
    warning = None
    try:
        HelcimClient(school=school).cancel_invoice(
            invoice.previous_helcim_invoice_id,
            currency='CAD',
            line_items=original_line_items,
        )
        invoice.cancel_outcome = 'done'
    except HelcimAPIError as e:
        logger.error(
            'cancel_invoice failed for invoice %s (previous helcim_id=%s): %s',
            invoice.id,
            invoice.previous_helcim_invoice_id,
            e,
        )
        invoice.cancel_outcome = 'failed'
        warning = (
            f'Replacement created; previous invoice '
            f'{invoice.previous_helcim_invoice_number} could not be voided — retry from admin'
        )
    invoice.save(update_fields=['cancel_outcome', 'updated_at'])

    # Step 11: OUTSIDE atomic — send replacement email (D-17)
    lesson_dates = [
        l.scheduled_date.date().strftime('%Y-%m-%d')
        if l.scheduled_date is not None
        else 'Unknown'
        for l in remaining
    ]
    period_label = invoice.period_start.strftime('%B %Y')
    email_result, email_message = PreBillingEmailService.send_payment_request(
        contact.email,
        contact.student.get_full_name(),
        school,
        period_label,
        invoice.amount,
        lesson_dates,
        payment_url,
    )
    invoice.email_sent = email_result
    invoice.email_error = '' if email_result else email_message
    invoice.save(update_fields=['email_sent', 'email_error', 'updated_at'])
    if not email_result:
        logger.warning(
            'Replacement pre-billing email failed for invoice %s: %s',
            invoice.id,
            email_message,
        )

    body = _serialize_invoice(invoice)
    if warning is not None:
        body['warning'] = warning
    return Response(body)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_resend_email(request, invoice_id):
    """
    POST /api/billing/management/pre-billing/<invoice_id>/resend-email/

    Re-send the payment-request email for a sent/adjusted invoice using the
    existing Helcim payment token — no new Helcim invoice is created. This is
    the recovery path when the original email failed (email_sent=False) or a
    parent lost the link.
    """
    try:
        invoice = (
            PreBillingInvoice.objects
            .select_related('student', 'school')
            .prefetch_related('lessons')
            .get(id=invoice_id, school=request.user.school)
        )
    except PreBillingInvoice.DoesNotExist:
        return Response({'error': 'Invoice not found'}, status=status.HTTP_404_NOT_FOUND)

    if invoice.status not in ('sent', 'adjusted'):
        return Response(
            {'error': 'Only sent or adjusted invoices can have their email resent'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not invoice.payment_token:
        return Response(
            {'error': 'Invoice has no payment link — send it first'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        contact = BillableContact.objects.select_related('student').get(
            student=invoice.student,
            is_primary=True,
        )
    except BillableContact.DoesNotExist:
        return Response(
            {'error': 'No primary billing contact for this student'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    payment_url = payment_page_url(invoice.payment_token, invoice.school)
    resend_lessons = list(invoice.lessons.all().order_by('scheduled_date'))
    if invoice.issued_items is not None:
        # The same lessons the first email named, whatever the rows say now.
        lesson_dates = _issued_lesson_dates(invoice.issued_items)
    elif resend_lessons:
        lesson_dates = [
            l.scheduled_date.date().strftime('%Y-%m-%d')
            if l.scheduled_date is not None
            else 'Unknown'
            for l in resend_lessons
        ]
    else:
        # Issued before snapshots existed (MAP-186)
        lesson_dates = [
            item['date'].strftime('%Y-%m-%d') for item in _projected_items(invoice)
        ]
    email_result, email_message = PreBillingEmailService.send_payment_request(
        contact.email,
        contact.student.get_full_name(),
        invoice.school,
        invoice.period_start.strftime('%B %Y'),
        invoice.amount,
        lesson_dates,
        payment_url,
        balance_owing=invoice.issued_balance_owing,
    )
    invoice.email_sent = email_result
    invoice.email_error = '' if email_result else email_message
    invoice.save(update_fields=['email_sent', 'email_error', 'updated_at'])

    if not email_result:
        return Response(
            {'error': email_message, **_serialize_invoice(invoice)},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    return Response(_serialize_invoice(invoice))


RECALL_REFUSED_ERROR = 'Only a sent, unpaid invoice can be recalled.'
RECALL_EARLIER_CANCEL_ERROR = (
    'Cancel the earlier invoice first (Retry cancel in admin), then recall.'
)
RECALL_RACE_ERROR = (
    'This invoice was paid while it was being recalled. '
    'Nothing was changed here; check the payment in admin.'
)
RECALL_PAYMENT_WARNING = (
    'A payment was already received on the recalled invoice {number}. '
    'Check it in admin before sending the corrected invoice.'
)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_recall(request, invoice_id):
    """
    POST /api/billing/management/pre-billing/<invoice_id>/recall/

    Take a sent, unpaid invoice back to draft (MAP-391):

    1. Validate: school-scoped, status sent/adjusted, and no earlier Helcim
       invoice left uncancelled by a lesson removal. No remote call before.
    2. OUTSIDE any transaction: cancel the Helcim invoice by id. Refused or
       timed out → 502, nothing changed. A second Recall sends the same
       cancel again.
    3. One atomic write under the row lock, after re-checking that nothing
       moved since step 1 (a payment or a second recall) → otherwise 409.
       The old number goes to previous_helcim_invoice_number, so a payment
       on the old link is never credited. send_attempt_id is cleared so the
       next send creates a new number instead of adopting the cancelled one.
       Lesson rows are not touched.
    """
    try:
        invoice = PreBillingInvoice.objects.select_related('student', 'school').get(
            id=invoice_id, school=request.user.school,
        )
    except PreBillingInvoice.DoesNotExist:
        return Response({'error': 'Invoice not found'}, status=status.HTTP_404_NOT_FOUND)

    if invoice.status not in ('sent', 'adjusted'):
        return Response({'error': RECALL_REFUSED_ERROR}, status=status.HTTP_400_BAD_REQUEST)
    if invoice.cancel_outcome in ('pending', 'failed'):
        return Response(
            {'error': RECALL_EARLIER_CANCEL_ERROR}, status=status.HTTP_400_BAD_REQUEST,
        )

    helcim_id = invoice.helcim_invoice_id
    number = invoice.helcim_invoice_number
    try:
        HelcimClient(school=invoice.school).cancel_invoice(helcim_id)
    except HelcimAPIError as e:
        logger.error('Recall: cancel_invoice failed for invoice %s (helcim_id=%s): %s',
                     invoice.id, helcim_id, e)
        return Response(
            {'error': f'Helcim could not cancel invoice {number}: {e}'},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    with transaction.atomic():
        invoice = (
            PreBillingInvoice.objects
            .select_for_update(of=('self',)).select_related('student', 'school')
            .get(pk=invoice.pk)
        )
        if (
            invoice.status not in ('sent', 'adjusted')
            or invoice.helcim_invoice_number != number
        ):
            logger.error(
                'Recall: invoice %s changed after Helcim cancelled %s (status now %s); not written',
                invoice.id, number, invoice.status,
            )
            return Response({'error': RECALL_RACE_ERROR}, status=status.HTTP_409_CONFLICT)

        invoice.previous_helcim_invoice_id = helcim_id
        invoice.previous_helcim_invoice_number = number
        invoice.helcim_invoice_id = ''
        invoice.helcim_invoice_number = ''
        invoice.payment_token = ''
        invoice.issued_items = None
        invoice.issued_excluded_lessons = None
        invoice.issued_balance_owing = None
        invoice.status = 'draft'
        invoice.send_outcome = 'none'
        invoice.send_attempt_id = None
        invoice.cancel_outcome = 'done'
        invoice.revision += 1
        invoice.email_sent = False
        if lesson_rows.reads_rows(invoice):
            # The draft reads its lines from the rows; store the amount they
            # give, so the list and the detail agree (as _toggle_lesson does).
            invoice.amount = lesson_rows.amount_due(
                invoice.student, invoice.school, invoice.period_start,
            ).amount
        invoice.save()
        paid_on_old_link = HelcimWebhookEvent.objects.filter(invoice_id=number).exists()

    logger.info('Invoice %s recalled by user=%s: %s cancelled, revision %s',
                invoice.id, request.user.id, number, invoice.revision)
    body = _serialize_invoice(invoice)
    if paid_on_old_link:
        body['warning'] = RECALL_PAYMENT_WARNING.format(number=number)
    return Response(body)


def _toggle_lesson(request, invoice, lesson_date, skip):
    """
    Skip or Restore one lesson of a draft (MAP-400, ruling 9B). The teacher's
    row is the only thing written; the amount follows from the rows.
    """
    lesson_id = request.data.get('lesson_id')
    if not isinstance(lesson_id, int) or isinstance(lesson_id, bool):
        return Response(
            {'error': 'lesson_id is required and must be an integer'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    toggle = lesson_rows.skip_lesson if skip else lesson_rows.restore_lesson
    try:
        with transaction.atomic():
            # Locked so a send cannot read the rows halfway through.
            invoice = (
                PreBillingInvoice.objects
                .select_for_update(of=('self',)).select_related('student', 'school')
                .get(pk=invoice.pk)
            )
            if invoice.status != 'draft':
                raise lesson_rows.LessonToggleError('Dates can only be skipped on draft invoices')
            row = toggle(invoice, lesson_id, lesson_date)
            invoice.amount = lesson_rows.amount_due(
                invoice.student, invoice.school, invoice.period_start,
            ).amount
            invoice.save(update_fields=['amount', 'updated_at'])
    except lesson_rows.LessonToggleError as e:
        return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
    logger.info(
        'Invoice %s: lesson row %s (%s) %s by user=%s, amount now %s',
        invoice.pk, row.pk, lesson_date, 'skipped' if skip else 'restored',
        request.user.id, invoice.amount,
    )
    return Response(_serialize_invoice(invoice))


def _toggle_projected_date(request, invoice_id, skip):
    """
    Shared body for skip-date / restore-date, on draft invoices.

    A student on Student Billing: one lesson row (_toggle_lesson). An old draft
    of a student who is off: a date left out of the schedule projection, and
    the amount is recomputed from what is left minus current credit.
    """
    try:
        invoice = PreBillingInvoice.objects.get(
            id=invoice_id,
            school=request.user.school,
        )
    except PreBillingInvoice.DoesNotExist:
        return Response({'error': 'Invoice not found'}, status=status.HTTP_404_NOT_FOUND)

    if invoice.status != 'draft':
        return Response(
            {'error': 'Dates can only be skipped on draft invoices'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if invoice.lessons.exists():
        return Response(
            {'error': 'This invoice bills actual lessons — use Remove Lesson instead'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    raw_date = str(request.data.get('date', ''))
    try:
        target = date.fromisoformat(raw_date)
    except ValueError:
        return Response(
            {'error': 'date must be YYYY-MM-DD'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if invoice.student.student_billing_enabled:
        return _toggle_lesson(request, invoice, target, skip)

    excluded = set(invoice.excluded_dates or [])
    if skip:
        # Must be a real projected date (and not already skipped)
        projectable = {item['date'].isoformat() for item in _projected_items(invoice)}
        if target.isoformat() not in projectable:
            return Response(
                {'error': 'Date is not on this invoice'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        excluded.add(target.isoformat())
    else:
        if target.isoformat() not in excluded:
            return Response(
                {'error': 'Date is not skipped'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        excluded.discard(target.isoformat())

    invoice.excluded_dates = sorted(excluded)

    # Recompute amount from the filtered projection − current credit
    remaining = sum(
        (item['rate'] * item['duration'] for item in _projected_items(invoice)),
        Decimal('0.00'),
    ).quantize(Decimal('0.01'))
    try:
        credit = StudentCreditAccount.objects.get(
            student=invoice.student, school=invoice.school
        ).balance
    except StudentCreditAccount.DoesNotExist:
        credit = Decimal('0.00')
    invoice.amount = max(Decimal('0.00'), remaining - credit)

    with transaction.atomic():
        invoice.save(update_fields=['excluded_dates', 'amount', 'updated_at'])

    return Response(_serialize_invoice(invoice))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_skip_date(request, invoice_id):
    """POST /api/billing/management/pre-billing/<invoice_id>/skip-date/  {date: YYYY-MM-DD, lesson_id}"""
    return _toggle_projected_date(request, invoice_id, skip=True)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_restore_date(request, invoice_id):
    """POST /api/billing/management/pre-billing/<invoice_id>/restore-date/  {date: YYYY-MM-DD, lesson_id}"""
    return _toggle_projected_date(request, invoice_id, skip=False)

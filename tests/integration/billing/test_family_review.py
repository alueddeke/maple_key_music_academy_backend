"""
MAP-401 — the backend of the family page.

One read view per family, Add lesson, Change length, and a price per lesson
(BatchLessonItem.price_override). The lessons stay the teacher's rows
(MAP-400): a draft shows them, and its stored amount follows every edit.

Months and the World helper are those of test_lesson_rows_truth: `NEXT` is the
month being invoiced, `THIS` and `LAST` are earlier ones. Prices come from the
school's settings and the teachers' rates.
"""
import calendar
import threading
from datetime import time
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from billing.models import (
    BatchLessonItem,
    BillableContact,
    CreditTransaction,
    Lesson,
    MonthlyInvoiceBatch,
    PreBillingInvoice,
    RecurringLessonsSchedule,
    StudentInvoice,
)
from billing.services import lesson_rows
from tests.integration.billing.test_lesson_rows_truth import (
    LAST,
    LOCKED_ERROR,
    NEXT,
    THIS,
    World,
    _draft_amounts,
    _helcim_total,
    _row_facts,
    _teacher_item,
)

pytestmark = pytest.mark.django_db
User = get_user_model()

CENT = Decimal('0.01')
HALF = Decimal('0.50')
MONTH_APPROVED = {
    'error': "This teacher's month is already approved — use Mark Exceptions on Payroll."
}
NOT_A_DRAFT = {
    'error': 'Lessons can only be added to a draft invoice. Recall the invoice first.'
}
NO_DRAFT = {'error': 'No draft invoice for this student and month. Generate drafts first.'}
BILLING_OFF = {'error': 'Student Billing is off for this student.'}
SLOT_TAKEN = {
    'error': 'This student already has a lesson at that date and time with this teacher.'
}
NOT_ASSIGNED = {'error': 'teacher is not assigned to this student'}
NOT_A_LINE = {'error': 'Lesson is not on this invoice'}
ROW_KEYS = {
    'id', 'student', 'student_name', 'scheduled_date', 'start_time', 'duration',
    'schedule_duration', 'original_scheduled_date', 'original_start_time', 'lesson_type',
    'teacher_rate', 'student_rate', 'status', 'cancellation_reason', 'billing_excluded',
    'price_override', 'teacher_notes', 'admin_notes', 'is_one_off', 'teacher_payment',
    'student_charge', 'created_at',
}
STUDENT_KEYS = {'id', 'full_name', 'email', 'contact_email', 'contact_name', 'teachers'}


@pytest.fixture
def world(school, school_settings, teacher_user, management_user):
    return World(school, school_settings, teacher_user, management_user)


def _price(world):
    """A price management types: not the standard price of any lesson here."""
    return (world.rate * Decimal('0.8')).quantize(CENT)


def _add(world, first=NEXT, day=20, **body):
    payload = {
        'student': world.student.pk, 'teacher': world.teacher.pk,
        'scheduled_date': first.replace(day=day).isoformat(), 'start_time': '10:00',
        'duration': str(HALF), 'lesson_type': 'online', **body,
    }
    return world.mgmt.post(reverse('management_batch_item_one_off'), payload, format='json')


def _added(world, **body):
    response = _add(world, **body)
    assert response.status_code == 201, response.data
    return BatchLessonItem.objects.get(pk=response.data['id'])


def _set_length(world, row_id, body=None):
    return world.mgmt.patch(
        reverse('management_batch_item_length', kwargs={'item_id': row_id}),
        {'duration': str(HALF)} if body is None else body, format='json',
    )


def _family(world, invoice_id):
    return world.mgmt.get(
        reverse('management_pre_billing_family', kwargs={'invoice_id': invoice_id}))


def _listed(world, first=NEXT):
    response = world.mgmt.get(
        reverse('management_pre_billing_list'), {'month': first.month, 'year': first.year})
    assert response.status_code == 200, response.data
    return {entry['id']: entry for entry in response.data}


def _line(world, draft, row):
    return next((line for line in world.open(draft)['lessons'] if line['id'] == row.pk), None)


def _teacher(world, first_name, last_name, assigned=True, **kwargs):
    teacher = User.objects.create_user(
        email=f'{first_name}.{last_name}@rows.test'.lower(), password='x', user_type='teacher',
        first_name=first_name, last_name=last_name, school=world.school, is_approved=True,
        **kwargs,
    )
    if assigned:
        world.student.assigned_teachers.add(teacher)
    return teacher


def _state(world):
    """Everything an edit may change: the rows and the stored amounts."""
    rows = BatchLessonItem.objects.order_by('pk')
    return (
        _row_facts(rows),
        [row.price_override for row in rows],
        list(PreBillingInvoice.objects.order_by('pk').values_list('pk', 'status', 'amount')),
        MonthlyInvoiceBatch.objects.count(),
    )


# ---------------------------------------------------------------------------
# The family read view
# ---------------------------------------------------------------------------

def test_family_view_groups_siblings_by_primary_contact_email(world):
    one = world.student
    two = world.add_student('two')
    BillableContact.objects.filter(student=two).update(email='  Parent.ONE@rows.test ')
    other_family = world.add_student('other')
    later = world.add_student('later')
    BillableContact.objects.filter(student=later).update(email='parent.one@rows.test')
    # No contact of their own: the student's own email is the family's.
    alone = User.objects.create_user(
        email='parent.one@rows.test', password='x', user_type='student', first_name='alone',
        last_name='Rows', school=world.school, is_approved=True, student_billing_enabled=True,
    )
    for student in (one, two, other_family):
        world.row(NEXT, student=student)
    world.generate()
    world.row(THIS, student=later)
    world.generate(THIS)
    invoice = {
        student.first_name: PreBillingInvoice.objects.get(student=student)
        for student in (one, two, other_family, later)
    }
    invoice['alone'] = world.invoice(NEXT, 'draft', Decimal('0.00'), student=alone)
    family = [invoice[name] for name in ('alone', 'one', 'two')]  # full name, then id

    response = _family(world, invoice['two'].pk)

    assert response.status_code == 200, response.data
    assert set(response.data) == {'contact', 'invoices', 'note', 'awaiting_send'}
    # The first child, in the order of the response, who has a contact.
    assert response.data['contact'] == {'name': 'P one', 'email': 'parent.one@rows.test'}
    assert [record['id'] for record in response.data['invoices']] == [i.pk for i in family]
    assert response.data['invoices'] == [world.open(i) for i in family]
    # The same family whichever child's invoice opens it.
    for sibling in family:
        assert _family(world, sibling.pk).data == response.data
    assert [r['id'] for r in _family(world, invoice['later'].pk).data['invoices']] == [
        invoice['later'].pk]
    assert [r['id'] for r in _family(world, invoice['other'].pk).data['invoices']] == [
        invoice['other'].pk]


def test_family_without_any_contact_has_an_empty_name(world):
    alone = User.objects.create_user(
        email='alone@rows.test', password='x', user_type='student', first_name='alone',
        last_name='Rows', school=world.school, is_approved=True, student_billing_enabled=True,
    )
    invoice = world.invoice(NEXT, 'draft', Decimal('0.00'), student=alone)

    response = _family(world, invoice.pk)

    assert response.status_code == 200, response.data
    assert response.data['contact'] == {'name': '', 'email': 'alone@rows.test'}
    assert [record['id'] for record in response.data['invoices']] == [invoice.pk]
    assert response.data['invoices'][0]['student'] == {
        'id': alone.pk, 'full_name': 'alone Rows', 'email': 'alone@rows.test',
        'contact_email': 'alone@rows.test', 'contact_name': '', 'teachers': [],
    }


def test_family_view_school_scoped(world, second_school, second_school_settings):
    world.row(NEXT)
    draft = world.draft()
    far = User.objects.create_user(
        email='far@rows.test', password='x', user_type='student', first_name='far',
        last_name='Rows', school=second_school, is_approved=True,
        student_billing_enabled=True,
    )
    BillableContact.objects.create(
        student=far, school=second_school, is_primary=True, first_name='P', last_name='far',
        email='parent.one@rows.test', phone='4165550100', street_address='1 Test St',
        city='Toronto', province='ON', postal_code='M5H 2N2',
    )
    foreign = PreBillingInvoice.objects.create(
        student=far, school=second_school, status='draft', amount=Decimal('0.00'),
        period_start=NEXT,
        period_end=NEXT.replace(day=calendar.monthrange(NEXT.year, NEXT.month)[1]),
    )

    own = _family(world, draft.pk)
    refused = _family(world, foreign.pk)
    missing = _family(world, foreign.pk + 1000)

    assert [record['id'] for record in own.data['invoices']] == [draft.pk]
    assert (refused.status_code, refused.data) == (404, {'error': 'Invoice not found'})
    assert (missing.status_code, missing.data) == (404, {'error': 'Invoice not found'})


def test_family_view_shows_a_schedule_added_after_the_draft(world):
    """Like the child's own page: opening adds the schedules' missing lessons."""
    world.row(NEXT, day=28, start_time=time(9, 0))
    draft = world.draft()
    schedule = world.weekly()

    record = _family(world, draft.pk).data['invoices'][0]

    dates = {d.isoformat() for d in schedule.generate_lessons_for_month(NEXT.year, NEXT.month)}
    assert dates and dates <= {line['scheduled_date'] for line in record['lessons']}
    assert len(record['lessons']) == len(dates) + 1
    assert Decimal(record['amount']) == len(record['lessons']) * world.rate


def test_invoice_record_has_contact_name_and_teachers(world):
    second = world.add_teacher('second')
    abel = _teacher(world, 'Zed', 'Abel')
    zorn = _teacher(world, 'Amy', 'Zorn')
    _teacher(world, 'Gone', 'Aaa', is_active=False)            # assigned, then removed
    unassigned = _teacher(world, 'Not', 'Assigned', assigned=False)
    # The teachers of the active schedules come first, in the schedules' order.
    world.weekly(teacher=second, day_of_week=1)
    world.weekly()
    world.weekly(teacher=zorn, day_of_week=2, is_active=False)
    world.weekly(teacher=unassigned, day_of_week=3)
    draft = world.draft()
    expected = {
        'id': world.student.pk, 'full_name': 'one Rows', 'email': 'one@rows.test',
        'contact_email': 'parent.one@rows.test', 'contact_name': 'P one',
        'teachers': [
            {'id': second.pk, 'name': 'Second Teacher'},
            {'id': world.teacher.pk, 'name': 'Test Teacher'},
            {'id': abel.pk, 'name': 'Zed Abel'},
            {'id': zorn.pk, 'name': 'Amy Zorn'},
        ],
    }

    records = [
        _listed(world)[draft.pk],
        world.open(draft),
        _family(world, draft.pk).data['invoices'][0],
    ]

    for record in records:
        assert set(record['student']) == STUDENT_KEYS
        assert record['student'] == expected


def test_new_student_keys_add_no_query_per_invoice(world):
    tables = (
        User.assigned_teachers.through._meta.db_table,
        BillableContact._meta.db_table,
        RecurringLessonsSchedule._meta.db_table,
    )

    def people_queries():
        with CaptureQueriesContext(connection) as queries:
            listed = _listed(world)
        return len(listed), [
            sum(f'"{table}"' in query['sql'] for query in queries) for table in tables
        ]

    world.weekly()
    world.generate()
    one_invoice = people_queries()
    for tag in ('two', 'three'):
        world.weekly(student=world.add_student(tag), start_time=time(16, 0))
    world.generate()
    three_invoices = people_queries()

    assert (one_invoice[0], three_invoices[0]) == (1, 3)
    assert three_invoices[1] == one_invoice[1]
    assert one_invoice[1][0] == one_invoice[1][1] == 1


# ---------------------------------------------------------------------------
# Add lesson
# ---------------------------------------------------------------------------

def test_add_one_off_creates_row_and_draft_line_at_standard_price(world, school_settings):
    world.weekly()
    draft = world.draft()
    lessons = len(world.rows())
    other = world.add_teacher('second')  # has no Monthly Invoice for the month yet
    rate = school_settings.inperson_student_rate
    price = (rate * HALF).quantize(CENT)

    response = _add(world, teacher=other.pk, lesson_type='in_person')

    assert response.status_code == 201, response.data
    assert set(response.data) == ROW_KEYS
    row = BatchLessonItem.objects.get(pk=response.data['id'])
    batch = row.batch
    assert (batch.teacher, batch.school, batch.status, batch.month, batch.year) == (
        other, world.school, 'draft', NEXT.month, NEXT.year)
    assert (row.student, row.scheduled_date, row.start_time, row.duration, row.lesson_type) == (
        world.student, NEXT.replace(day=20), time(10, 0), HALF, 'in_person')
    assert (row.is_one_off, row.recurring_schedule, row.status, row.price_override) == (
        True, None, 'confirmed', None)
    assert (row.teacher_rate, row.student_rate) == (other.hourly_rate, rate)
    assert response.data['price_override'] is None
    assert response.data['duration'] == '0.50'
    assert response.data['student_charge'] == str(price)
    assert Decimal(response.data['teacher_payment']) == other.hourly_rate * HALF
    assert PreBillingInvoice.objects.get(pk=draft.pk).amount == lessons * world.rate + price
    assert _line(world, draft, row) == {
        'id': row.pk, 'scheduled_date': row.scheduled_date.isoformat(), 'duration': '0.50',
        'student_rate': str(rate), 'charge': str(price), 'teacher_name': 'Second Teacher',
    }
    # The list, the invoice page, the record and the family page give one amount.
    amounts = set(_draft_amounts(world, draft))
    amounts.add(Decimal(_family(world, draft.pk).data['invoices'][0]['amount']))
    assert amounts == {lessons * world.rate + price}


def test_add_one_off_with_price_override_and_no_charge(world):
    world.row(NEXT, day=10)
    draft = world.draft()
    price = _price(world)
    pay = world.teacher_rate * HALF

    priced = _add(world, day=20, price_override=str(price))
    free = _add(world, day=21, no_charge=True)
    standard = _add(world, day=22, price_override=None, no_charge=False)
    zero = _add(world, day=23, price_override='0.00')

    for response in (priced, free, standard, zero):
        assert response.status_code == 201, response.data
        assert Decimal(response.data['teacher_payment']) == pay  # never follows the price
    assert (priced.data['price_override'], priced.data['student_charge']) == (
        str(price), str(price))
    assert (free.data['price_override'], free.data['student_charge']) == ('0.00', '0.00')
    assert (zero.data['price_override'], zero.data['student_charge']) == ('0.00', '0.00')
    assert standard.data['price_override'] is None
    assert Decimal(standard.data['student_charge']) == world.rate * HALF
    view = world.open(draft)
    charges = {line['id']: line['charge'] for line in view['lessons']}
    assert charges[priced.data['id']] == str(price)
    assert charges[free.data['id']] == '0.00'  # a No-charge lesson stays a line
    total = world.rate + price + world.rate * HALF
    assert set(_draft_amounts(world, draft)) == {total}
    assert sum(Decimal(charge) for charge in charges.values()) == total


@pytest.mark.parametrize('when, status', [
    ('last month', 'completed'), ('today', 'completed'), ('next month', 'confirmed'),
])
def test_add_one_off_on_a_past_date_is_a_completed_lesson(world, when, status):
    """Management may add a lesson that was already held (owner rule: full control)."""
    today = timezone.localdate(timezone=lesson_rows.SCHOOL_TZ)
    lesson_date = {'last month': LAST.replace(day=10), 'today': today,
                   'next month': NEXT.replace(day=10)}[when]
    first = lesson_date.replace(day=1)
    world.row(first, day=15)
    draft = world.draft(first)

    response = _add(world, scheduled_date=lesson_date.isoformat())

    assert response.status_code == 201, response.data
    assert response.data['status'] == status
    assert _line(world, draft, BatchLessonItem.objects.get(pk=response.data['id']))


def test_added_lesson_for_a_student_without_history_is_a_paid_lesson(world):
    """The model makes a student's very first row a free trial; not this one."""
    new = User.objects.create_user(
        email='new@rows.test', password='x', user_type='student', first_name='new',
        last_name='Rows', school=world.school, is_approved=True, student_billing_enabled=True,
    )
    new.assigned_teachers.add(world.teacher)
    draft = world.invoice(NEXT, 'draft', Decimal('0.00'), student=new)

    response = _add(world, student=new.pk)

    assert response.status_code == 201, response.data
    assert response.data['status'] == 'confirmed'
    assert Decimal(response.data['student_charge']) == world.rate * HALF
    assert set(_draft_amounts(world, draft)) == {world.rate * HALF}


def _sent(world, status):
    world.row(NEXT, day=10)
    world.invoice(NEXT, status, world.rate)


def _no_invoice(world):
    world.row(NEXT, day=10)


def _billing_off(world):
    world.row(NEXT, day=10)
    world.draft()
    User.objects.filter(pk=world.student.pk).update(student_billing_enabled=False)


def _old_draft(world):
    """A draft made from Lesson records before MAP-400."""
    draft = world.invoice(NEXT, 'draft', world.rate)
    draft.lessons.add(Lesson.objects.filter(student=world.student).first())


def _draft(world):
    world.row(NEXT, day=10)
    world.draft()


ADD_REFUSALS = {
    'invoice sending': (lambda w: _sent(w, 'sending'), {}, 400, NOT_A_DRAFT),
    'invoice sent': (lambda w: _sent(w, 'sent'), {}, 400, NOT_A_DRAFT),
    'invoice adjusted': (lambda w: _sent(w, 'adjusted'), {}, 400, NOT_A_DRAFT),
    'invoice paid': (lambda w: _sent(w, 'paid'), {}, 400, NOT_A_DRAFT),
    'no invoice': (_no_invoice, {}, 400, NO_DRAFT),
    'date in a month without a draft': (
        _draft, {'scheduled_date': THIS.replace(day=10).isoformat()}, 400, NO_DRAFT),
    'student billing off': (_billing_off, {}, 400, BILLING_OFF),
    'draft made from lesson records': (_old_draft, {}, 400, BILLING_OFF),
    'lesson at that date and time': (
        _draft, {'scheduled_date': NEXT.replace(day=10).isoformat(), 'start_time': '15:00'},
        400, SLOT_TAKEN),
    'price and no charge': (
        _draft, {'price_override': '10.00', 'no_charge': True}, 400,
        {'error': 'A lesson has a price or is no charge, not both.'}),
    'unknown key': (_draft, {'status': 'trial'}, 400, {'error': 'Unknown field: status'}),
    'negative price': (_draft, {'price_override': '-1.00'}, 400, None),
    'price with three decimals': (_draft, {'price_override': '10.005'}, 400, None),
    'no length': (_draft, {'duration': '0.00'}, 400, None),
    'no lesson type': (_draft, {'lesson_type': ''}, 400, None),
    'not a date': (_draft, {'scheduled_date': '2027-02-30'}, 400, None),
    'no start time': (_draft, {'start_time': None}, 400, None),
    'unknown student': (_draft, {'student': 999999}, 404, {'error': 'Student not found'}),
    'unknown teacher': (_draft, {'teacher': 999999}, 404, {'error': 'Teacher not found'}),
}


@pytest.mark.parametrize('case', ADD_REFUSALS)
def test_add_one_off_refusals(world, case):
    arrange, body, code, expected = ADD_REFUSALS[case]
    arrange(world)
    before = _state(world)

    response = _add(world, **body)

    assert response.status_code == code, response.data
    assert set(response.data) == {'error'} and isinstance(response.data['error'], str)
    assert response.data['error']
    if expected is not None:
        assert response.data == expected
    assert _state(world) == before


def test_add_one_off_refuses_a_teacher_who_is_not_the_students(world):
    _draft(world)
    stranger = _teacher(world, 'Not', 'Assigned', assigned=False)
    removed = _teacher(world, 'Gone', 'Away', is_active=False)
    before = _state(world)

    responses = [_add(world, teacher=stranger.pk), _add(world, teacher=removed.pk)]

    assert [(r.status_code, r.data) for r in responses] == [(400, NOT_ASSIGNED)] * 2
    assert _state(world) == before


def test_add_one_off_never_reaches_another_school(
    world, second_school, second_school_settings,
):
    _draft(world)
    far_teacher = User.objects.create_user(
        email='far.teacher@rows.test', password='x', user_type='teacher', first_name='Far',
        last_name='Teacher', school=second_school, is_approved=True,
    )
    far_student = User.objects.create_user(
        email='far@rows.test', password='x', user_type='student', first_name='far',
        last_name='Rows', school=second_school, is_approved=True,
        student_billing_enabled=True,
    )
    far_student.assigned_teachers.add(far_teacher)
    world.student.assigned_teachers.add(far_teacher)
    before = _state(world)

    responses = [
        _add(world, student=far_student.pk, teacher=far_teacher.pk),
        _add(world, teacher=far_teacher.pk),
    ]

    assert [(r.status_code, r.data) for r in responses] == [
        (404, {'error': 'Student not found'}), (404, {'error': 'Teacher not found'})]
    assert _state(world) == before
    assert not MonthlyInvoiceBatch.objects.filter(school=second_school).exists()


def test_add_and_change_length_are_for_management_only(world):
    row = world.row(NEXT, day=10)
    world.draft()
    before = _state(world)
    body = {
        'student': world.student.pk, 'teacher': world.teacher.pk,
        'scheduled_date': NEXT.replace(day=20).isoformat(), 'start_time': '10:00',
        'duration': str(HALF), 'lesson_type': 'online',
    }

    responses = [
        world.as_teacher.post(reverse('management_batch_item_one_off'), body, format='json'),
        world.as_teacher.patch(
            reverse('management_batch_item_length', kwargs={'item_id': row.pk}),
            {'duration': str(HALF)}, format='json'),
        world.as_teacher.get(reverse(
            'management_pre_billing_family',
            kwargs={'invoice_id': PreBillingInvoice.objects.get().pk})),
    ]

    assert [r.status_code for r in responses] == [403] * 3
    assert _state(world) == before


# ---------------------------------------------------------------------------
# Change length
# ---------------------------------------------------------------------------

def test_change_length_updates_row_and_amount_not_schedule(world):
    schedule = world.weekly()
    draft = world.draft()
    row, *others = world.rows()
    untouched = _row_facts(others)

    response = _set_length(world, row.pk)

    assert response.status_code == 200, response.data
    assert set(response.data) == ROW_KEYS
    assert (response.data['id'], response.data['duration']) == (row.pk, '0.50')
    assert Decimal(response.data['student_charge']) == world.rate * HALF
    assert Decimal(response.data['teacher_payment']) == world.teacher_rate * HALF
    row.refresh_from_db()
    schedule.refresh_from_db()
    assert (row.duration, schedule.duration) == (HALF, Decimal('1.00'))
    assert _row_facts(world.rows()[1:]) == untouched
    total = (len(others) + HALF) * world.rate
    assert PreBillingInvoice.objects.get(pk=draft.pk).amount == total
    assert set(_draft_amounts(world, draft)) == {total}
    # Generate Drafts and the teacher opening the month leave the new length.
    world.generate()
    world.open_month_as_teacher(NEXT)
    row.refresh_from_db()
    assert row.duration == HALF


def test_change_length_keeps_an_override_price(world):
    world.row(NEXT, day=10)
    draft = world.draft()
    price = _price(world)
    row = _added(world, price_override=str(price))
    longer = Decimal('0.75')

    response = _set_length(world, row.pk, {'duration': str(longer)})

    assert response.status_code == 200, response.data
    assert (response.data['price_override'], response.data['student_charge']) == (
        str(price), str(price))
    assert Decimal(response.data['teacher_payment']) == world.teacher_rate * longer
    assert set(_draft_amounts(world, draft)) == {world.rate + price}


def _skipped(world):
    row = world.row(NEXT, day=10)
    world.row(NEXT, day=17)
    assert world.toggle('skip', world.draft(), row).status_code == 200
    return row


def _not_held(world):
    row = world.row(NEXT, day=10, status='teacher_cancelled')
    world.row(NEXT, day=17)
    world.draft()
    return row


def _line_of(arrange):
    def arranged(world):
        row = world.row(NEXT, day=10)
        arrange(world)
        return row
    return arranged


def _a_draft_line(world):
    row = world.row(NEXT, day=10)
    world.draft()
    return row


LENGTH_REFUSALS = {
    'invoice sent': (_line_of(lambda w: w.invoice(NEXT, 'sent', w.rate)), None, NOT_A_DRAFT),
    'invoice paid': (_line_of(lambda w: w.invoice(NEXT, 'paid', w.rate)), None, NOT_A_DRAFT),
    'no invoice': (_line_of(lambda w: None), None, NO_DRAFT),
    'student billing off': (
        _line_of(lambda w: (w.draft(), User.objects.filter(pk=w.student.pk).update(
            student_billing_enabled=False))),
        None, BILLING_OFF),
    'lesson skipped': (_skipped, None, NOT_A_LINE),
    'lesson not held': (_not_held, None, NOT_A_LINE),
    'another key': (
        _a_draft_line, {'duration': '0.50', 'status': 'cancelled'},
        {'error': 'Unknown field: status'}),
    'price in the body': (
        _a_draft_line, {'duration': '0.50', 'price_override': '1.00'},
        {'error': 'Unknown field: price_override'}),
    'no body': (_a_draft_line, {}, {'error': 'duration: This field is required.'}),
    'zero': (
        _a_draft_line, {'duration': '0.00'},
        {'error': 'duration: Duration must be greater than 0.'}),
    'negative': (_a_draft_line, {'duration': '-0.50'}, None),
    'three decimals': (_a_draft_line, {'duration': '0.333'}, None),
    'not a number': (_a_draft_line, {'duration': 'long'}, None),
}


@pytest.mark.parametrize('case', LENGTH_REFUSALS)
def test_change_length_refusals(world, case):
    arrange, body, expected = LENGTH_REFUSALS[case]
    row = arrange(world)
    before = _state(world)

    response = _set_length(world, row.pk, body)

    assert response.status_code == 400, response.data
    assert set(response.data) == {'error'} and isinstance(response.data['error'], str)
    assert response.data['error']
    if expected is not None:
        assert response.data == expected
    assert _state(world) == before


def test_change_length_never_reaches_another_school(
    world, second_school, second_school_settings,
):
    far_teacher = User.objects.create_user(
        email='far.teacher@rows.test', password='x', user_type='teacher', first_name='Far',
        last_name='Teacher', school=second_school, is_approved=True,
    )
    far_student = User.objects.create_user(
        email='far@rows.test', password='x', user_type='student', first_name='far',
        last_name='Rows', school=second_school, is_approved=True,
        student_billing_enabled=True,
    )
    far_row = BatchLessonItem.objects.create(
        batch=MonthlyInvoiceBatch.objects.create(
            teacher=far_teacher, school=second_school, month=NEXT.month, year=NEXT.year),
        student=far_student, scheduled_date=NEXT.replace(day=10), start_time=time(15, 0),
        duration=Decimal('1.00'), lesson_type='online',
        teacher_rate=second_school_settings.online_teacher_rate,
        student_rate=second_school_settings.online_student_rate, status='confirmed',
    )
    PreBillingInvoice.objects.create(
        student=far_student, school=second_school, status='draft', amount=Decimal('0.00'),
        period_start=NEXT,
        period_end=NEXT.replace(day=calendar.monthrange(NEXT.year, NEXT.month)[1]),
    )

    responses = [_set_length(world, far_row.pk), _set_length(world, far_row.pk + 1000)]

    assert [(r.status_code, r.data) for r in responses] == [
        (404, {'error': 'Lesson not found'})] * 2
    far_row.refresh_from_db()
    assert far_row.duration == Decimal('1.00')


# ---------------------------------------------------------------------------
# The teacher never sets a price
# ---------------------------------------------------------------------------

def test_teacher_cannot_write_price_override(world):
    world.row(THIS, day=10)
    world.draft(THIS)
    price = _price(world)
    row = _added(world, first=THIS, price_override=str(price))
    batch_id = {'batch_id': row.batch_id}
    lower = {'price_override': '1.00'}

    put = _teacher_item(world, 'put', row, {**lower, 'teacher_notes': 'seen'})
    added = world.as_teacher.post(
        reverse('batch_add_lesson', kwargs=batch_id),
        {'student': world.student.pk, 'scheduled_date': THIS.replace(day=12).isoformat(),
         'start_time': '11:00', 'duration': '0.50', 'lesson_type': 'online',
         'status': 'completed', 'teacher_notes': '', **lower},
        format='json')
    bulk = world.as_teacher.put(
        reverse('batch_lesson_items_bulk', kwargs=batch_id),
        {'item_ids': [row.pk], 'status': 'completed', **lower}, format='json')
    world.month(THIS, 'approved')
    adjusted = world.as_teacher.patch(
        reverse('teacher_batch_adjustment_item', kwargs={**batch_id, 'item_id': row.pk}),
        {'teacher_notes': 'adjusted', **lower}, format='json')
    seen = world.as_teacher.get(reverse('batch_detail', kwargs=batch_id))

    assert [r.status_code for r in (put, added, bulk, adjusted, seen)] == [
        200, 400, 200, 200, 200]
    assert added.data['fields'] == ['price_override']
    row.refresh_from_db()
    assert (row.price_override, row.teacher_notes) == (price, 'adjusted')
    assert not BatchLessonItem.objects.filter(price_override=Decimal('1.00')).exists()
    # The teacher reads the price management set.
    assert put.data['price_override'] == str(price)
    shown = {item['id']: item for item in seen.data['lesson_items']}
    assert (shown[row.pk]['price_override'], shown[row.pk]['student_charge']) == (
        str(price), str(price))


def test_management_lesson_edit_does_not_write_the_price(world):
    """The price is set by Add lesson only; the other management edits leave it."""
    world.row(NEXT, day=10)
    world.draft()
    price = _price(world)
    row = _added(world, price_override=str(price))
    world.month(NEXT, 'submitted')

    response = world.mgmt.patch(
        reverse('management_edit_lesson_notes',
                kwargs={'batch_id': row.batch_id, 'item_id': row.pk}),
        {'admin_notes': 'checked', 'price_override': '1.00'}, format='json')

    assert response.status_code == 200, response.data
    row.refresh_from_db()
    assert (row.price_override, row.admin_notes) == (price, 'checked')


# ---------------------------------------------------------------------------
# An approved month is closed
# ---------------------------------------------------------------------------

def _edit(world, action, draft, row):
    if action == 'add':
        return _add(world)
    if action == 'length':
        return _set_length(world, row.pk)
    return world.toggle(action, draft, row)


@pytest.mark.parametrize('action', ['add', 'length', 'skip', 'restore'])
def test_edits_refused_when_batch_approved(world, action):
    row = world.row(NEXT, day=10)
    world.row(NEXT, day=17)
    draft = world.draft()
    if action == 'restore':
        assert world.toggle('skip', draft, row).status_code == 200
    world.month(NEXT, 'approved')
    before = _state(world)

    response = _edit(world, action, draft, row)

    assert (response.status_code, response.data) == (400, MONTH_APPROVED)
    assert _state(world) == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('action', ['add', 'length'])
def test_edit_waits_for_the_month_lock_and_is_refused_once_approved(world, action):
    """An approval that holds the month first wins: the edit waits, then is refused."""
    row = world.row(NEXT, day=10)
    draft = world.draft()
    batch = world.month(NEXT, 'submitted')
    before = _state(world)
    holding, release = threading.Event(), threading.Event()
    errors = []

    def approve_and_hold():
        try:
            with transaction.atomic():
                held = MonthlyInvoiceBatch.objects.select_for_update().get(pk=batch.pk)
                held.status = 'approved'
                held.save()
                holding.set()
                release.wait(timeout=30)
        except Exception as exc:  # noqa: BLE001 — surfaced in the assertion below
            errors.append(repr(exc))
        finally:
            connection.close()

    approval = threading.Thread(target=approve_and_hold)
    approval.start()
    assert holding.wait(timeout=30)
    # The edit waits for the month; the approval commits one second later.
    timer = threading.Timer(1.0, release.set)
    timer.start()
    try:
        response = _edit(world, action, draft, row)
    finally:
        release.set()
        timer.cancel()
        approval.join()

    assert errors == []
    assert (response.status_code, response.data) == (400, MONTH_APPROVED)
    assert _state(world) == before
    assert MonthlyInvoiceBatch.objects.get(pk=batch.pk).status == 'approved'


# ---------------------------------------------------------------------------
# The added lesson is a row like any other (MAP-400, MAP-426)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('pricing', ['standard', 'priced', 'no charge'])
def test_one_off_survives_schedule_edit_pause_and_resume(world, pricing):
    schedule = world.weekly()
    draft = world.draft()
    body = {
        'standard': {}, 'priced': {'price_override': str(_price(world))},
        'no charge': {'no_charge': True},
    }[pricing]
    row = _added(world, **body)
    line = _line(world, draft, row)
    pause = reverse('student_pause_lessons', args=[world.student.pk])

    def kept():
        fresh = BatchLessonItem.objects.get(pk=row.pk)
        return _row_facts([fresh]), fresh.price_override, fresh.is_one_off, _line(
            world, draft, row)

    expected = (_row_facts([row]), row.price_override, True, line)
    assert line and kept() == expected

    world.edit_schedule(schedule, day_of_week=2, lesson_type='in_person', duration='0.75')
    assert kept() == expected
    paused = world.mgmt.post(
        pause, {'pause_start': NEXT.isoformat(), 'pause_end': None}, format='json')
    assert paused.status_code == 200, paused.data
    assert [r.pk for r in world.rows()] == [row.pk]
    assert kept() == expected
    resumed = world.mgmt.post(pause, {'pause_start': None, 'pause_end': None}, format='json')
    assert resumed.status_code == 200, resumed.data
    assert len(world.rows()) > 1
    assert kept() == expected
    world.edit_schedule(schedule, teacher=world.add_teacher('second').pk)
    assert kept() == expected
    world.edit_schedule(schedule, is_active=False)
    assert [r.pk for r in world.rows()] == [row.pk]
    assert kept() == expected


def test_skip_and_restore_on_a_one_off_keep_its_price(world):
    world.row(NEXT, day=10)
    draft = world.draft()
    price = _price(world)
    row = _added(world, price_override=str(price))

    skipped = world.toggle('skip', draft, row)

    assert skipped.status_code == 200, skipped.data
    assert row.pk not in {line['id'] for line in skipped.data['lessons']}
    assert Decimal(skipped.data['amount']) == world.rate
    row.refresh_from_db()
    assert (row.status, row.billing_excluded, row.price_override) == ('cancelled', True, price)
    assert row.calculate_student_charge() == 0
    locked = _teacher_item(world, 'put', row, {'status': 'completed'})
    assert (locked.status_code, locked.data) == (400, LOCKED_ERROR)

    restored = world.toggle('restore', draft, row)

    assert restored.status_code == 200, restored.data
    charges = {line['id']: line['charge'] for line in restored.data['lessons']}
    assert charges[row.pk] == str(price)
    assert set(_draft_amounts(world, draft)) == {world.rate + price}


# ---------------------------------------------------------------------------
# The price is what the family pays: approval, payroll, Send
# ---------------------------------------------------------------------------

def test_approval_charges_the_override(world):
    plain = world.row(THIS, day=1)
    world.draft(THIS)
    price, no_show_price = _price(world), _price(world) / 2
    priced = _added(world, first=THIS, day=2, price_override=str(price))
    no_show = _added(world, first=THIS, day=3, price_override=str(no_show_price))
    free = _added(world, first=THIS, day=4, no_charge=True)
    free_no_show = _added(world, first=THIS, day=5, no_charge=True)
    BatchLessonItem.objects.filter(pk__in=[no_show.pk, free_no_show.pk]).update(
        status='forfeited')
    charged = world.rate + price + no_show_price
    funded = charged + world.rate
    world.post('pre_billing_payment', funded,
               source_invoice=world.invoice(LAST, 'paid', funded))

    batch = world.approve(THIS)

    def ledger_rows(row):
        return sorted(
            CreditTransaction.objects.filter(source_batch_item=row)
            .values_list('type', 'amount'))

    assert ledger_rows(plain) == [('lesson_charge', world.rate)]
    assert ledger_rows(priced) == [('lesson_charge', price)]
    assert ledger_rows(no_show) == [('lesson_charge', no_show_price)]
    assert ledger_rows(free) == [] and ledger_rows(free_no_show) == []
    account = world.account()
    assert (account.balance, account.needs_attention) == (funded - charged, False)
    assert StudentInvoice.objects.get(batch=batch, student=world.student).amount == charged
    # Nothing of the month is left to bill later.
    due = lesson_rows.amount_due(world.student, world.school, NEXT)
    assert (due.earlier_uncharged, due.amount) == (0, 0)

    # Payroll: the no-show record carries the price; teacher pay never does.
    generated = world.mgmt.post(
        reverse('management_generate_teacher_invoice', kwargs={'batch_id': batch.pk}))
    assert generated.status_code == 200, generated.content
    assert ledger_rows(no_show) == [
        ('forfeited', no_show_price), ('lesson_charge', no_show_price)]
    assert ledger_rows(free_no_show) == []
    batch.refresh_from_db()
    assert batch.invoice.total_amount == world.teacher_rate * (1 + 4 * HALF)


def test_send_issues_the_override_price(world):
    world.row(NEXT, day=10)
    draft = world.draft()
    price = _price(world)
    priced = _added(world, day=20, price_override=str(price))
    free = _added(world, day=21, no_charge=True)
    expected = world.open(draft)

    _, helcim, email = world.send(draft)

    draft.refresh_from_db()
    assert draft.amount == world.rate + price
    assert str(draft.amount) == expected['amount']
    assert _helcim_total(helcim) == draft.amount
    (emailed,) = email.args[0].children
    assert emailed.amount == draft.amount
    prices = {line['sku']: Decimal(str(line['price'])) for line in helcim['line_items']}
    assert prices[f'LESSON-{priced.pk}'] == price
    assert prices[f'LESSON-{free.pk}'] == 0  # the $0.00 line is sent (ruling O12)
    issued = {line['id']: line['charge'] for line in draft.issued_items}
    assert (issued[priced.pk], issued[free.pk]) == (str(price), '0.00')

"""
MAP-399 — seed_family_test (stage ``switch``) and its teardown.

The seed is the owner's one-command setup for every billing-redesign ticket,
so it must give the same family on every run and be fully removable.
"""
from io import StringIO

import pytest
from django.core.management import call_command

from billing.models import (
    BillableContact,
    Lesson,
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
)


def _seed(*args):
    out = StringIO()
    call_command('seed_family_test', '--stage=switch', *args, stdout=out)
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


def test_teardown_removes_seed_family():
    _seed()

    call_command('teardown_billing_test', stdout=StringIO())

    assert not User.objects.filter(user_type__in=('teacher', 'student')).exists()
    assert not BillableContact.objects.exists()
    assert not RecurringLessonsSchedule.objects.exists()
    assert not Lesson.objects.exists()
    # The school and the management login are the bootstrap, not the family.
    assert School.objects.count() == 1
    assert User.objects.filter(user_type='management').count() == 1

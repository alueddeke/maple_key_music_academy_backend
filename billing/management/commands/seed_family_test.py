"""
Seed the billing-redesign test family (MAP-399; every later redesign ticket
adds a stage). The owner never sets a situation up by hand.

Usage:
    docker compose exec api python manage.py seed_family_test --stage=switch
    docker compose exec api python manage.py seed_family_test --stage=switch \
        --contact-email=me@example.com --month=1 --year=2027

Running it again resets the test family to the stage (idempotent). Every
user it creates is @maplekeytest.com, so teardown_billing_test removes the
family; the School, its settings and the management login belong to
ensure_e2e_users and are left in place by the teardown.

What every stage creates:
  - School + management login (ensure_e2e_users) and SchoolSettings if missing
  - Teachers Alex Rivera and Jordan Blake
  - Parent Pat Tester, primary contact on Ava Tester and Ben Tester
  - Ava and Ben: Sunday, 45 minutes, in person, with Alex, $100/hr
    (4:30 PM and 5:15 PM)
  - Hank Handbilled with his own parent and a Sunday 6:00 PM schedule with
    Alex; Student Billing is always Off for him

Stages:
  switch  — everything above, Student Billing Off for all three students,
            no drafts.
"""

import datetime
from decimal import Decimal

from django.contrib.auth.hashers import make_password
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from billing.models import (
    BatchLessonItem,
    BillableContact,
    CreditTransaction,
    Invoice,
    InvoiceSendItem,
    InvoiceSendRun,
    Lesson,
    MonthlyInvoiceBatch,
    PreBillingInvoice,
    RecurringLessonsSchedule,
    School,
    SchoolSettings,
    StudentCreditAccount,
    StudentInvoice,
    User,
)
from billing.services.rates import resolve_rates

TEST_DOMAIN = '@maplekeytest.com'
PASSWORD = 'testpass123'
FRONTEND_URL = 'http://localhost:5173'

MANAGER_EMAIL = f'e2e.manager{TEST_DOMAIN}'
TEACHER_EMAIL = f'testteacher{TEST_DOMAIN}'
TEACHER_2_EMAIL = f'testteacher2{TEST_DOMAIN}'
DEFAULT_CONTACT_EMAIL = f'family.tester{TEST_DOMAIN}'

STAGES = ('switch',)

SUNDAY = 6
LESSON_HOURS = Decimal('0.75')
STUDENT_RATE = Decimal('100.00')
TEACHER_HOURLY_RATE = Decimal('60.00')

TEACHERS = [
    {'email': TEACHER_EMAIL, 'first_name': 'Alex', 'last_name': 'Rivera',
     'phone_number': '4161234567'},
    {'email': TEACHER_2_EMAIL, 'first_name': 'Jordan', 'last_name': 'Blake',
     'phone_number': '4161234568'},
]

PAT = {'first_name': 'Pat', 'last_name': 'Tester', 'phone': '9055550101',
       'street_address': '10 Family Lane', 'postal_code': 'M5V 1J2'}
HARRIET = {'first_name': 'Harriet', 'last_name': 'Handbilled', 'phone': '9055550102',
           'street_address': '20 Ledger Road', 'postal_code': 'M6G 3B4'}
HARRIET_EMAIL = f'harriet.handbilled{TEST_DOMAIN}'

# contact: the parent dict; contact_email None = the --contact-email value.
STUDENTS = [
    {'email': f'ava.tester{TEST_DOMAIN}', 'first_name': 'Ava', 'last_name': 'Tester',
     'start_time': datetime.time(16, 30), 'contact': PAT, 'contact_email': None},
    {'email': f'ben.tester{TEST_DOMAIN}', 'first_name': 'Ben', 'last_name': 'Tester',
     'start_time': datetime.time(17, 15), 'contact': PAT, 'contact_email': None},
    {'email': f'hank.handbilled{TEST_DOMAIN}', 'first_name': 'Hank', 'last_name': 'Handbilled',
     'start_time': datetime.time(18, 0), 'contact': HARRIET, 'contact_email': HARRIET_EMAIL},
]


def _next_month(today):
    if today.month == 12:
        return today.year + 1, 1
    return today.year, today.month + 1


def _prev_month(year, month):
    if month == 1:
        return year - 1, 12
    return year, month - 1


def _upsert_user(email, school, user_type, **fields):
    """Create the user, or put an existing one back to the seeded values."""
    values = {
        'user_type': user_type,
        'school': school,
        'is_active': True,
        'is_approved': True,
        'status': 'active',
        'student_billing_enabled': False,
        **fields,
    }
    user, created = User.objects.get_or_create(
        email=email, defaults={**values, 'password': make_password(PASSWORD)},
    )
    if not created:
        for name, value in values.items():
            setattr(user, name, value)
        user.password = make_password(PASSWORD)
        user.save()
    return user


def _reset_family_records(students, teachers):
    """Delete everything billing has recorded for the family, dependents first."""
    student_ids = [s.id for s in students]
    teacher_ids = [t.id for t in teachers]

    invoice_ids = list(
        PreBillingInvoice.objects.filter(student_id__in=student_ids).values_list('id', flat=True)
    )
    run_ids = list(
        InvoiceSendItem.objects.filter(invoice_id__in=invoice_ids)
        .values_list('run_id', flat=True).distinct()
    )
    InvoiceSendItem.objects.filter(invoice_id__in=invoice_ids).delete()
    InvoiceSendRun.objects.filter(id__in=run_ids, items__isnull=True).delete()

    CreditTransaction.objects.filter(account__student_id__in=student_ids).delete()
    StudentCreditAccount.objects.filter(student_id__in=student_ids).delete()
    PreBillingInvoice.objects.filter(id__in=invoice_ids).delete()

    # Any batch of the two seed teachers that holds a family lesson goes
    # whole: an approved batch left behind would block the next test month.
    batch_ids = list(
        BatchLessonItem.objects
        .filter(student_id__in=student_ids, batch__teacher_id__in=teacher_ids)
        .values_list('batch_id', flat=True).distinct()
    )
    StudentInvoice.objects.filter(batch_id__in=batch_ids).delete()
    StudentInvoice.objects.filter(student_id__in=student_ids).delete()
    BatchLessonItem.objects.filter(batch_id__in=batch_ids).update(created_lesson=None)
    teacher_invoice_ids = list(
        MonthlyInvoiceBatch.objects.filter(id__in=batch_ids, invoice__isnull=False)
        .values_list('invoice_id', flat=True)
    )
    MonthlyInvoiceBatch.objects.filter(id__in=batch_ids).update(invoice=None)
    Invoice.objects.filter(id__in=teacher_invoice_ids).delete()
    MonthlyInvoiceBatch.objects.filter(id__in=batch_ids).delete()
    BatchLessonItem.objects.filter(student_id__in=student_ids).delete()

    Lesson.objects.filter(student_id__in=student_ids).delete()
    RecurringLessonsSchedule.objects.filter(student_id__in=student_ids).delete()
    BillableContact.objects.filter(student_id__in=student_ids).delete()


class Command(BaseCommand):
    help = 'Seed (or reset) the billing-redesign test family at a named stage.'

    def add_arguments(self, parser):
        parser.add_argument('--stage', required=True, choices=STAGES,
                            help='Situation to set up. Stages: ' + ', '.join(STAGES))
        parser.add_argument('--contact-email', default=DEFAULT_CONTACT_EMAIL,
                            help="Pat Tester's email, so invoice emails reach your own inbox "
                                 f'(default {DEFAULT_CONTACT_EMAIL})')
        parser.add_argument('--month', type=int, help='Billing month 1-12 (default: next month)')
        parser.add_argument('--year', type=int, help='Billing year (default: next month)')

    def handle(self, *args, **options):
        month, year = options['month'], options['year']
        if (month is None) != (year is None):
            raise CommandError('--month and --year must be given together.')
        if month is None:
            year, month = _next_month(datetime.date.today())
        if not 1 <= month <= 12:
            raise CommandError('--month must be 1-12.')
        contact_email = options['contact_email'].strip().lower()

        # School + management login; both are left alone when they exist.
        call_command('ensure_e2e_users', stdout=self.stdout)
        school = School.objects.first()
        SchoolSettings.get_settings_for_school(school)

        with transaction.atomic():
            self._seed(school, month, year, contact_email)

        self._print_summary(options['stage'], month, year, contact_email)

    def _seed(self, school, month, year, contact_email):
        teachers = [
            _upsert_user(
                t['email'], school, 'teacher',
                first_name=t['first_name'], last_name=t['last_name'],
                phone_number=t['phone_number'], hourly_rate=TEACHER_HOURLY_RATE,
            )
            for t in TEACHERS
        ]
        alex = teachers[0]
        students = [
            _upsert_user(
                s['email'], school, 'student',
                first_name=s['first_name'], last_name=s['last_name'],
            )
            for s in STUDENTS
        ]
        _reset_family_records(students, teachers)

        # Schedules start the month before the billing month, so the current
        # month has lessons for the teacher to submit.
        start_year, start_month = _prev_month(year, month)
        schedule_start = datetime.date(start_year, start_month, 1)
        teacher_rate, _ = resolve_rates(school, alex, 'in_person')

        for student, spec in zip(students, STUDENTS):
            student.assigned_teachers.set([alex])
            BillableContact.objects.create(
                student=student,
                school=school,
                contact_type='parent',
                email=spec['contact_email'] or contact_email,
                city='Toronto',
                province='ON',
                is_primary=True,
                **spec['contact'],
            )
            RecurringLessonsSchedule.objects.create(
                teacher=alex,
                student=student,
                school=school,
                day_of_week=SUNDAY,
                start_time=spec['start_time'],
                duration=LESSON_HOURS,
                lesson_type='in_person',
                teacher_rate=teacher_rate,
                student_rate=STUDENT_RATE,
                is_active=True,
                start_date=schedule_start,
            )
            # One past trial lesson: without any history the first row of the
            # teacher's month would be turned into a free trial.
            Lesson.objects.create(
                teacher=alex,
                student=student,
                school=school,
                lesson_type='in_person',
                is_trial=True,
                teacher_rate=teacher_rate,
                student_rate=Decimal('0.00'),
                scheduled_date=datetime.datetime.combine(
                    schedule_start - datetime.timedelta(days=28),
                    spec['start_time'],
                    tzinfo=datetime.timezone.utc,
                ),
                duration=LESSON_HOURS,
                status='completed',
            )

    def _print_summary(self, stage, month, year, contact_email):
        out = self.stdout.write
        out('')
        out(self.style.SUCCESS(f'Test family ready — stage: {stage}'))
        out(f'  Billing month: {year}-{month:02d}')
        out(f'  Parent Pat Tester: {contact_email}')
        out('  Students: Ava Tester, Ben Tester (Student Billing Off), '
            'Hank Handbilled (always Off)')
        out('')
        out(f'  Logins ({FRONTEND_URL}, password for all: {PASSWORD})')
        out(f'    Management:              {MANAGER_EMAIL}')
        out(f'    Teacher (Alex Rivera):   {TEACHER_EMAIL}')
        out(f'    Teacher 2 (Jordan Blake): {TEACHER_2_EMAIL}')
        out('')
        out(f'  Open first: {FRONTEND_URL}/management/students')
        out(f'  Reset: run the same command again. Remove: teardown_billing_test')

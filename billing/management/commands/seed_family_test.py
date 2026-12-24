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
  drafts  — Student Billing On for Ava and Ben. Alex's Monthly Invoice for the
            billing month exists with every lesson, and Ava and Ben each have a
            draft read from it ($75.00 a lesson). Nothing is sent. (MAP-400)
            The closing message says when the Helcim token or the email key
            is not set, because Send to family needs both. (MAP-402)

  sent    — stage drafts, the first Sunday skipped for Ava and Ben, then the
            family sent through Send to family: a real invoice for each child
            on the Helcim TEST account and one email to the contact. Stops
            when no Helcim token is configured. (MAP-391, MAP-402)

--pay (stage sent): marks the sent invoices paid through the same webhook
processing a Helcim payment goes through. No Helcim call, no tunnel.

--with-unspent-prepayment (stage drafts): Ava also has a paid $150.00 invoice
for the month before, covering its first two Sundays; the other Sundays are
skipped. The money is in the wallet and no lesson has been charged yet. Ava's
draft must still ask for the full month.

--with-credit-covering=ava|ben|both (stage drafts): the child's wallet already
holds the whole amount of the draft, as if the family had paid it, so the
draft lists its lessons and asks for $0.00. One child: the family email lists
that child with "No payment needed this month." Both: nothing to send.
(MAP-402)

Running it again also clears the office's note to the test family.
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
    FamilyInvoiceNote,
    HelcimWebhookEvent,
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
from django.conf import settings

from billing.services import family_sending, ledger, lesson_rows
from billing.services.family_email import family_key
from billing.services.webhook_processing import process_webhook_event
from billing.services.rates import resolve_rates

TEST_DOMAIN = '@maplekeytest.com'
PASSWORD = 'testpass123'
FRONTEND_URL = 'http://localhost:5173'

MANAGER_EMAIL = f'e2e.manager{TEST_DOMAIN}'
TEACHER_EMAIL = f'testteacher{TEST_DOMAIN}'
TEACHER_2_EMAIL = f'testteacher2{TEST_DOMAIN}'
DEFAULT_CONTACT_EMAIL = f'family.tester{TEST_DOMAIN}'

STAGES = ('switch', 'drafts', 'sent')
SWITCHED_ON = ('Ava', 'Ben')
CREDIT_COVERING = {'ava': ('Ava',), 'ben': ('Ben',), 'both': ('Ava', 'Ben')}
PREPAID_LESSONS = 2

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
    if invoice_ids:
        # Payment events on the family's numbers (--pay); every number our
        # sends use starts MK{invoice pk}-.
        HelcimWebhookEvent.objects.filter(
            invoice_id__regex=r'^MK(' + '|'.join(map(str, invoice_ids)) + r')-',
        ).delete()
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
    family_notes_of(students).delete()
    BillableContact.objects.filter(student_id__in=student_ids).delete()


def family_notes_of(students):
    """
    The office's notes to the students' families. A note has no student: it is
    found by the family's email, which is the contact's (it can be the owner's
    own address, see --contact-email) or, without a contact, the student's
    own. Read it before the contacts are deleted.
    """
    emails = [student.email for student in students] + list(
        BillableContact.objects.filter(student__in=students).values_list('email', flat=True)
    )
    return FamilyInvoiceNote.objects.filter(
        school_id__in={student.school_id for student in students},
        contact_email__in={family_key(email) for email in emails},
    )


class Command(BaseCommand):
    help = 'Seed (or reset) the billing-redesign test family at a named stage.'

    def add_arguments(self, parser):
        parser.add_argument('--stage', required=True, choices=STAGES,
                            help='Situation to set up. Stages: ' + ', '.join(STAGES))
        parser.add_argument('--contact-email', default=DEFAULT_CONTACT_EMAIL,
                            help="Pat Tester's email, so invoice emails reach your own inbox "
                                 f'(default {DEFAULT_CONTACT_EMAIL})')
        parser.add_argument('--with-unspent-prepayment', action='store_true',
                            help='Stage drafts only: Ava also has a paid $150.00 invoice for the '
                                 'month before, whose lessons are not charged yet')
        parser.add_argument('--with-credit-covering', choices=sorted(CREDIT_COVERING),
                            help='Stage drafts only: wallet credit that covers the whole '
                                 "draft of Ava, Ben or both, so it asks for $0.00")
        parser.add_argument('--pay', action='store_true',
                            help='Stage sent only: mark the sent invoices paid, with the '
                                 'ledger writes a Helcim payment makes')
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
        stage, prepayment = options['stage'], options['with_unspent_prepayment']
        if prepayment and stage != 'drafts':
            raise CommandError('--with-unspent-prepayment needs --stage=drafts.')
        covered = CREDIT_COVERING.get(options['with_credit_covering'], ())
        if covered and stage != 'drafts':
            raise CommandError('--with-credit-covering needs --stage=drafts.')
        pay = options['pay']
        if pay and stage != 'sent':
            raise CommandError('--pay needs --stage=sent.')

        # School + management login; both are left alone when they exist.
        call_command('ensure_e2e_users', stdout=self.stdout)
        school = School.objects.first()
        SchoolSettings.get_settings_for_school(school)
        if stage == 'sent' and not (school.helcim_api_token or settings.HELCIM_API_TOKEN):
            raise CommandError(
                'Stage sent sends real invoices: set the Helcim TEST account token '
                '(HELCIM_API_TOKEN) first. Nothing was changed.'
            )

        with transaction.atomic():
            alex, students = self._seed(school, month, year, contact_email)
            if stage in ('drafts', 'sent'):
                self._seed_drafts(school, alex, students, month, year, prepayment)
                self._cover_with_credit(school, students, month, year, covered)
            if stage == 'sent':
                self._skip_first_sunday(school, students, month, year)
        # Helcim and the email are outside the seed's transaction.
        if stage == 'sent':
            self._send_drafts(school, month, year)
        if pay:
            self._pay_sent(school, month, year)

        self._print_summary(school, stage, month, year, contact_email, prepayment)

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
        return alex, students

    def _seed_drafts(self, school, alex, students, month, year, prepayment):
        """Through the same services the app uses, so the rows and amounts are real."""
        switched_on = [s for s in students if s.first_name in SWITCHED_ON]
        for student in switched_on:
            student.student_billing_enabled = True
            student.save(update_fields=['student_billing_enabled'])
        if prepayment:
            self._seed_unspent_prepayment(
                school, alex, switched_on[0], *_prev_month(year, month),
            )
        for student in switched_on:
            lesson_rows.refresh_draft(student, school, datetime.date(year, month, 1))

    def _family_invoices(self, month, year, status):
        return PreBillingInvoice.objects.filter(
            student__email__endswith=TEST_DOMAIN, status=status,
            period_start=datetime.date(year, month, 1),
        ).select_related('student', 'school').order_by('student__first_name')

    def _skip_first_sunday(self, school, students, month, year):
        period_start = datetime.date(year, month, 1)
        for invoice in self._family_invoices(month, year, 'draft'):
            first = lesson_rows.billable_rows(invoice.student, school, year, month)[0]
            lesson_rows.skip_lesson(invoice, first.id, first.scheduled_date)
            lesson_rows.refresh_draft(invoice.student, school, period_start)

    def _cover_with_credit(self, school, students, month, year, first_names):
        """
        Put the whole amount of the child's draft in the wallet, through the
        ledger: the entry a payment leaves, recorded against the draft as if
        the family had already paid it. The draft then lists its lessons and
        asks for $0.00.
        """
        period_start = datetime.date(year, month, 1)
        for student in students:
            if student.first_name not in first_names:
                continue
            draft = PreBillingInvoice.objects.get(student=student, period_start=period_start)
            account, _ = StudentCreditAccount.objects.get_or_create(
                student=student, school=school,
            )
            ledger.post(
                account, type='pre_billing_payment', amount=draft.amount, source_invoice=draft,
            )
            lesson_rows.refresh_draft(student, school, period_start)

    def _send_drafts(self, school, month, year):
        """Through Send to family: a Helcim invoice for each child, one email per family."""
        handled = set()
        for invoice in self._family_invoices(month, year, 'draft'):
            if invoice.pk in handled:
                continue
            family = family_sending.family_of(school, invoice.pk)
            handled.update(member.pk for member in family.invoices)
            try:
                result = family_sending.send_family(school, invoice.pk)
            except family_sending.FamilyRefused as refused:
                raise CommandError(f'Send to family was refused: {refused}')
            if result['failed']:
                reasons = '; '.join(failure['error'] for failure in result['failed'])
                raise CommandError(
                    f'Send to family did not finish: {reasons} '
                    'Run the command again: it resets the family.'
                )
            if not result['email_sent']:
                self.stdout.write(self.style.WARNING(
                    f"The invoices were created but the email was not sent: "
                    f"{result['email_error']}"
                ))

    def _pay_sent(self, school, month, year):
        """The event a Helcim card payment leaves, already enriched, through the same processing."""
        for invoice in self._family_invoices(month, year, 'sent'):
            event = HelcimWebhookEvent.objects.create(
                school=school,
                helcim_transaction_id=f'seed-pay-{invoice.helcim_invoice_number}',
                raw_payload={'type': 'cardTransaction', 'seed_family_test': True},
                invoice_id=invoice.helcim_invoice_number,
                amount=invoice.amount,
                transaction_status='APPROVED',
                transaction_type='purchase',
            )
            process_webhook_event(event)

    def _seed_unspent_prepayment(self, school, alex, student, year, month):
        lesson_rows.ensure_month_rows(alex, school, year, month)
        period_start = datetime.date(year, month, 1)
        invoice, _ = lesson_rows.refresh_draft(student, school, period_start)
        rows = lesson_rows.billable_rows(student, school, year, month)
        for row in rows[PREPAID_LESSONS:]:
            lesson_rows.skip_lesson(invoice, row.id, row.scheduled_date)

        # What a send and a payment leave behind, without calling Helcim.
        rows = lesson_rows.billable_rows(student, school, year, month)
        invoice.amount = lesson_rows.amount_due(student, school, period_start, rows).amount
        invoice.issued_items = [lesson_rows.row_line(row) for row in rows]
        invoice.issued_excluded_lessons = [
            lesson_rows.excluded_lesson(row)
            for row in lesson_rows.excluded_rows(student, school, year, month)
        ]
        invoice.issued_balance_owing = Decimal('0.00')
        invoice.status = 'paid'
        invoice.send_outcome = 'sent'
        invoice.save()
        account, _ = StudentCreditAccount.objects.get_or_create(student=student, school=school)
        ledger.post(
            account, type='pre_billing_payment', amount=invoice.amount, source_invoice=invoice,
        )

    def _print_summary(self, school, stage, month, year, contact_email, prepayment):
        out = self.stdout.write
        out('')
        out(self.style.SUCCESS(f'Test family ready — stage: {stage}'))
        out(f'  Billing month: {year}-{month:02d}')
        out(f'  Parent Pat Tester: {contact_email}')
        switch = 'Off' if stage == 'switch' else 'On'
        out(f'  Students: Ava Tester, Ben Tester (Student Billing {switch}), '
            'Hank Handbilled (always Off)')
        if stage == 'drafts':
            drafts = PreBillingInvoice.objects.filter(
                student__email__endswith=TEST_DOMAIN, status='draft',
                period_start=datetime.date(year, month, 1),
            ).select_related('student').order_by('student__first_name')
            for draft in drafts:
                out(f'  Draft: {draft.student.get_full_name()} ${draft.amount}')
            # Send to family needs both. Only the names are printed, never a value.
            if not (school.helcim_api_token or settings.HELCIM_API_TOKEN):
                out(self.style.WARNING(
                    '  Helcim token not set (HELCIM_API_TOKEN): Send to family cannot '
                    'create invoices.'
                ))
            if not settings.RESEND_API_KEY:
                out(self.style.WARNING(
                    '  Email key not set (RESEND_API_KEY): the family email will not be sent.'
                ))
        if stage == 'sent':
            sent = PreBillingInvoice.objects.filter(
                student__email__endswith=TEST_DOMAIN,
                period_start=datetime.date(year, month, 1),
            ).select_related('student').order_by('student__first_name')
            for invoice in sent:
                out(f'  {invoice.get_status_display()}: {invoice.student.get_full_name()} '
                    f'${invoice.amount} ({invoice.helcim_invoice_number})')
        if prepayment:
            paid_year, paid_month = _prev_month(year, month)
            paid = PreBillingInvoice.objects.get(
                student__email=STUDENTS[0]['email'], status='paid',
            )
            out(f'  Ava also paid ${paid.amount} for {paid_year}-{paid_month:02d}; '
                'those lessons are not charged yet')
        out('')
        out(f'  Logins ({FRONTEND_URL}, password for all: {PASSWORD})')
        out(f'    Management:              {MANAGER_EMAIL}')
        out(f'    Teacher (Alex Rivera):   {TEACHER_EMAIL}')
        out(f'    Teacher 2 (Jordan Blake): {TEACHER_2_EMAIL}')
        out('')
        first_page = 'students' if stage == 'switch' else 'pre-billing'
        out(f'  Open first: {FRONTEND_URL}/management/{first_page}')
        out(f'  Reset: run the same command again. Remove: teardown_billing_test')

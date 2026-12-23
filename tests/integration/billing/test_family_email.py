"""
MAP-402 — a note and one email per family.

A family is the invoices of one month that share a contact email. The office
writes one note per family and month; the family gets one email that lists
every child.

Months and the World helper are those of test_lesson_rows_truth: `NEXT` is the
month being invoiced, `THIS` an earlier one. Prices come from the school's
settings. Helcim is an in-memory fake; the emails are read from Django's test
outbox, so each test sees the message handed to the provider.
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from billing.models import (
    BatchLessonItem,
    BillableContact,
    CreditTransaction,
    FamilyInvoiceNote,
    InvoiceSendItem,
    InvoiceSendRun,
    Lesson,
    MonthlyInvoiceBatch,
    PreBillingInvoice,
    StudentCreditAccount,
)
from billing.services import ledger
from billing.services.family_email import LINK_PLACEHOLDER, REPLACES_EARLIER
from billing.services.helcim_client import payment_page_url
from tests.integration.billing.test_lesson_rows_truth import NEXT, THIS, World
from tests.integration.billing.test_pre_billing_recall import FakeHelcim

pytestmark = pytest.mark.django_db
User = get_user_model()

NOT_FOUND = {'error': 'Invoice not found'}
NOTE_NOT_TEXT = {'error': 'The note must be text.'}
NOTE_TOO_LONG = {'error': 'The note can be at most 1,000 characters.'}
NOTE_LIMIT = 1000
NO_CONTACT = {'error': 'No primary billing contact for this student'}
NOTHING_TO_SEND = {'error': 'Nothing to send: no payment is needed this month.'}


@pytest.fixture
def world(school, school_settings, teacher_user, management_user):
    return World(school, school_settings, teacher_user, management_user)


@pytest.fixture
def helcim():
    """Helcim as an in-memory fake, at the send service and at the views."""
    fake = FakeHelcim()
    with patch('billing.services.invoice_sending.HelcimClient', fake), \
            patch('billing.views.pre_billing.HelcimClient', fake):
        yield fake


def _contact(student):
    return BillableContact.objects.get(student=student, is_primary=True)


def _name_contact(student, first_name='Pat', last_name='Parent'):
    BillableContact.objects.filter(student=student).update(
        first_name=first_name, last_name=last_name)
    return _contact(student)


def _sibling(world, tag='two', **kwargs):
    """Another child of the first student's family: the same contact email."""
    student = world.add_student(tag, **kwargs)
    BillableContact.objects.filter(student=student).update(email=_contact(world.student).email)
    return student


def _drafts(world, *students, first=NEXT):
    """A lesson and a draft for each student; returns the drafts in that order."""
    for student in students:
        world.row(first, student=student)
    world.generate(first)
    return [PreBillingInvoice.objects.get(student=student, period_start=first) for student in students]


def _url(name, invoice):
    return reverse(name, kwargs={'invoice_id': getattr(invoice, 'pk', invoice)})


def _family(world, invoice):
    response = world.mgmt.get(_url('management_pre_billing_family', invoice))
    assert response.status_code == 200, response.data
    return response.data


def _put_note(world, invoice, body):
    return world.mgmt.put(_url('management_pre_billing_family_note', invoice), body, format='json')


def _save_note(world, invoice, note):
    response = _put_note(world, invoice, {'note': note})
    assert response.status_code == 200, response.data
    return response.data['note']


def _notes():
    return sorted(FamilyInvoiceNote.objects.values_list('contact_email', 'period_start', 'note'))


def _post(world, name, invoice, body=None):
    return world.mgmt.post(_url(name, invoice), body or {}, format='json')


def _send_one(world, invoice):
    """The single-student send, as the invoice's own page does it."""
    response = _post(world, 'management_pre_billing_send', invoice)
    assert response.status_code == 200, response.data
    invoice.refresh_from_db()
    return invoice


def _link(invoice):
    """The payment link the invoice holds now."""
    invoice.refresh_from_db()
    assert invoice.payment_token
    return payment_page_url(invoice.payment_token, invoice.school)


def _cover_with_credit(world, student, amount):
    """Wallet credit, as a waived lesson of an earlier month leaves it."""
    with transaction.atomic():
        ledger.post(
            world.account(student), type='waived_rollover', amount=amount,
            source_batch_item=world.row(THIS, student=student, status='waived'),
        )


def _state():
    """Everything a send, a sync or an email result could change, read fresh."""
    return {
        'invoices': list(PreBillingInvoice.objects.order_by('pk').values()),
        'invoice_history': PreBillingInvoice.history.count(),
        'rows': list(BatchLessonItem.objects.order_by('pk').values()),
        'months': list(MonthlyInvoiceBatch.objects.order_by('pk').values()),
        'contacts': list(BillableContact.objects.order_by('pk').values()),
        'wallets': list(StudentCreditAccount.objects.order_by('pk').values()),
        'ledger': CreditTransaction.objects.count(),
        'notes': list(FamilyInvoiceNote.objects.order_by('pk').values()),
    }


def _preview(world, invoice):
    return world.mgmt.get(_url('management_pre_billing_family_email_preview', invoice))


def _block(text, student):
    """The lines of an email's text about one child."""
    name = student.get_full_name()
    (block,) = [p for p in text.split('\n\n') if p.split('\n')[0].startswith(name)]
    return block.split('\n')


def _paragraphs(message):
    return message.body.split('\n\n')


def _lesson_lines(message):
    return [line for line in message.body.split('\n') if line.endswith(' minutes')]


# ---------------------------------------------------------------------------
# The note (Requirement 1)
# ---------------------------------------------------------------------------

def test_note_saved_once_and_returned_whichever_sibling_opens_the_family(world):
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)

    assert _family(world, first)['note'] == ''
    saved = _save_note(world, second, 'See you at the recital.')

    assert saved == 'See you at the recital.'
    assert _family(world, first)['note'] == saved
    assert _family(world, second)['note'] == saved

    # Saved again from the other child's invoice: still the family's one note.
    _save_note(world, first, 'No lesson on the 24th.')
    assert FamilyInvoiceNote.objects.count() == 1
    assert _family(world, second)['note'] == 'No lesson on the 24th.'


def test_note_is_stored_trimmed_with_plain_line_ends(world):
    (draft,) = _drafts(world, world.student)

    saved = _save_note(world, draft, '  \r\nFirst line.\r\nSecond line.\r\n\r\n ')

    assert saved == 'First line.\nSecond line.'
    assert _family(world, draft)['note'] == saved


def test_note_can_be_cleared(world):
    (draft,) = _drafts(world, world.student)
    _save_note(world, draft, 'A note.')

    assert _save_note(world, draft, '') == ''
    assert _family(world, draft)['note'] == ''


def test_note_put_refuses_over_1000_characters(world):
    (draft,) = _drafts(world, world.student)
    longest = 'n' * NOTE_LIMIT
    _save_note(world, draft, 'Kept.')

    response = _put_note(world, draft, {'note': longest + 'n'})

    assert (response.status_code, response.data) == (400, NOTE_TOO_LONG)
    assert _family(world, draft)['note'] == 'Kept.'
    # The limit counts what is stored: the white space around the text is not.
    assert _save_note(world, draft, f'  {longest}\n') == longest


@pytest.mark.parametrize('body', [{}, {'note': None}, {'note': 5}, {'note': ['a']}, {'note': {'a': 1}}])
def test_note_put_refuses_non_text(world, body):
    (draft,) = _drafts(world, world.student)
    _save_note(world, draft, 'Kept.')

    response = _put_note(world, draft, body)

    assert (response.status_code, response.data) == (400, NOTE_NOT_TEXT)
    assert _family(world, draft)['note'] == 'Kept.'


def test_note_is_per_month_and_per_family(world):
    other_family = world.add_student('zed')
    ours, theirs = _drafts(world, world.student, other_family)
    (earlier,) = _drafts(world, world.student, first=THIS)

    _save_note(world, ours, 'For this family, this month.')

    assert _family(world, theirs)['note'] == ''
    assert _family(world, earlier)['note'] == ''
    _save_note(world, theirs, 'For the other family.')
    _save_note(world, earlier, 'For the earlier month.')
    assert _family(world, ours)['note'] == 'For this family, this month.'
    assert len(_notes()) == 3


def test_sibling_draft_created_later_shows_the_same_note(world):
    (first,) = _drafts(world, world.student)
    _save_note(world, first, 'Written before the sibling had an invoice.')

    (later,) = _drafts(world, _sibling(world))

    assert _family(world, later)['note'] == 'Written before the sibling had an invoice.'
    assert [record['id'] for record in _family(world, first)['invoices']] == [first.pk, later.pk]


def test_note_stays_with_the_old_email_when_the_contact_email_changes(world):
    (draft,) = _drafts(world, world.student)
    contact = _contact(world.student)
    old_email = contact.email
    _save_note(world, draft, 'Written under the first email.')

    contact.email = 'moved@rows.test'
    contact.save()
    assert _family(world, draft)['note'] == ''

    contact.email = f'  {old_email.upper()} '
    contact.save()
    assert _family(world, draft)['note'] == 'Written under the first email.'


def test_note_save_writes_history_with_the_manager(world):
    (draft,) = _drafts(world, world.student)
    other_manager = User.objects.create_user(
        email='second.manager@rows.test', password='x', user_type='management',
        first_name='Second', last_name='Manager', school=world.school, is_approved=True,
    )
    as_other = APIClient()
    as_other.force_authenticate(other_manager)

    _save_note(world, draft, 'First version.')
    response = as_other.put(
        _url('management_pre_billing_family_note', draft), {'note': 'Second version.'}, format='json')
    assert response.status_code == 200, response.data

    note = FamilyInvoiceNote.objects.get()
    assert note.updated_by == other_manager
    versions = list(note.history.order_by('history_id').values_list('note', 'updated_by'))
    assert versions == [
        ('First version.', world.manager.pk), ('Second version.', other_manager.pk),
    ]


def test_note_other_school_invoice_is_404(world, second_school, second_school_settings):
    (draft,) = _drafts(world, world.student)
    outsider = User.objects.create_user(
        email='manager@far.test', password='x', user_type='management',
        first_name='Far', last_name='Manager', school=second_school, is_approved=True,
    )
    as_outsider = APIClient()
    as_outsider.force_authenticate(outsider)

    response = as_outsider.put(
        _url('management_pre_billing_family_note', draft), {'note': 'Not mine.'}, format='json')

    assert (response.status_code, response.data) == (404, NOT_FOUND)
    assert not FamilyInvoiceNote.objects.exists()
    assert _put_note(world, 0, {'note': 'No such invoice.'}).status_code == 404


def test_note_needs_a_management_login(world):
    (draft,) = _drafts(world, world.student)
    url = _url('management_pre_billing_family_note', draft)

    assert world.as_teacher.put(url, {'note': 'x'}, format='json').status_code == 403
    assert APIClient().put(url, {'note': 'x'}, format='json').status_code == 401
    assert not FamilyInvoiceNote.objects.exists()


# ---------------------------------------------------------------------------
# The preview (Requirement 2)
# ---------------------------------------------------------------------------

def test_preview_placeholder_for_unsent_child_and_real_link_for_sent_child(world, helcim):
    contact = _name_contact(world.student)
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    _send_one(world, first)
    _save_note(world, second, 'A note.')

    response = _preview(world, second)

    assert response.status_code == 200, response.data
    assert response.data['to'] == contact.email
    assert response.data['subject'] == f'{world.school.name} — invoice for {NEXT:%B %Y}'
    text = response.data['text']
    assert text.split('\n\n')[:2] == [f'Dear {contact.first_name},', 'A note.']
    assert _block(text, world.student)[-1] == f'  Pay online: {_link(first)}'
    assert _block(text, two)[-1] == f'  Pay online: {LINK_PLACEHOLDER}'
    # The same preview whichever child's invoice names the family.
    assert _preview(world, first).data == response.data


def _covered_by_credit(world):
    (draft,) = _drafts(world, world.student)
    _cover_with_credit(world, world.student, world.rate)
    return draft


def _no_lessons(world):
    return world.invoice(NEXT, 'draft', Decimal('0.00'))


def _already_paid(world):
    return world.invoice(NEXT, 'paid', world.rate)


@pytest.mark.parametrize('arrange', [_covered_by_credit, _no_lessons, _already_paid])
def test_preview_400_when_nothing_to_send(world, arrange):
    invoice = arrange(world)

    response = _preview(world, invoice)

    assert (response.status_code, response.data) == (400, NOTHING_TO_SEND)


def test_preview_without_a_primary_contact_is_400(world):
    (draft,) = _drafts(world, world.student)
    BillableContact.objects.filter(student=world.student).delete()

    response = _preview(world, draft)

    assert (response.status_code, response.data) == (400, NO_CONTACT)


def test_preview_other_school_invoice_is_404(world, second_school, second_school_settings):
    (draft,) = _drafts(world, world.student)
    outsider = User.objects.create_user(
        email='manager@far.test', password='x', user_type='management',
        first_name='Far', last_name='Manager', school=second_school, is_approved=True,
    )
    as_outsider = APIClient()
    as_outsider.force_authenticate(outsider)

    response = as_outsider.get(_url('management_pre_billing_family_email_preview', draft))

    assert (response.status_code, response.data) == (404, NOT_FOUND)


def test_preview_makes_no_helcim_call_and_no_write(world, helcim):
    """Not even the sync that opening the page or sending runs: a schedule
    added since the draft was made stays unread until then."""
    first, _ = _drafts(world, world.student, _sibling(world))
    world.weekly()
    before = _state()

    response = _preview(world, first)

    assert response.status_code == 200, response.data
    assert helcim.calls == []
    assert mail.outbox == []
    assert _state() == before


# ---------------------------------------------------------------------------
# One student's emails use the same template (Requirement 8)
# ---------------------------------------------------------------------------

def test_single_student_send_greets_contact(world, helcim):
    contact = _name_contact(world.student)
    (draft,) = _drafts(world, world.student)
    _save_note(world, draft, 'See you at the recital.')

    _send_one(world, draft)

    (message,) = mail.outbox
    assert message.to == [contact.email]
    greeting, note, opening = _paragraphs(message)[:3]
    assert greeting == f'Dear {contact.first_name},'
    assert note == 'See you at the recital.'
    assert opening == f'Here is your invoice for {NEXT:%B %Y}.'
    assert world.student.get_full_name() in message.body
    assert message.body.count(_link(draft)) == 1


def test_resend_on_student_page_greets_contact(world, helcim):
    """Resend Email on a child's own page sends that child's email only, with
    the family's note as it reads now."""
    contact = _name_contact(world.student)
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    _send_one(world, first), _send_one(world, second)
    _save_note(world, second, 'Written after sending.')
    mail.outbox.clear()
    calls = list(helcim.calls)

    response = _post(world, 'management_pre_billing_resend_email', first)

    assert response.status_code == 200, response.data
    (message,) = mail.outbox
    greeting, note = _paragraphs(message)[:2]
    assert greeting == f'Dear {contact.first_name},'
    assert note == 'Written after sending.'
    assert _link(first) in message.body
    assert _link(second) not in message.body
    assert two.get_full_name() not in message.body
    assert helcim.calls == calls


def test_remove_lesson_replacement_email_greets_contact(world, helcim):
    """Remove lesson works on invoices made from Lesson records."""
    contact = _name_contact(world.student)
    lessons = [
        Lesson.objects.create(
            teacher=world.teacher, student=world.student, school=world.school,
            lesson_type='online', scheduled_date=timezone.now() + timedelta(days=n),
            duration=Decimal('1.00'), status='confirmed',
        ) for n in (1, 2, 3)
    ]
    Lesson.objects.filter(pk__in=[lesson.pk for lesson in lessons]).update(student_rate=world.rate)
    invoice = world.invoice(NEXT, 'draft', 3 * world.rate)
    invoice.lessons.set(lessons)
    first_link = _link(_send_one(world, invoice))
    mail.outbox.clear()

    response = _post(
        world, 'management_pre_billing_remove_lesson', invoice, {'lesson_id': lessons[0].pk})

    assert response.status_code == 200, response.data
    (message,) = mail.outbox
    assert _paragraphs(message)[0] == f'Dear {contact.first_name},'
    assert REPLACES_EARLIER in message.body
    assert len(_lesson_lines(message)) == len(lessons) - 1
    assert f'Amount due: ${2 * world.rate:.2f}' in message.body
    assert _link(invoice) in message.body
    assert first_link not in message.body


def test_send_run_worker_email_greets_contact(world, helcim):
    contact = _name_contact(world.student)
    (draft,) = _drafts(world, world.student)
    run = InvoiceSendRun.objects.create(
        school=world.school, period_start=NEXT, created_by=world.manager, item_count=1)
    InvoiceSendItem.objects.create(run=run, invoice=draft, position=0)

    call_command('process_invoice_send_runs', '--once')

    (message,) = mail.outbox
    assert message.to == [contact.email]
    assert _paragraphs(message)[0] == f'Dear {contact.first_name},'
    assert _link(draft) in message.body


def test_single_send_email_shows_the_credit_helcim_was_given(world, helcim):
    """The "Credit applied" line is the discount on the Helcim invoice."""
    world.post('waived_rollover', world.rate / 2, source_batch_item=world.row(THIS, status='waived'))
    (draft,) = _drafts(world, world.student)

    with patch.object(helcim, 'create_invoice', wraps=helcim.create_invoice) as created:
        _send_one(world, draft)

    discount = Decimal(str(created.call_args.kwargs['discount']['amount']))
    (message,) = mail.outbox
    assert discount == world.rate / 2
    assert f'Credit applied: ${discount:.2f}' in message.body
    assert f'Amount due: ${draft.amount:.2f}' in message.body
    assert draft.amount == world.rate - discount


# ---------------------------------------------------------------------------
# The wire (the keys the frontend's strict schemas read)
# ---------------------------------------------------------------------------

def test_family_get_keys_are_contact_invoices_note(world):
    (draft,) = _drafts(world, world.student)

    assert set(_family(world, draft)) == {'contact', 'invoices', 'note'}


def test_note_response_keys(world):
    (draft,) = _drafts(world, world.student)

    response = _put_note(world, draft, {'note': 'A note.'})

    assert response.status_code == 200
    assert response.data == {'note': 'A note.'}


def test_preview_response_keys(world):
    (draft,) = _drafts(world, world.student)

    response = _preview(world, draft)

    assert response.status_code == 200, response.data
    assert set(response.data) == {'to', 'subject', 'text', 'html'}
    # The email is plain text: no HTML part is built.
    assert response.data['html'] is None


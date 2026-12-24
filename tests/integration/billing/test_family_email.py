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
import logging
import threading
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.db import connection, transaction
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
from billing.services import family_sending, ledger
from billing.services.email_service import PreBillingEmailService
from billing.services.family_email import LINK_PLACEHOLDER, REPLACES_EARLIER
from billing.services.family_sending import SEND_BUDGET_SECONDS
from billing.services.helcim_client import HelcimAPIError, payment_page_url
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
ALREADY_SENT = {
    'error': "This family's invoices are already sent. Use Resend email to send the email again."
}
BEING_SENT = {
    'error': 'This family is being sent right now. Wait a moment, then reload the page.'
}
SEND_RUN_LIVE = {'error': 'A send run is in progress for this month. Wait for it to finish.'}
OUT_OF_TIME = 'Not sent yet: the send ran out of time. Press Send to family again.'
NOTHING_SENT_YET = {'error': 'No invoice of this family has been sent yet. Use Send to family.'}
RESEND = 'management_pre_billing_family_resend_email'
HELCIM_DOWN = 'Helcim is not answering'
EMAIL_DOWN = 'Failed to send email: provider down'


class Helcim(FakeHelcim):
    """FakeHelcim that can refuse a child's invoice, or lose the answer to it."""

    def __init__(self):
        super().__init__()
        self.down_for = set()     # invoice ids whose create Helcim refuses
        self.silent_for = set()   # invoice ids created at Helcim without an answer
        self.on_call = None       # called with the method's name at every call
        self.issued = {}          # invoice number → (line items, discount)

    def _seen(self, name):
        if self.on_call is not None:
            self.on_call(name)

    def create_customer(self, contact_name):
        self._seen('create_customer')
        return super().create_customer(contact_name)

    def get_invoice_by_number(self, invoice_number):
        self._seen('get_invoice_by_number')
        return super().get_invoice_by_number(invoice_number)

    def create_invoice(self, currency, line_items, customer_id=None, discount=None,
                       invoice_number=None):
        self._seen('create_invoice')
        invoice_id = int(invoice_number[2:].split('-')[0])
        if invoice_id in self.down_for:
            self.calls.append(('create_invoice', invoice_number))
            raise HelcimAPIError(HELCIM_DOWN, status_code=503)
        response = super().create_invoice(
            currency, line_items, customer_id, discount, invoice_number)
        self.issued[invoice_number] = (line_items, discount)
        if invoice_id in self.silent_for:
            raise HelcimAPIError('Helcim request timed out')
        return response

    def calls_for(self, invoice):
        """The calls that named one of this invoice's Helcim numbers."""
        return [
            call for call in self.calls
            if call[0] != 'create_customer' and str(call[1]).startswith(f'MK{invoice.pk}-')
        ]


@pytest.fixture
def world(school, school_settings, teacher_user, management_user):
    return World(school, school_settings, teacher_user, management_user)


@pytest.fixture
def helcim():
    """Helcim as an in-memory fake, at the send service and at the views."""
    fake = Helcim()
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


def _send_family(world, invoice):
    return _post(world, 'management_pre_billing_family_send', invoice)


def _sent_family(world, invoice):
    response = _send_family(world, invoice)
    assert response.status_code == 200, response.data
    assert response.data['failed'] == [] and response.data['email_sent'] is True, response.data
    return response.data


def _result(sent=(), failed=(), email_sent=False, email_error=''):
    return {
        'sent': [invoice.pk for invoice in sent],
        'failed': [{'invoice_id': invoice.pk, 'error': error} for invoice, error in failed],
        'email_sent': email_sent, 'email_error': email_error,
    }


def _fresh(*invoices):
    for invoice in invoices:
        invoice.refresh_from_db()
    return invoices


def _advisory_locks():
    """Advisory locks this connection holds: the family guard is one."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()")
        return cursor.fetchone()[0]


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


def test_issuing_is_logged_when_an_invoice_is_sent_and_not_when_it_is_read(world, helcim, caplog):
    """The page and the preview work out what a send would issue, and issue
    nothing: the log says "issuing" once per invoice, at its send."""
    first, second = _drafts(world, world.student, _sibling(world))

    def issuing():
        return [record.getMessage() for record in caplog.records
                if 'issuing' in record.getMessage()]

    with caplog.at_level(logging.INFO, logger='billing.services.invoice_sending'):
        _family(world, first)
        assert _preview(world, first).status_code == 200
        assert issuing() == []

        _sent_family(world, first)

        assert [line.split(' from ')[0] for line in issuing()] == [
            f'Invoice {invoice.pk}: issuing {world.rate}' for invoice in (first, second)]
        _family(world, first)
        assert _post(world, RESEND, first).status_code == 200
        assert len(issuing()) == 2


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


def test_preview_equals_the_sent_email_except_the_links(world, helcim):
    first, second = _drafts(world, world.student, _sibling(world))
    _save_note(world, first, 'First line.\nSecond line.')
    preview = _preview(world, first).data

    _sent_family(world, first)

    (message,) = mail.outbox
    assert (message.to, message.subject) == ([preview['to']], preview['subject'])
    assert preview['text'].count(LINK_PLACEHOLDER) == 2
    without_links = message.body
    for invoice in (first, second):
        assert without_links.count(_link(invoice)) == 1
        without_links = without_links.replace(_link(invoice), LINK_PLACEHOLDER)
    assert without_links == preview['text']
    # Once sent, the preview is the email, links included.
    assert _preview(world, second).data['text'] == message.body


# ---------------------------------------------------------------------------
# Send to family (Requirements 3 to 5)
# ---------------------------------------------------------------------------

def test_family_send_creates_one_helcim_invoice_per_child_and_one_email(world, helcim):
    contact = _name_contact(world.student)
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)

    response = _send_family(world, second)

    assert response.status_code == 200, response.data
    assert response.data == _result(sent=[first, second], email_sent=True)
    assert [name for name, *_ in helcim.calls] == ['create_invoice', 'create_invoice']
    assert len(helcim.calls_for(first)) == len(helcim.calls_for(second)) == 1
    for invoice in _fresh(first, second):
        assert (invoice.status, invoice.send_outcome) == ('sent', 'sent')
    (message,) = mail.outbox
    assert message.to == [contact.email]
    assert _block(message.body, world.student)[-1] == f'  Pay online: {_link(first)}'
    assert _block(message.body, two)[-1] == f'  Pay online: {_link(second)}'
    assert _link(first) != _link(second)


def test_family_email_amounts_are_what_each_child_was_issued(world, helcim):
    """No figure is worked out for the email: each is the child's issued amount,
    which is also what Helcim asks for; the total is their sum."""
    two = _sibling(world)
    world.row(NEXT, day=17, student=two)
    _cover_with_credit(world, two, world.rate / 2)
    first, second = _drafts(world, world.student, two)

    _sent_family(world, first)

    (message,) = mail.outbox
    for invoice, student in zip(_fresh(first, second), (world.student, two)):
        lines, discount = helcim.issued[invoice.helcim_invoice_number]
        asked = sum(Decimal(str(line['price'])) for line in lines)
        asked -= Decimal(str(discount['amount'])) if discount else 0
        assert asked == invoice.amount
        assert f'  Amount due: ${invoice.amount:.2f}' in _block(message.body, student)
    assert f'  Credit applied: ${world.rate / 2:.2f}' in _block(message.body, two)
    assert f'Family total: ${first.amount + second.amount:.2f}' in _paragraphs(message)


def test_family_send_marks_email_sent_on_every_listed_invoice(world, helcim):
    """Written on each sent invoice the email listed, through the model: a
    paid sibling and a $0.00 draft are listed too, and are not written."""
    two, paid_child, covered = _sibling(world), _sibling(world, 'paid'), _sibling(world, 'zero')
    first, second, zero = _drafts(world, world.student, two, covered)
    _cover_with_credit(world, covered, world.rate)
    paid = world.invoice(NEXT, 'paid', world.rate, student=paid_child)
    PreBillingInvoice.objects.filter(pk__in=[first.pk, second.pk]).update(email_error='stale')
    untouched = [(i.updated_at, i.history.count()) for i in _fresh(paid, zero)]

    _sent_family(world, first)

    for invoice in _fresh(first, second):
        assert (invoice.email_sent, invoice.email_error) == (True, '')
        latest = invoice.history.first()
        assert (latest.email_sent, latest.email_error, latest.status) == (True, '', 'sent')
    assert [(i.updated_at, i.history.count()) for i in _fresh(paid, zero)] == untouched
    assert (zero.status, zero.email_sent) == ('draft', False)


def _as_remove_lesson_leaves_it(invoice, **changes):
    """Adjusted, on its replacement Helcim invoice, the replacement's email not
    delivered: what the family page then reports as "not delivered"."""
    PreBillingInvoice.objects.filter(pk=invoice.pk).update(
        status='adjusted', revision=1, email_sent=False, email_error='stale', **changes)


def _family_with_adjusted_invoices(world, last_is_sent):
    """Three children: one adjusted with an amount owing, one adjusted down to
    $0.00 (credit covers what is left), and one sent or still a draft."""
    owing, zero, last = _drafts(
        world, world.student, _sibling(world, 'zero'), _sibling(world, 'last'))
    _send_one(world, owing)
    _send_one(world, zero)
    if last_is_sent:
        _send_one(world, last)
    _as_remove_lesson_leaves_it(owing)
    _as_remove_lesson_leaves_it(zero, amount=Decimal('0.00'))
    PreBillingInvoice.objects.filter(pk=last.pk).update(email_sent=False, email_error='stale')
    mail.outbox.clear()
    return owing, zero, last


@pytest.mark.parametrize('route, last_is_sent', [
    ('management_pre_billing_family_send', False),
    (RESEND, True),
])
def test_family_email_delivered_is_written_on_every_sent_and_adjusted_invoice(
    world, helcim, route, last_is_sent,
):
    """The family page reads "not delivered" from email_sent of each sent or
    adjusted invoice: the one email clears it on every one of them it lists."""
    owing, zero, last = _family_with_adjusted_invoices(world, last_is_sent)

    response = _post(world, route, last)

    assert response.status_code == 200, response.data
    assert (response.data['email_sent'], response.data['email_error']) == (True, '')
    (message,) = mail.outbox
    assert _block(message.body, owing.student)[-1] == f'  Pay online: {_link(owing)}'
    assert _block(message.body, zero.student)[-2:] == [
        '  Amount due: $0.00', '  No payment needed this month.']
    assert [(i.status, i.email_sent, i.email_error) for i in _fresh(owing, zero, last)] == [
        ('adjusted', True, ''), ('adjusted', True, ''), ('sent', True, '')]


@pytest.mark.parametrize('route, last_is_sent, status', [
    ('management_pre_billing_family_send', False, 200),
    (RESEND, True, 502),
])
def test_family_email_not_delivered_is_written_on_every_sent_and_adjusted_invoice(
    world, helcim, route, last_is_sent, status,
):
    owing, zero, last = _family_with_adjusted_invoices(world, last_is_sent)
    PreBillingInvoice.objects.filter(pk__in=[owing.pk, zero.pk, last.pk]).update(
        email_sent=last_is_sent, email_error='')

    with patch('billing.services.email_service.EmailMessage.send',
               side_effect=RuntimeError('provider down')):
        response = _post(world, route, last)

    assert response.status_code == status, response.data
    assert [(i.status, i.email_sent, i.email_error) for i in _fresh(owing, zero, last)] == [
        ('adjusted', False, EMAIL_DOWN), ('adjusted', False, EMAIL_DOWN),
        ('sent', False, EMAIL_DOWN)]


@pytest.mark.django_db(transaction=True)
def test_family_send_helcim_and_email_calls_are_outside_any_transaction(world, helcim):
    """Customer, create, the retry's lookup and the email: none inside a transaction."""
    first, second = _drafts(world, world.student, _sibling(world))
    BillableContact.objects.update(helcim_customer_id='')
    seen = []
    helcim.on_call = lambda name: seen.append((name, connection.in_atomic_block))
    helcim.silent_for = {second.pk}
    send_email = PreBillingEmailService.send_payment_request

    def emailed(email, school):
        seen.append(('email', connection.in_atomic_block))
        return send_email(email, school)

    with patch.object(PreBillingEmailService, 'send_payment_request', side_effect=emailed):
        half = _send_family(world, first)
        done = _send_family(world, first)

    assert half.data == _result(sent=[first], failed=[(second, 'Helcim request timed out')])
    assert done.data == _result(sent=[second], email_sent=True)
    assert {name for name, _ in seen} == {
        'create_customer', 'create_invoice', 'get_invoice_by_number', 'email'}
    assert not any(in_transaction for _, in_transaction in seen)
    assert len(mail.outbox) == 1


def test_greeting_uses_the_page_header_contact_when_sibling_contacts_differ(world, helcim):
    """Two contact records with one email: the email greets the one the page
    header shows, whichever child's invoice the send names."""
    two = _sibling(world)
    _name_contact(world.student, 'Pat', 'Parent')
    _name_contact(two, 'Sam', 'Parent')
    first, second = _drafts(world, world.student, two)
    header = _family(world, second)['contact']

    _sent_family(world, second)

    (message,) = mail.outbox
    assert header['name'] == _contact(world.student).get_full_name()
    assert _paragraphs(message)[0] == f'Dear {_contact(world.student).first_name},'
    assert message.to == [header['email']]


def test_student_billing_off_child_is_not_sent_and_not_listed(world, helcim):
    hand_billed = _sibling(world, 'hand', enabled=False)
    (first,) = _drafts(world, world.student)
    other = world.invoice(NEXT, 'draft', world.rate, student=hand_billed)
    before = PreBillingInvoice.objects.filter(pk=other.pk).values().get()

    response = _send_family(world, other)

    assert response.data == _result(sent=[first], email_sent=True)
    assert helcim.calls_for(other) == []
    assert PreBillingInvoice.objects.filter(pk=other.pk).values().get() == before
    (message,) = mail.outbox
    assert hand_billed.get_full_name() not in message.body
    assert 'total' not in message.body.lower()   # one child listed


def test_paid_sibling_is_named_as_paid_and_not_added_to_the_total(world, helcim):
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    _sent_family(world, first)
    paid_link = _link(first)
    PreBillingInvoice.objects.filter(pk=first.pk).update(status='paid')
    assert _post(world, 'management_pre_billing_recall', second).status_code == 200
    mail.outbox.clear()

    response = _send_family(world, first)

    assert response.data == _result(sent=[second], email_sent=True)
    (message,) = mail.outbox
    assert _block(message.body, world.student) == [
        f'{world.student.get_full_name()} — Paid. Thank you.']
    assert paid_link not in message.body
    assert f'Total still to pay: ${_fresh(second)[0].amount:.2f}' in _paragraphs(message)


# ---------------------------------------------------------------------------
# A send that fails part of the way, and its retry (Requirement 4)
# ---------------------------------------------------------------------------

def _half_sent(world, helcim):
    """Two children; Helcim takes the first and refuses the second."""
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    helcim.down_for = {second.pk}
    response = _send_family(world, first)
    assert response.status_code == 200, response.data
    return first, second, response.data


def test_family_send_response_names_the_failed_child(world, helcim):
    first, second, result = _half_sent(world, helcim)

    assert result == _result(sent=[first], failed=[(second, HELCIM_DOWN)])


def test_no_email_when_one_child_fails_and_retry_sends_once(world, helcim):
    first, second, _ = _half_sent(world, helcim)

    assert mail.outbox == []
    _fresh(first, second)
    assert (first.status, first.email_sent) == ('sent', False)
    assert (second.status, second.send_outcome, second.payment_token) == ('sending', 'unknown', '')

    helcim.down_for = set()
    retry = _send_family(world, second)

    assert retry.data == _result(sent=[second], email_sent=True)
    (message,) = mail.outbox
    assert _link(first) in message.body and _link(second) in message.body
    assert all(invoice.email_sent for invoice in _fresh(first, second))


def test_retry_does_not_touch_the_child_already_sent(world, helcim):
    first, second, _ = _half_sent(world, helcim)
    helcim_side = ('helcim_invoice_id', 'helcim_invoice_number', 'payment_token', 'amount',
                   'issued_items', 'status', 'send_outcome', 'send_attempt_id')
    before = PreBillingInvoice.objects.filter(pk=first.pk).values(*helcim_side).get()
    calls = helcim.calls_for(first)

    helcim.down_for = set()
    _sent_family(world, first)

    assert helcim.calls_for(first) == calls == [('create_invoice', before['helcim_invoice_number'])]
    assert PreBillingInvoice.objects.filter(pk=first.pk).values(*helcim_side).get() == before


def test_retry_looks_up_the_unresolved_child_before_creating(world, helcim):
    """Helcim made the second child's invoice but the answer was lost: the
    retry finds it by its number and adopts it, creating nothing."""
    first, second = _drafts(world, world.student, _sibling(world))
    helcim.silent_for = {second.pk}
    half = _send_family(world, first)
    assert half.data == _result(sent=[first], failed=[(second, 'Helcim request timed out')])
    (lost,) = helcim.calls_for(second)
    assert lost[0] == 'create_invoice'

    retry = _send_family(world, first)

    assert retry.data == _result(sent=[second], email_sent=True)
    assert helcim.calls_for(second) == [lost, ('get_invoice_by_number', lost[1])]
    second.refresh_from_db()
    assert (second.status, second.helcim_invoice_number) == ('sent', lost[1])
    assert second.payment_token == helcim.invoices[lost[1]]['token']
    (message,) = mail.outbox
    assert _link(second) in message.body


def test_child_left_in_sending_keeps_its_lines_until_the_retry_succeeds(world, helcim):
    """A send Helcim refuses after the claim leaves the child in `sending`
    with its lines stored. A retry Helcim refuses again changes nothing and
    emails nothing; the retry that succeeds issues the stored lines."""
    first, second, _ = _half_sent(world, helcim)
    second.refresh_from_db()
    two = second.student
    stored = (second.issued_items, second.amount, second.issued_balance_owing)
    world.row(NEXT, day=20, student=two)   # the teacher's month moves on

    again = _send_family(world, first)

    assert again.data == _result(failed=[(second, HELCIM_DOWN)])
    assert mail.outbox == []
    second.refresh_from_db()
    assert (second.status, second.send_outcome) == ('sending', 'unknown')
    assert (second.issued_items, second.amount, second.issued_balance_owing) == stored

    helcim.down_for = set()
    done = _send_family(world, first)

    assert done.data == _result(sent=[second], email_sent=True)
    second.refresh_from_db()
    lines, _ = helcim.issued[second.helcim_invoice_number]
    assert [line['sku'] for line in lines] == [f"LESSON-{item['id']}" for item in stored[0]]
    assert (second.issued_items, second.amount) == stored[:2]
    (message,) = mail.outbox
    block = _block(message.body, two)
    assert len([line for line in block if line.endswith(' minutes')]) == len(stored[0])
    assert f'  Amount due: ${stored[1]:.2f}' in block


def test_email_failure_leaves_invoices_sent_and_retry_sends_only_the_email(world, helcim):
    first, second = _drafts(world, world.student, _sibling(world))

    with patch('billing.services.email_service.EmailMessage.send',
               side_effect=RuntimeError('provider down')):
        response = _send_family(world, first)

    assert response.data == _result(sent=[first, second], email_error=EMAIL_DOWN)
    for invoice in _fresh(first, second):
        assert (invoice.status, invoice.email_sent, invoice.email_error) == (
            'sent', False, EMAIL_DOWN)
    calls = list(helcim.calls)

    retry = _send_family(world, second)

    assert retry.data == _result(email_sent=True)
    assert helcim.calls == calls
    assert len(mail.outbox) == 1
    for invoice in _fresh(first, second):
        assert (invoice.email_sent, invoice.email_error) == (True, '')


@pytest.mark.parametrize('seconds_per_child, second_is_started', [
    (SEND_BUDGET_SECONDS, True),
    (SEND_BUDGET_SECONDS + 1, False),
])
def test_family_send_stops_starting_children_after_the_time_budget(
    world, helcim, seconds_per_child, second_is_started,
):
    first, second = _drafts(world, world.student, _sibling(world))
    clock = [1000.0]

    def slow_helcim(name):
        clock[0] += seconds_per_child

    helcim.on_call = slow_helcim
    with patch('billing.services.family_sending.monotonic', side_effect=lambda: clock[0]):
        response = _send_family(world, first)

    if second_is_started:
        assert response.data == _result(sent=[first, second], email_sent=True)
        return
    assert response.data == _result(sent=[first], failed=[(second, OUT_OF_TIME)])
    assert mail.outbox == []
    assert helcim.calls_for(second) == []
    # Never started: still a plain draft, not an unresolved send.
    second.refresh_from_db()
    assert (second.status, second.send_outcome, second.send_attempt_id) == ('draft', 'none', None)
    # Pressed again, the send has only the second child left.
    helcim.on_call = None
    assert _send_family(world, first).data == _result(sent=[second], email_sent=True)
    assert len(mail.outbox) == 1


# ---------------------------------------------------------------------------
# awaiting_send: what a Send to family would create at Helcim now
# ---------------------------------------------------------------------------

def _awaiting(world, invoice):
    return _family(world, invoice)['awaiting_send']


def _owes_for_an_earlier_lesson(world, student):
    """A lesson of an earlier billed month that was never charged."""
    world.row(THIS, student=student)
    world.invoice(THIS, 'paid', world.rate, student=student)


def test_awaiting_send_lists_the_drafts_to_pay_in_the_pages_order(world):
    earlier_by_name = _sibling(world, 'aaa')
    first, second = _drafts(world, world.student, earlier_by_name)

    family = _family(world, first)

    assert [invoice['id'] for invoice in family['invoices']] == [second.pk, first.pk]
    assert family['awaiting_send'] == [second.pk, first.pk]
    # The same list whichever child's invoice names the family.
    assert _awaiting(world, second) == family['awaiting_send']


def test_awaiting_send_leaves_out_a_student_billing_off_child_with_a_kept_draft(world, helcim):
    """One child sent, the sibling switched to Off with a draft kept: nothing
    is waiting, and Resend email works. The kept draft is never sent."""
    hand_billed = _sibling(world, 'hand', enabled=False)
    (first,) = _drafts(world, world.student)
    kept = world.invoice(NEXT, 'draft', world.rate, student=hand_billed)
    assert _awaiting(world, kept) == [first.pk]
    _sent_family(world, first)

    assert _awaiting(world, kept) == []
    assert _post(world, RESEND, kept).status_code == 200
    kept.refresh_from_db()
    assert (kept.status, kept.amount) == ('draft', world.rate)


def test_awaiting_send_leaves_out_a_draft_with_an_amount_and_no_lesson(world, helcim):
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    _owes_for_an_earlier_lesson(world, two)
    (lesson,) = world.rows(NEXT, two)
    assert world.toggle('skip', second, lesson).status_code == 200

    family = _family(world, first)

    bare = next(invoice for invoice in family['invoices'] if invoice['id'] == second.pk)
    assert (bare['status'], bare['amount'], bare['lessons']) == ('draft', str(world.rate), [])
    assert family['awaiting_send'] == [first.pk]


def test_awaiting_send_keeps_a_child_whose_send_is_unresolved(world, helcim):
    first, second = _drafts(world, world.student, _sibling(world))
    helcim.down_for = {second.pk}
    _send_family(world, first)
    second.refresh_from_db()
    assert (second.status, second.send_outcome) == ('sending', 'unknown')

    assert _awaiting(world, first) == [second.pk]


def test_awaiting_send_leaves_out_a_child_at_zero(world):
    covered = _sibling(world, 'zero')
    first, zero = _drafts(world, world.student, covered)
    _cover_with_credit(world, covered, world.rate)

    assert _awaiting(world, zero) == [first.pk]


def test_awaiting_send_leaves_out_a_paid_child(world):
    (first,) = _drafts(world, world.student)
    paid = world.invoice(NEXT, 'paid', world.rate, student=_sibling(world, 'paid'))

    assert _awaiting(world, paid) == [first.pk]


def test_awaiting_send_leaves_out_a_child_already_sent(world, helcim):
    first, second = _drafts(world, world.student, _sibling(world))
    _send_one(world, first)

    assert _awaiting(world, first) == [second.pk]
    _send_one(world, second)
    assert _awaiting(world, first) == []


def test_awaiting_send_is_there_for_a_family_without_a_primary_contact(world, helcim):
    """The page still opens; the send then answers with its own sentence."""
    (draft,) = _drafts(world, world.student)
    BillableContact.objects.filter(student=world.student).delete()

    family = _family(world, draft)

    assert family['contact'] == {'name': '', 'email': world.student.email}
    assert family['awaiting_send'] == [draft.pk]
    _assert_refused(world, helcim, draft, 400, NO_CONTACT)


def test_awaiting_send_is_worked_out_after_the_drafts_are_synced(world):
    """Opening the page adds the schedule's lessons to the draft. The list is
    read after that, so it agrees with the records of the same response."""
    draft = world.invoice(NEXT, 'draft', Decimal('0.00'))
    world.weekly()
    assert family_sending.awaiting_send(family_sending.family_of(world.school, draft.pk)) == []

    family = _family(world, draft)

    (record,) = family['invoices']
    assert record['lessons'] and Decimal(record['amount']) > 0
    assert family['awaiting_send'] == [draft.pk]


def test_awaiting_send_is_exactly_what_send_to_family_then_creates(world, helcim):
    """Every kind of child in one family. The ids the page is given are the
    invoices the send then creates at Helcim: no more, no fewer."""
    students = {tag: _sibling(world, tag) for tag in ('zero', 'paid', 'sent', 'stuck', 'bare')}
    hand_billed = _sibling(world, 'hand', enabled=False)
    to_pay, zero, already, stuck, bare = _drafts(
        world, world.student, *(students[tag] for tag in ('zero', 'sent', 'stuck', 'bare')))
    _cover_with_credit(world, students['zero'], world.rate)
    paid = world.invoice(NEXT, 'paid', world.rate, student=students['paid'])
    kept = world.invoice(NEXT, 'draft', world.rate, student=hand_billed)
    _send_one(world, already)
    helcim.down_for = {stuck.pk}
    _post(world, 'management_pre_billing_send', stuck)
    helcim.down_for = set()
    stuck.refresh_from_db()
    assert (stuck.status, stuck.send_outcome) == ('sending', 'unknown')
    _owes_for_an_earlier_lesson(world, students['bare'])
    (lesson,) = world.rows(NEXT, students['bare'])
    assert world.toggle('skip', bare, lesson).status_code == 200
    created_before = [call for call in helcim.calls if call[0] == 'create_invoice']

    awaiting = _awaiting(world, paid)
    response = _send_family(world, paid)

    assert sorted(awaiting) == sorted([to_pay.pk, stuck.pk])
    assert response.data == {
        'sent': awaiting, 'failed': [], 'email_sent': True, 'email_error': ''}
    created = [call for call in helcim.calls if call[0] == 'create_invoice'][len(created_before):]
    assert [int(number[2:].split('-')[0]) for _, number in created] == awaiting
    assert _awaiting(world, paid) == []
    assert [i.status for i in _fresh(to_pay, zero, paid, already, stuck, bare, kept)] == [
        'sent', 'draft', 'paid', 'sent', 'sent', 'draft', 'draft']


# ---------------------------------------------------------------------------
# Refusals: nothing is attempted and nothing changes
# ---------------------------------------------------------------------------

def _assert_refused(world, helcim, invoice, status, body, route='management_pre_billing_family_send'):
    """The route answers `status` with `body`; no Helcim call, no email and no
    database change comes of it."""
    before, calls, emails = _state(), list(helcim.calls), len(mail.outbox)

    response = _post(world, route, invoice)

    assert (response.status_code, response.data) == (status, body)
    assert helcim.calls == calls
    assert len(mail.outbox) == emails
    assert _state() == before


def test_all_zero_sends_nothing(world, helcim):
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    for student in (world.student, two):
        _cover_with_credit(world, student, world.rate)
    world.weekly()   # a sync would add lessons: the refusal comes before it

    _assert_refused(world, helcim, first, 400, NOTHING_TO_SEND)


def test_all_paid_family_send_is_400_nothing_to_send(world, helcim):
    first, second = _drafts(world, world.student, _sibling(world))
    _sent_family(world, first)
    PreBillingInvoice.objects.filter(pk__in=[first.pk, second.pk]).update(status='paid')

    _assert_refused(world, helcim, second, 400, NOTHING_TO_SEND)


def test_already_sent_family_send_is_400(world, helcim):
    first, second = _drafts(world, world.student, _sibling(world))
    _sent_family(world, first)

    _assert_refused(world, helcim, second, 400, ALREADY_SENT)


def test_family_send_without_a_primary_contact_is_400(world, helcim):
    (draft,) = _drafts(world, world.student)
    BillableContact.objects.filter(student=world.student).delete()

    _assert_refused(world, helcim, draft, 400, NO_CONTACT)


def test_family_send_is_400_when_a_child_to_send_has_no_contact(world, helcim):
    """A child joins a family through the student's own email when it has no
    contact. It could not be sent, so nothing is."""
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    family_email = _contact(world.student).email
    BillableContact.objects.filter(student=two).delete()
    User.objects.filter(pk=two.pk).update(email=family_email)

    _assert_refused(world, helcim, first, 400, NO_CONTACT)


def test_family_send_other_school_invoice_is_404(world, helcim, second_school, second_school_settings):
    (draft,) = _drafts(world, world.student)
    outsider = User.objects.create_user(
        email='manager@far.test', password='x', user_type='management',
        first_name='Far', last_name='Manager', school=second_school, is_approved=True,
    )
    world.mgmt.force_authenticate(outsider)

    _assert_refused(world, helcim, draft, 404, NOT_FOUND)


@pytest.mark.parametrize('run_status, refused', [
    ('queued', True), ('running', True), ('done', False), ('cancelled', False),
])
def test_family_send_409_while_a_send_run_is_live(world, helcim, run_status, refused):
    (draft,) = _drafts(world, world.student)
    InvoiceSendRun.objects.create(
        school=world.school, period_start=NEXT, created_by=world.manager, status=run_status)
    # A run of another month does not stand in the way.
    InvoiceSendRun.objects.create(
        school=world.school, period_start=THIS, created_by=world.manager, status='running')

    if refused:
        _assert_refused(world, helcim, draft, 409, SEND_RUN_LIVE)
    else:
        assert _send_family(world, draft).data == _result(sent=[draft], email_sent=True)


@pytest.mark.django_db(transaction=True)
def test_second_family_send_while_one_runs_is_409(world, helcim):
    """The family send takes a guard so two sends of one family cannot run at once."""
    first, second = _drafts(world, world.student, _sibling(world))
    (other,) = _drafts(world, world.add_student('zed'))
    at_helcim, go_on = threading.Event(), threading.Event()

    def wait_at_helcim(name):
        at_helcim.set()
        assert go_on.wait(30)

    running = {}

    def run_first_send():
        try:
            client = APIClient()
            client.force_authenticate(world.manager)
            running['response'] = client.post(
                _url('management_pre_billing_family_send', first), {}, format='json')
        finally:
            connection.close()

    helcim.on_call = wait_at_helcim
    thread = threading.Thread(target=run_first_send)
    thread.start()
    try:
        assert at_helcim.wait(30)
        helcim.on_call = None
        # Named by the sibling's invoice: the same family, so the same guard.
        _assert_refused(world, helcim, second, 409, BEING_SENT)
        # Another family of the same month is not held up.
        assert _send_family(world, other).data == _result(sent=[other], email_sent=True)
    finally:
        go_on.set()
        thread.join(30)

    assert running['response'].data == _result(sent=[first, second], email_sent=True)
    # The guard went with the first send: the next press gets the usual answer.
    _assert_refused(world, helcim, second, 400, ALREADY_SENT)


def test_family_guard_is_released_after_a_failed_send(world, helcim):
    first, second, _ = _half_sent(world, helcim)
    assert _advisory_locks() == 0

    with patch('billing.services.family_sending.send_single_invoice',
               side_effect=RuntimeError('unexpected')), pytest.raises(RuntimeError):
        _send_family(world, first)
    assert _advisory_locks() == 0

    _assert_refused(world, helcim, 0, 404, NOT_FOUND)
    assert _advisory_locks() == 0
    helcim.down_for = set()
    assert _send_family(world, first).data == _result(sent=[second], email_sent=True)
    assert _advisory_locks() == 0


def test_family_guard_is_held_while_the_children_are_sent(world, helcim):
    (draft,) = _drafts(world, world.student)
    held = []
    helcim.on_call = lambda name: held.append(_advisory_locks())

    _sent_family(world, draft)

    assert held == [1]


# ---------------------------------------------------------------------------
# $0.00 (Requirement 5)
# ---------------------------------------------------------------------------

def test_zero_amount_child_stays_draft_with_no_helcim_call(world, helcim):
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    _cover_with_credit(world, two, world.rate)

    response = _send_family(world, first)

    assert response.data == _result(sent=[first], email_sent=True)
    assert helcim.calls_for(second) == []
    second.refresh_from_db()
    assert (second.status, second.send_attempt_id, second.payment_token) == ('draft', None, '')
    (message,) = mail.outbox
    block = _block(message.body, two)
    assert block[-3:] == [
        f'  Credit applied: ${world.rate:.2f}', '  Amount due: $0.00',
        '  No payment needed this month.',
    ]
    assert message.body.count('Pay online:') == 1
    assert f'Family total: ${_fresh(first)[0].amount:.2f}' in _paragraphs(message)
    # The family is sent: pressing again has nothing left to do.
    _assert_refused(world, helcim, second, 400, ALREADY_SENT)


# ---------------------------------------------------------------------------
# Resend email (Requirement 6)
# ---------------------------------------------------------------------------

def test_resend_uses_current_links_and_note(world, helcim):
    contact = _name_contact(world.student)
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    _save_note(world, first, 'The first note.')
    _sent_family(world, first)
    _save_note(world, second, 'Edited after sending.')
    PreBillingInvoice.objects.filter(pk__in=[first.pk, second.pk]).update(
        email_sent=False, email_error='stale')
    mail.outbox.clear()

    response = _post(world, RESEND, second)

    assert (response.status_code, response.data) == (200, {'email_sent': True, 'email_error': ''})
    (message,) = mail.outbox
    assert message.to == [contact.email]
    assert _paragraphs(message)[:2] == [f'Dear {contact.first_name},', 'Edited after sending.']
    assert 'The first note.' not in message.body
    assert _block(message.body, world.student)[-1] == f'  Pay online: {_link(first)}'
    assert _block(message.body, two)[-1] == f'  Pay online: {_link(second)}'
    for invoice in _fresh(first, second):
        assert (invoice.email_sent, invoice.email_error) == (True, '')


def test_resend_makes_no_helcim_call(world, helcim):
    first, second = _drafts(world, world.student, _sibling(world))
    _sent_family(world, first)
    calls = list(helcim.calls)
    helcim_side = ('helcim_invoice_id', 'helcim_invoice_number', 'payment_token', 'amount',
                   'issued_items', 'status', 'send_outcome', 'send_attempt_id', 'revision')
    before = list(PreBillingInvoice.objects.order_by('pk').values(*helcim_side))

    assert _post(world, RESEND, first).status_code == 200

    assert helcim.calls == calls
    assert list(PreBillingInvoice.objects.order_by('pk').values(*helcim_side)) == before
    assert len(mail.outbox) == 2


def test_resend_lists_a_zero_child_without_a_link(world, helcim):
    """A sibling at $0.00 stays a draft and does not stand in the way of Resend."""
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    _cover_with_credit(world, two, world.rate)
    _sent_family(world, first)
    mail.outbox.clear()

    assert _post(world, RESEND, second).status_code == 200

    (message,) = mail.outbox
    assert _block(message.body, two)[-1] == '  No payment needed this month.'
    assert _fresh(second)[0].email_sent is False


def test_resend_refused_when_a_child_with_an_amount_is_not_sent(world, helcim):
    """One child sent, the sibling still to send: the email would list a child
    who owes money without a link, so it is refused and the child is named."""
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    _send_one(world, first)
    mail.outbox.clear()
    refusal = {'error': f"{two.get_full_name()}'s invoice is not sent yet. Use Send to family."}

    _assert_refused(world, helcim, first, 400, refusal, route=RESEND)

    # The same while the sibling's send is unresolved at Helcim.
    helcim.down_for = {second.pk}
    assert _send_family(world, first).data == _result(failed=[(second, HELCIM_DOWN)])
    _assert_refused(world, helcim, second, 400, refusal, route=RESEND)


def test_resend_refused_when_nothing_is_sent(world, helcim):
    first, second = _drafts(world, world.student, _sibling(world))

    _assert_refused(world, helcim, first, 400, NOTHING_SENT_YET, route=RESEND)


def test_resend_without_a_primary_contact_is_400(world, helcim):
    (draft,) = _drafts(world, world.student)
    _send_one(world, draft)
    mail.outbox.clear()
    BillableContact.objects.filter(student=world.student).delete()

    _assert_refused(world, helcim, draft, 400, NO_CONTACT, route=RESEND)


def test_resend_other_school_invoice_is_404(world, helcim, second_school, second_school_settings):
    (draft,) = _drafts(world, world.student)
    _sent_family(world, draft)
    outsider = User.objects.create_user(
        email='manager@far.test', password='x', user_type='management',
        first_name='Far', last_name='Manager', school=second_school, is_approved=True,
    )
    world.mgmt.force_authenticate(outsider)

    _assert_refused(world, helcim, draft, 404, NOT_FOUND, route=RESEND)


@pytest.mark.django_db(transaction=True)
def test_resend_while_the_family_is_being_sent_is_409(world, helcim):
    """Resend takes the same guard as Send to family."""
    first, second = _drafts(world, world.student, _sibling(world))
    _send_one(world, first)
    mail.outbox.clear()
    at_helcim, go_on = threading.Event(), threading.Event()

    def wait_at_helcim(name):
        at_helcim.set()
        assert go_on.wait(30)

    running = {}

    def run_send():
        try:
            client = APIClient()
            client.force_authenticate(world.manager)
            running['response'] = client.post(
                _url('management_pre_billing_family_send', first), {}, format='json')
        finally:
            connection.close()

    helcim.on_call = wait_at_helcim
    thread = threading.Thread(target=run_send)
    thread.start()
    try:
        assert at_helcim.wait(30)
        helcim.on_call = None
        _assert_refused(world, helcim, first, 409, BEING_SENT, route=RESEND)
    finally:
        go_on.set()
        thread.join(30)

    assert running['response'].data == _result(sent=[second], email_sent=True)
    assert _post(world, RESEND, first).status_code == 200
    assert len(mail.outbox) == 2


def test_resend_502_stores_the_error_on_the_invoices(world, helcim):
    first, second = _drafts(world, world.student, _sibling(world))
    _sent_family(world, first)

    with patch('billing.services.email_service.EmailMessage.send',
               side_effect=RuntimeError('provider down')):
        response = _post(world, RESEND, first)

    assert (response.status_code, response.data) == (502, {'error': EMAIL_DOWN})
    for invoice in _fresh(first, second):
        assert (invoice.status, invoice.email_sent, invoice.email_error) == (
            'sent', False, EMAIL_DOWN)
    assert _advisory_locks() == 0
    # Sent again, the email goes out and the error is cleared.
    assert _post(world, RESEND, second).status_code == 200
    for invoice in _fresh(first, second):
        assert (invoice.email_sent, invoice.email_error) == (True, '')


# ---------------------------------------------------------------------------
# Recall of one child (MAP-391), then Send to family again
# ---------------------------------------------------------------------------

def test_note_kept_after_recall(world, helcim):
    (draft,) = _drafts(world, world.student)
    _save_note(world, draft, 'Kept through a recall.')
    _send_one(world, draft)

    assert _post(world, 'management_pre_billing_recall', draft).status_code == 200

    assert _fresh(draft)[0].status == 'draft'
    assert _family(world, draft)['note'] == 'Kept through a recall.'


def test_recalled_child_goes_out_through_family_send_as_one_email_with_both_links(world, helcim):
    two = _sibling(world)
    first, second = _drafts(world, world.student, two)
    _sent_family(world, first)
    assert REPLACES_EARLIER not in mail.outbox[0].body
    kept_link, recalled_link = _link(first), _link(second)
    assert _post(world, 'management_pre_billing_recall', second).status_code == 200
    mail.outbox.clear()
    first_calls = helcim.calls_for(first)

    response = _send_family(world, first)

    assert response.data == _result(sent=[second], email_sent=True)
    assert helcim.calls_for(first) == first_calls
    (message,) = mail.outbox
    assert _block(message.body, world.student)[-1] == f'  Pay online: {kept_link}'
    assert _block(message.body, two)[-1] == f'  Pay online: {_link(second)}'
    assert recalled_link not in message.body
    assert _paragraphs(message)[1].split('\n')[1] == REPLACES_EARLIER
    assert all(invoice.email_sent for invoice in _fresh(first, second))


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

def test_family_get_keys_are_contact_invoices_note_awaiting_send(world):
    (draft,) = _drafts(world, world.student)

    assert set(_family(world, draft)) == {'contact', 'invoices', 'note', 'awaiting_send'}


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


def test_family_send_response_keys(world, helcim):
    first, second, half = _half_sent(world, helcim)
    helcim.down_for = set()
    done = _send_family(world, first).data

    for result in (half, done):
        assert set(result) == {'sent', 'failed', 'email_sent', 'email_error'}
    assert [set(failure) for failure in half['failed']] == [{'invoice_id', 'error'}]
    assert (half['email_sent'], half['email_error']) == (False, '')
    assert (done['sent'], done['failed'], done['email_sent'], done['email_error']) == (
        [second.pk], [], True, '')


def test_family_resend_response_keys(world, helcim):
    (draft,) = _drafts(world, world.student)
    _sent_family(world, draft)

    sent = _post(world, RESEND, draft)
    with patch('billing.services.email_service.EmailMessage.send',
               side_effect=RuntimeError('provider down')):
        not_delivered = _post(world, RESEND, draft)

    assert (sent.status_code, set(sent.data)) == (200, {'email_sent', 'email_error'})
    assert (not_delivered.status_code, set(not_delivered.data)) == (502, {'error'})


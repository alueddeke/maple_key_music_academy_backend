"""
One family, one month (MAP-402).

A family is every invoice of one school and month with the same contact
email, without outer spaces and in lower case: the primary contact's, or the
student's own when the student has no contact. family_of is the one place
that decides it, so the family page and the note cannot disagree.
"""
import hashlib
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from time import monotonic

from django.db import Error as DatabaseError
from django.db import connection

from ..models import (
    BillableContact,
    FamilyInvoiceNote,
    InvoiceSendRun,
    PreBillingInvoice,
    School,
)
from . import family_email
from .email_service import PreBillingEmailService
from .family_email import family_key
from .helcim_client import HelcimAPIError
from .invoice_sending import (
    InvoiceHasNoLessons,
    InvoiceSendConflict,
    InvoiceZeroBalance,
    email_child,
    issued_now,
    send_single_invoice,
)

logger = logging.getLogger(__name__)

NOTE_MAX_LENGTH = 1000
NOTE_NOT_TEXT_ERROR = 'The note must be text.'
NOTE_TOO_LONG_ERROR = 'The note can be at most 1,000 characters.'
NO_CONTACT_ERROR = 'No primary billing contact for this student'
NOTHING_TO_SEND_ERROR = 'Nothing to send: no payment is needed this month.'
ALREADY_SENT_ERROR = (
    "This family's invoices are already sent. Use Resend email to send the email again."
)
BEING_SENT_ERROR = 'This family is being sent right now. Wait a moment, then reload the page.'
SEND_RUN_LIVE_ERROR = 'A send run is in progress for this month. Wait for it to finish.'
OUT_OF_TIME_ERROR = 'Not sent yet: the send ran out of time. Press Send to family again.'
# The single send's sentence for an invoice it cannot take.
NOT_SENDABLE_ERROR = 'Only draft invoices (or an unresolved send) can be sent'
NOTHING_SENT_YET_ERROR = 'No invoice of this family has been sent yet. Use Send to family.'
CHILD_NOT_SENT_ERROR = "{name}'s invoice is not sent yet. Use Send to family."

# No child is started later than this into a family send. A Helcim call times
# out at 10 seconds and a child can need three (customer, lookup, create); the
# web server ends a request at 120 seconds.
SEND_BUDGET_SECONDS = 80

# An invoice the family has been sent: the statuses whose email the family
# page reports ("not delivered" when email_sent is false).
EMAILED_STATUSES = ('sent', 'adjusted')

# A send run that is still working through the month's invoices: the statuses
# of InvoiceSendRun's one_live_send_run_per_period constraint.
LIVE_RUN_STATUSES = ('queued', 'running')


class NoteRefused(Exception):
    """The note cannot be saved as sent; the text is for management."""


class FamilyRefused(Exception):
    """
    The request is refused with nothing attempted and nothing changed. The
    text is for management; `status` is the HTTP status of the answer.
    """

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def primary_contacts(student_ids):
    """{student_id: primary BillableContact}, in one query."""
    contacts = {}
    for contact in BillableContact.objects.filter(
        student_id__in=student_ids, is_primary=True,
    ).only('student_id', 'email', 'first_name', 'last_name'):
        # The model's ordering puts the newest first: the one .first() gives.
        contacts.setdefault(contact.student_id, contact)
    return contacts


@dataclass(frozen=True)
class Family:
    """The invoices of one family for one month, in the page's order."""
    school: School
    period_start: date
    key: str            # the contact email the invoices share
    invoices: tuple     # by the student's full name, then the invoice id
    contacts: dict      # {student_id: primary BillableContact} of the month

    @property
    def contact(self):
        """
        The primary contact of the first child, in the page's order, who has
        one; None when no child has a contact. The page header shows this
        contact whichever sibling's invoice opened the page.
        """
        return next(
            (
                self.contacts[invoice.student_id]
                for invoice in self.invoices if invoice.student_id in self.contacts
            ),
            None,
        )


def _family_key(invoice, contacts):
    contact = contacts.get(invoice.student_id)
    return family_key(contact.email if contact else invoice.student.email)


def family_of(school, invoice_id):
    """
    The family the invoice belongs to: this invoice and every invoice of the
    same school and month with the same contact email.

    Raises PreBillingInvoice.DoesNotExist when the school has no such invoice,
    so another school's invoice id reads as not found.
    """
    invoices = PreBillingInvoice.objects.filter(school=school).select_related('student', 'school')
    opened = invoices.get(id=invoice_id)
    month = list(invoices.filter(period_start=opened.period_start))
    contacts = primary_contacts({invoice.student_id for invoice in month})
    key = _family_key(opened, contacts)
    members = sorted(
        (invoice for invoice in month if _family_key(invoice, contacts) == key),
        key=lambda invoice: (invoice.student.get_full_name().casefold(), invoice.pk),
    )
    return Family(
        school=school, period_start=opened.period_start, key=key,
        invoices=tuple(members), contacts=contacts,
    )


def save_note(family, note, user):
    """
    Store the family's note for the month and return it as stored: without
    outer white space, with Windows line ends turned into plain ones. Allowed
    whatever the invoices' status. Saved through the model, so the history
    table keeps every version with who saved it.
    """
    if not isinstance(note, str):
        raise NoteRefused(NOTE_NOT_TEXT_ERROR)
    note = note.replace('\r\n', '\n').strip()
    if len(note) > NOTE_MAX_LENGTH:
        raise NoteRefused(NOTE_TOO_LONG_ERROR)
    record, _ = FamilyInvoiceNote.objects.update_or_create(
        school=family.school, period_start=family.period_start, contact_email=family.key,
        defaults={'note': note, 'updated_by': user},
    )
    return record.note


def _on_student_billing(family):
    return [
        invoice for invoice in family.invoices if invoice.student.student_billing_enabled
    ]


def _children(family):
    """
    Each child of the family as the email lists them, in the page's order. A
    child with Student Billing off is hand-billed: never sent, never listed.
    Every figure is issued_now's: what was issued once sent, what a send would
    issue for a draft.
    """
    return [
        email_child(invoice, issued_now(invoice), family.school)
        for invoice in _on_student_billing(family)
    ]


def awaiting_send(family, children=None):
    """
    The invoices a Send to family would create at Helcim now, in the page's
    order: every child the family email lists with an amount owing and no
    payment link yet. A draft to pay and a send left unresolved are in it.
    Never in it: a child with Student Billing off, a child at $0.00, a child
    with no lesson that month, a paid child, a child already sent.

    The family page shows Send to family from this list and the send works
    through the same list, so the two cannot disagree. Reads only, and needs
    no contact.
    """
    children = _children(family) if children is None else children
    return [child.invoice_id for child in family_email.awaiting_link(children)]


def family_email_now(family, preview, children=None):
    """
    The family's email as the database stands: to the contact the page header
    shows, with the family's note. Reads only.

    preview=True shows a fixed text where an unsent child's payment link will
    be; preview=False refuses to build such an email (MissingPaymentLink).
    """
    contact = family.contact
    if contact is None:
        raise FamilyRefused(NO_CONTACT_ERROR)
    return family_email.build(
        family.school, contact, family.period_start,
        _children(family) if children is None else children,
        family_email.note_for(family.school, family.period_start, family.key),
        preview,
    )


def preview_family_email(family):
    """The email a Send to family would send now. No Helcim call, no write."""
    email = family_email_now(family, preview=True)
    if not email.to_pay:
        raise FamilyRefused(NOTHING_TO_SEND_ERROR)
    return email


# ---------------------------------------------------------------------------
# Send to family
# ---------------------------------------------------------------------------

def _guard_key(family):
    text = f'family-send:{family.school.pk}:{family.period_start.isoformat()}:{family.key}'
    return int(hashlib.sha256(text.encode()).hexdigest()[:15], 16)


@contextmanager
def family_guard(family):
    """
    The family send takes a guard so two sends of one family cannot run at
    once: FamilyRefused (409) when another request holds it.

    A Postgres session advisory lock on school, month and family, tried
    without waiting. The connection holds it, not a transaction, so it spans
    the Helcim and email calls with no transaction open and no row locked. It
    is released in `finally`; the database also drops it when the connection
    closes, which every request's does.
    """
    key = _guard_key(family)
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [key])
        (taken,) = cursor.fetchone()
    if not taken:
        raise FamilyRefused(BEING_SENT_ERROR, status=409)
    try:
        yield
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(%s)', [key])
        except DatabaseError:
            # The connection is gone, and its locks went with it.
            logger.warning('Family guard %s not released by hand', key, exc_info=True)


def _sendable(invoice):
    """A draft, or a send left unresolved: what the single send accepts."""
    return invoice.status == 'draft' or (
        invoice.status == 'sending' and invoice.send_outcome == 'unknown'
    )


def _failure(invoice_id, error):
    return {'invoice_id': invoice_id, 'error': error}


def _refuse_before_sending(family):
    """Refusals that need no look at the amounts. Nothing is changed."""
    if family.contact is None or any(
        _sendable(invoice) and invoice.student_id not in family.contacts
        for invoice in _on_student_billing(family)
    ):
        raise FamilyRefused(NO_CONTACT_ERROR)
    if InvoiceSendRun.objects.filter(
        school=family.school, period_start=family.period_start, status__in=LIVE_RUN_STATUSES,
    ).exists():
        raise FamilyRefused(SEND_RUN_LIVE_ERROR, status=409)


def _refuse_nothing_to_do(family, email, created):
    """
    Nothing to send: no listed child has an amount owing. Already sent: every
    such child has its link, this call created none of them, and each
    invoice's link has reached the contact.
    """
    if not email.to_pay:
        raise FamilyRefused(NOTHING_TO_SEND_ERROR)
    invoices = {invoice.pk: invoice for invoice in family.invoices}
    if not created and all(
        child.payment_url and invoices[child.invoice_id].email_sent for child in email.to_pay
    ):
        raise FamilyRefused(ALREADY_SENT_ERROR)


def _send_children(family, needing):
    """
    Create the Helcim invoice of each child who still needs one, in the page's
    order, without emailing. One child at a time through the single send, so
    no two invoice rows are ever locked together and no row is locked during
    a Helcim call. A failure does not stop the loop: a retry then has less to
    do.

    `needing` holds the invoice ids that asked for a payment when the send
    began. Returns (ids sent now, failures).
    """
    started = monotonic()
    sent, failed = [], []
    for invoice in _on_student_billing(family):
        if not _sendable(invoice):
            continue
        if monotonic() - started > SEND_BUDGET_SECONDS:
            if invoice.pk in needing:
                failed.append(_failure(invoice.pk, OUT_OF_TIME_ERROR))
            continue
        try:
            send_single_invoice(invoice, family.school, send_email=False)
        except (InvoiceZeroBalance, InvoiceHasNoLessons):
            # $0.00: stays a draft and is listed without a link. No lessons:
            # left out of the email. Neither is a failure.
            continue
        except InvoiceSendConflict as conflict:
            # Sent from somewhere else meanwhile? Then its link is there.
            if not PreBillingInvoice.objects.filter(
                pk=invoice.pk, status__in=('sent', 'adjusted', 'paid'),
            ).exists():
                failed.append(_failure(invoice.pk, str(conflict)))
        except BillableContact.DoesNotExist:
            failed.append(_failure(invoice.pk, NO_CONTACT_ERROR))
        except HelcimAPIError as error:
            # The child stays sending/unknown: the next send looks its number
            # up at Helcim before creating anything (MAP-185).
            logger.error('Helcim error sending invoice %s of a family: %s', invoice.pk, error)
            failed.append(_failure(invoice.pk, str(error)))
        else:
            sent.append(invoice.pk)
    return sent, failed


def _record_email(family, email, ok, error):
    """
    One fact per invoice: "the email about this invoice reached the contact".
    Written on every sent or adjusted invoice the email listed, one row at a
    time through the model, so each gets its history row and no two invoice
    rows are locked together. A paid sibling and a $0.00 draft are listed too,
    but nothing was sent for them: their rows are not written.
    """
    listed = {child.invoice_id for child in email.children}
    for invoice in family.invoices:
        if invoice.pk in listed and invoice.status in EMAILED_STATUSES:
            invoice.email_sent = ok
            invoice.email_error = error
            invoice.save(update_fields=['email_sent', 'email_error', 'updated_at'])


def _send_email(family, children):
    """Send the family's one email and record the result. Returns (ok, error)."""
    email = family_email_now(family, preview=False, children=children)
    ok, message = PreBillingEmailService.send_payment_request(email, family.school)
    error = '' if ok else message
    _record_email(family, email, ok, error)
    return ok, error


def send_family(school, invoice_id):
    """
    Send to family: a Helcim invoice for each child who needs one, then one
    email that lists every child. Also the retry: a child already sent is not
    touched, an unresolved one is looked up at Helcim first, and when only the
    email is missing only the email is sent.

    Returns {'sent': [ids of the invoices this call sent], 'failed':
    [{'invoice_id', 'error'}], 'email_sent', 'email_error'}. No email goes out
    while any child has failed.

    Raises PreBillingInvoice.DoesNotExist (not this school's invoice) and
    FamilyRefused: in both cases nothing was attempted and nothing changed.

    Runs in the request, with no transaction around it: every Helcim call and
    the email call happen outside any transaction.
    """
    family = family_of(school, invoice_id)
    _refuse_before_sending(family)
    with family_guard(family):
        # Read again under the guard: an earlier send may have just finished.
        family = family_of(school, invoice_id)
        children = _children(family)
        email = family_email_now(family, preview=True, children=children)
        _refuse_nothing_to_do(family, email, created=())
        needing = set(awaiting_send(family, children))

        sent, failed = _send_children(family, needing)

        family = family_of(school, invoice_id)
        children = _children(family)
        email = family_email_now(family, preview=True, children=children)
        failed_ids = {failure['invoice_id'] for failure in failed}
        failed += [
            _failure(invoice_id, NOT_SENDABLE_ERROR)
            for invoice_id in awaiting_send(family, children)
            if invoice_id not in failed_ids
        ]
        if failed:
            return {'sent': sent, 'failed': failed, 'email_sent': False, 'email_error': ''}
        _refuse_nothing_to_do(family, email, created=sent)
        ok, error = _send_email(family, children)
        return {'sent': sent, 'failed': [], 'email_sent': ok, 'email_error': error}


def resend_family_email(school, invoice_id):
    """
    Resend email: the family's one email again, with the payment links and
    the note as they are now. No Helcim call. Returns (ok, error) and writes
    the result on each sent or adjusted invoice the email listed.

    Refused unless a child's invoice is sent, and refused, naming the child,
    while a child with an amount owing is not sent yet: an email never lists a
    child who owes money without a payment link.

    Raises PreBillingInvoice.DoesNotExist (not this school's invoice) and
    FamilyRefused: in both cases nothing was attempted and nothing changed.
    """
    family = family_of(school, invoice_id)
    if family.contact is None:
        raise FamilyRefused(NO_CONTACT_ERROR)
    with family_guard(family):
        family = family_of(school, invoice_id)
        children = _children(family)
        email = family_email_now(family, preview=True, children=children)
        if not any(child.payment_url for child in email.to_pay):
            raise FamilyRefused(NOTHING_SENT_YET_ERROR)
        waiting = family_email.awaiting_link(children)
        if waiting:
            raise FamilyRefused(CHILD_NOT_SENT_ERROR.format(name=waiting[0].name))
        return _send_email(family, children)


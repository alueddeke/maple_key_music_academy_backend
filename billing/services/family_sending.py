"""
One family, one month (MAP-402).

A family is every invoice of one school and month with the same contact
email, without outer spaces and in lower case: the primary contact's, or the
student's own when the student has no contact. family_of is the one place
that decides it, so the family page and the note cannot disagree.
"""
from dataclasses import dataclass
from datetime import date

from ..models import BillableContact, FamilyInvoiceNote, PreBillingInvoice, School
from . import family_email
from .family_email import family_key
from .invoice_sending import email_child, issued_now

NOTE_MAX_LENGTH = 1000
NOTE_NOT_TEXT_ERROR = 'The note must be text.'
NOTE_TOO_LONG_ERROR = 'The note can be at most 1,000 characters.'
NO_CONTACT_ERROR = 'No primary billing contact for this student'
NOTHING_TO_SEND_ERROR = 'Nothing to send: no payment is needed this month.'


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


def _children(family):
    """
    Each child of the family as the email lists them, in the page's order. A
    child with Student Billing off is hand-billed: never sent, never listed.
    Every figure is issued_now's: what was issued once sent, what a send would
    issue for a draft.
    """
    return [
        email_child(invoice, issued_now(invoice), family.school)
        for invoice in family.invoices if invoice.student.student_billing_enabled
    ]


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


"""
The invoice email to a family (MAP-402).

Reads only: no HTTP call and no write happens here.
"""
from ..models import FamilyInvoiceNote


def family_key(email):
    """What makes two invoices one family: the contact email, without outer
    spaces and in lower case."""
    return email.strip().lower()


def note_for(school, period_start, contact_email):
    """The office's note to this family for the month; '' when none is saved."""
    note = (
        FamilyInvoiceNote.objects
        .filter(school=school, period_start=period_start, contact_email=family_key(contact_email))
        .values_list('note', flat=True)
        .first()
    )
    return note or ''

"""
The invoice email to a family (MAP-402).

One template for every pre-billing invoice email: a single student's email is
a family email with one child. The preview and every send build the email
here, so what the office previews is what the family receives.

Reads only: no HTTP call and no write happens here. The email is plain text;
no HTML part is built.
"""
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from ..models import FamilyInvoiceNote

ZERO = Decimal('0.00')

# What the family is asked to do about one child's invoice.
TO_PAY = 'to_pay'            # an amount is owing: listed with its payment link
NO_PAYMENT = 'no_payment'    # lessons, but $0.00 owing (covered by credit)
PAID = 'paid'                # already paid: named, without lessons or link

BALANCE_OWING_LABEL = 'Balance owing from earlier lessons'
LINK_PLACEHOLDER = '(link added when the invoice is sent)'
REPLACES_EARLIER = (
    'This replaces the invoice we sent earlier. The earlier payment link no longer works.'
)
CHANGES_LATER = 'Changes made after you pay will appear on your next invoice.'


class MissingPaymentLink(Exception):
    """An email about to be sent lists a child to pay who has no payment link."""


@dataclass(frozen=True)
class EmailChild:
    """One child's part of the email."""
    name: str
    lines: tuple                    # ((date or None, whole minutes), ...), one per lesson
    amount: Decimal                 # the amount due
    balance_owing: Decimal = ZERO   # part of `amount` owed from earlier lessons
    credit_applied: Decimal = ZERO  # wallet credit already taken off
    payment_url: str | None = None  # None until the child's invoice is sent
    state: str = TO_PAY
    revised: bool = False           # replaces an invoice sent earlier (after a Recall)
    invoice_id: int | None = None


@dataclass(frozen=True)
class FamilyEmail:
    """The email as it is sent: who to, the subject and the text."""
    to: str
    greeting: str
    children: tuple     # the children the text lists, in the family page's order
    note: str
    subject: str
    text: str
    html: None = None   # no HTML part: the email is its text

    @property
    def to_pay(self):
        """The listed children with an amount owing."""
        return tuple(child for child in self.children if child.state == TO_PAY)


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


def greeting_for(contact):
    """The contact's first name; without one the full name; without any, "Hello,"."""
    name = (contact.first_name or '').strip() or contact.get_full_name().strip()
    return f'Dear {name},' if name else 'Hello,'


def lesson_lines(items):
    """(date or None, whole minutes) per issued line (the API's `lessons` shape)."""
    return tuple(
        (
            date.fromisoformat(str(item['scheduled_date'])[:10]) if item['scheduled_date'] else None,
            int((Decimal(str(item['duration'])) * 60).to_integral_value(ROUND_HALF_UP)),
        )
        for item in items
    )


def listed(children):
    """
    The children the email names, in the order given. A child with no lessons
    that month is left out, unless the child's invoice is paid or already has
    a payment link.
    """
    return tuple(
        child for child in children
        if child.lines or child.state == PAID or child.payment_url
    )


def awaiting_link(children):
    """The listed children with an amount owing and no payment link yet."""
    return tuple(
        child for child in listed(children)
        if child.state == TO_PAY and not child.payment_url
    )


def build(school, contact, period_start, children, note, preview):
    """
    The email to `contact` about `children` (EmailChild, in the page's order):
    those `listed` names. With preview=False every listed child with an amount
    owing must carry its payment link: MissingPaymentLink otherwise, so the
    placeholder a preview shows for an unsent child can never be emailed.
    """
    children = listed(children)
    if not preview:
        missing = [child.name for child in awaiting_link(children)]
        if missing:
            raise MissingPaymentLink(f'No payment link for: {", ".join(missing)}')
    period_label = period_start.strftime('%B %Y')
    greeting = greeting_for(contact)
    note = note.strip()
    return FamilyEmail(
        to=contact.email.strip(),
        greeting=greeting,
        children=children,
        note=note,
        subject=f'{school.name} — invoice for {period_label}',
        text=render_text(school.name, greeting, period_label, children, note),
    )


def render_text(school_name, greeting, period_label, children, note):
    """The email's text: greeting, note, each child, the total, the sign-off."""
    opening = (
        f'Here is your invoice for {period_label}.' if len(children) == 1
        else f'Here are your invoices for {period_label}.'
    )
    if any(child.revised for child in children if child.state != PAID):
        opening += f'\n{REPLACES_EARLIER}'
    paragraphs = [greeting, note, opening, *(_child_text(child) for child in children)]
    if len(children) > 1:
        label = (
            'Total still to pay' if any(child.state == PAID for child in children)
            else 'Family total'
        )
        total = sum((child.amount for child in children if child.state == TO_PAY), ZERO)
        paragraphs.append(f'{label}: {_money(total)}')
    paragraphs += [CHANGES_LATER, f'Thank you,\n{school_name}']
    return '\n\n'.join(paragraph for paragraph in paragraphs if paragraph)


def _child_text(child):
    if child.state == PAID:
        return f'{child.name} — Paid. Thank you.'
    lines = [child.name, *(f'  {_lesson(day, minutes)}' for day, minutes in child.lines)]
    if child.balance_owing > ZERO:
        lines.append(f'  {BALANCE_OWING_LABEL}: {_money(child.balance_owing)}')
    if child.credit_applied > ZERO:
        lines.append(f'  Credit applied: {_money(child.credit_applied)}')
    lines.append(f'  Amount due: {_money(child.amount)}')
    if child.state == NO_PAYMENT:
        lines.append('  No payment needed this month.')
    else:
        lines.append(f'  Pay online: {child.payment_url or LINK_PLACEHOLDER}')
    return '\n'.join(lines)


def _lesson(day, minutes):
    """One lesson line: Sunday, January 10 - 45 minutes."""
    when = f'{day:%A, %B} {day.day}' if day is not None else 'Unknown'
    return f'{when} - {minutes} minutes'


def _money(amount):
    return f'${amount:.2f}'

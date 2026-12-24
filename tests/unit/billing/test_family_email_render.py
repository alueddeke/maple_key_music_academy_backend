"""
MAP-402 — the text of the family's invoice email.

family_email.build is pure: these tests hand it the children and read the
text back. No database, no provider.
"""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from billing.services.family_email import (
    BALANCE_OWING_LABEL,
    CHANGES_LATER,
    LINK_PLACEHOLDER,
    NO_PAYMENT,
    PAID,
    REPLACES_EARLIER,
    EmailChild,
    MissingPaymentLink,
    awaiting_link,
    build,
    lesson_lines,
)

SCHOOL = SimpleNamespace(name='Maple Key Music Academy')
MONTH = date(2027, 1, 1)


class Contact:
    def __init__(self, first_name='Pat', last_name='Parent', email='pat@example.com'):
        self.first_name, self.last_name, self.email = first_name, last_name, email

    def get_full_name(self):
        return f'{self.first_name} {self.last_name}'.strip()


def _link(name):
    return f'https://pay.example/order/?token={name.split()[0].lower()}'


def _child(name, amount='90.00', days=(10, 17), **kwargs):
    kwargs.setdefault('payment_url', _link(name))
    return EmailChild(
        name=name, lines=tuple((MONTH.replace(day=day), 45) for day in days),
        amount=Decimal(amount), **kwargs,
    )


def _email(*children, note='', contact=None, preview=False):
    return build(SCHOOL, contact or Contact(), MONTH, children, note, preview)


def _paragraphs(email):
    return email.text.split('\n\n')


def _block(email, name):
    """The paragraph about one child, as its lines."""
    (block,) = [p for p in _paragraphs(email) if p.split('\n')[0].startswith(name)]
    return block.split('\n')


def _total_line(email):
    (line,) = [p for p in _paragraphs(email) if 'total' in p.lower()]
    return line


def test_email_greets_contact_first_name_and_puts_note_under_greeting():
    email = _email(_child('Ava Tester'), note='No lesson on the 24th.')

    greeting, note, opening = _paragraphs(email)[:3]
    assert greeting == 'Dear Pat,'
    assert note == 'No lesson on the 24th.'
    assert opening == 'Here is your invoice for January 2027.'
    # The student is named in the body, never greeted.
    assert 'Ava' not in greeting


@pytest.mark.parametrize('first_name, last_name, greeting', [
    ('Pat', 'Parent', 'Dear Pat,'),
    ('  Pat ', 'Parent', 'Dear Pat,'),
    ('', 'Parent', 'Dear Parent,'),
    ('   ', 'Parent', 'Dear Parent,'),
    ('', '', 'Hello,'),
])
def test_greeting_falls_back_to_full_name_then_hello(first_name, last_name, greeting):
    email = _email(_child('Ava Tester'), contact=Contact(first_name, last_name))

    assert email.greeting == greeting
    assert _paragraphs(email)[0] == greeting


def test_subject_names_the_school_and_month_and_the_email_goes_to_the_contact():
    email = _email(_child('Ava Tester'), contact=Contact(email=' pat@example.com '))

    assert email.subject == f'{SCHOOL.name} — invoice for January 2027'
    assert email.to == 'pat@example.com'


def test_email_lists_each_child_with_own_link_and_family_total():
    ava, ben = _child('Ava Tester', '300.00'), _child('Ben Tester', '120.50')

    email = _email(ava, ben)

    paragraphs = _paragraphs(email)
    assert 'Here are your invoices for January 2027.' in paragraphs
    ava_block, ben_block = _block(email, 'Ava Tester'), _block(email, 'Ben Tester')
    assert ava_block[-2:] == ['  Amount due: $300.00', f'  Pay online: {_link("Ava Tester")}']
    assert ben_block[-2:] == ['  Amount due: $120.50', f'  Pay online: {_link("Ben Tester")}']
    assert email.text.count(_link('Ava Tester')) == email.text.count(_link('Ben Tester')) == 1
    # The children in the order given, then the total of what is to pay.
    order = [paragraphs.index('\n'.join(block)) for block in (ava_block, ben_block)]
    assert order == sorted(order)
    assert _total_line(email) == f'Family total: ${ava.amount + ben.amount:.2f}'
    assert paragraphs.index(_total_line(email)) == order[-1] + 1


def test_email_lists_lesson_dates_with_length():
    # 10 January 2027 is a Sunday.
    lines = lesson_lines([
        {'scheduled_date': '2027-01-10', 'duration': '0.75'},
        {'scheduled_date': '2027-01-18', 'duration': '1.00'},
        {'scheduled_date': '2027-01-26', 'duration': '0.5'},
    ])
    child = EmailChild(name='Ava Tester', lines=lines, amount=Decimal('90.00'),
                       payment_url=_link('Ava Tester'))

    assert lines == ((date(2027, 1, 10), 45), (date(2027, 1, 18), 60), (date(2027, 1, 26), 30))
    assert _block(_email(child), 'Ava Tester')[1:4] == [
        '  Sunday, January 10 - 45 minutes',
        '  Monday, January 18 - 60 minutes',
        '  Tuesday, January 26 - 30 minutes',
    ]


def test_lesson_without_a_date_is_still_listed():
    lines = lesson_lines([{'scheduled_date': None, 'duration': '1.00'}])
    child = EmailChild(name='Ava Tester', lines=lines, amount=Decimal('60.00'),
                       payment_url=_link('Ava Tester'))

    assert lines == ((None, 60),)
    assert _block(_email(child), 'Ava Tester')[1] == '  Unknown - 60 minutes'


def test_email_ends_with_changes_sentence():
    for children in ([_child('Ava Tester')], [_child('Ava Tester'), _child('Ben Tester')]):
        paragraphs = _paragraphs(_email(*children))

        assert paragraphs[-2] == CHANGES_LATER
        assert paragraphs[-1] == f'Thank you,\n{SCHOOL.name}'


def test_one_child_email_has_no_family_total():
    email = _email(_child('Ava Tester'))

    assert 'Here is your invoice for January 2027.' in _paragraphs(email)
    assert 'total' not in email.text.lower()


def test_zero_amount_child_listed_without_link():
    ava = _child('Ava Tester', '300.00')
    ben = _child('Ben Tester', '0.00', state=NO_PAYMENT, payment_url=None,
                 credit_applied=Decimal('90.00'))

    email = _email(ava, ben)   # a real send: Ben needs no link

    assert _block(email, 'Ben Tester') == [
        'Ben Tester',
        '  Sunday, January 10 - 45 minutes',
        '  Sunday, January 17 - 45 minutes',
        '  Credit applied: $90.00',
        '  Amount due: $0.00',
        '  No payment needed this month.',
    ]
    assert email.text.count('Pay online:') == 1
    assert _total_line(email) == f'Family total: ${ava.amount:.2f}'
    assert email.to_pay == (ava,)


def test_child_without_lessons_is_left_out():
    ava = _child('Ava Tester')
    ben = _child('Ben Tester', '0.00', days=(), state=NO_PAYMENT, payment_url=None)
    cal = _child('Cal Tester', '40.00', days=(), payment_url=None)

    email = _email(ava, ben, cal)

    assert email.children == (ava,)
    assert 'Ben' not in email.text and 'Cal' not in email.text
    # One child is listed, so the email reads as a one-child email.
    assert email.text == _email(ava).text


def test_awaiting_link_is_each_listed_child_to_pay_without_a_link():
    """What a send still has to create: not a child at $0.00, a paid child, a
    child with a link, or a child the email leaves out for having no lesson."""
    waiting = _child('Ava Tester', payment_url=None)
    also_waiting = _child('Eve Tester', '30.00', payment_url=None)
    others = (
        _child('Ben Tester', '0.00', state=NO_PAYMENT, payment_url=None),
        _child('Cal Tester', state=PAID, payment_url=None),
        _child('Dan Tester'),
        _child('Fay Tester', '40.00', days=(), payment_url=None),
    )

    assert awaiting_link((waiting, *others, also_waiting)) == (waiting, also_waiting)
    # The same children a send refuses to email without their link.
    with pytest.raises(MissingPaymentLink, match='Ava Tester, Eve Tester'):
        _email(waiting, *others, also_waiting)


def test_child_with_a_payment_link_is_never_left_out():
    """An invoice that was sent has a live link, whatever is known of its lessons."""
    ava = _child('Ava Tester')
    ben = _child('Ben Tester', '60.00', days=())

    email = _email(ava, ben)

    assert email.children == (ava, ben)
    assert _block(email, 'Ben Tester') == [
        'Ben Tester', '  Amount due: $60.00', f'  Pay online: {_link("Ben Tester")}',
    ]


def test_paid_sibling_listed_as_paid_without_link():
    ava = _child('Ava Tester', '300.00', state=PAID)
    ben = _child('Ben Tester', '120.00')

    email = _email(ava, ben)

    assert _block(email, 'Ava Tester') == ['Ava Tester — Paid. Thank you.']
    assert _link('Ava Tester') not in email.text
    assert _total_line(email) == f'Total still to pay: ${ben.amount:.2f}'
    assert 'Family total' not in email.text
    assert email.to_pay == (ben,)


def test_paid_child_without_lessons_is_still_named():
    ava = _child('Ava Tester', '300.00', days=(), state=PAID)

    email = _email(ava, _child('Ben Tester'))

    assert _block(email, 'Ava Tester') == ['Ava Tester — Paid. Thank you.']


def test_revised_invoice_line_only_after_a_recall():
    ava, ben = _child('Ava Tester'), _child('Ben Tester')
    recalled_ben = _child('Ben Tester', revised=True)
    paid_ava = _child('Ava Tester', state=PAID, revised=True)

    assert REPLACES_EARLIER not in _email(ava, ben).text
    # A paid child's earlier invoice is not what this email replaces.
    assert REPLACES_EARLIER not in _email(paid_ava, ben).text
    opening = _paragraphs(_email(ava, recalled_ben))[1]
    assert opening == f'Here are your invoices for January 2027.\n{REPLACES_EARLIER}'


def test_balance_owing_and_credit_lines_only_above_zero():
    plain = _email(_child('Ava Tester'))
    both = _email(_child(
        'Ava Tester', '100.00', balance_owing=Decimal('40.00'), credit_applied=Decimal('30.00'),
    ))

    assert BALANCE_OWING_LABEL not in plain.text
    assert 'Credit applied' not in plain.text
    assert _block(both, 'Ava Tester')[-4:] == [
        f'  {BALANCE_OWING_LABEL}: $40.00',
        '  Credit applied: $30.00',
        '  Amount due: $100.00',
        f'  Pay online: {_link("Ava Tester")}',
    ]


def test_note_line_breaks_kept():
    note = 'Line one.\nLine two.\n\nA new paragraph.'

    email = _email(_child('Ava Tester'), note=note)

    assert email.text.startswith(f'Dear Pat,\n\n{note}\n\nHere is your invoice')


@pytest.mark.parametrize('note', ['', '   ', '\n\n'])
def test_empty_note_leaves_no_gap(note):
    email = _email(_child('Ava Tester'), note=note)

    assert email.text.startswith('Dear Pat,\n\nHere is your invoice for January 2027.\n\nAva Tester\n')
    assert '\n\n\n' not in email.text


def test_text_part_has_no_markup():
    """The note is sent as typed: nothing is escaped, nothing is read as markup,
    and there is no HTML part."""
    note = 'Bring <b>both</b> books & a pencil. <script>alert(1)</script>'

    email = _email(_child('Ava <i>Tester</i>'), note=note)

    assert note in email.text
    assert 'Ava <i>Tester</i>' in email.text
    assert '&amp;' not in email.text and '&lt;' not in email.text
    assert email.html is None


def test_send_mode_refuses_a_child_to_pay_without_a_link():
    ava = _child('Ava Tester')
    unsent_ben = _child('Ben Tester', payment_url=None)

    with pytest.raises(MissingPaymentLink):
        _email(ava, unsent_ben)

    preview = _email(ava, unsent_ben, preview=True)
    assert _block(preview, 'Ben Tester')[-1] == f'  Pay online: {LINK_PLACEHOLDER}'
    assert _block(preview, 'Ava Tester')[-1] == f'  Pay online: {_link("Ava Tester")}'
    # Sent with the link, the email is the preview with the placeholder filled in.
    sent = _email(ava, _child('Ben Tester'))
    assert sent.text == preview.text.replace(LINK_PLACEHOLDER, _link('Ben Tester'))
    assert LINK_PLACEHOLDER not in sent.text

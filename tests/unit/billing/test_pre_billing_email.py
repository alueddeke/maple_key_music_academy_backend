"""
MAP-222: the parent invoice email is sent from the school's billing address,
carries the school's Reply-To when one is set, and stays a plain-text message.

MAP-402: the service sends the email family_email.build made (one child or a
whole family), with one payment URL for each child who has an amount to pay.
"""
from datetime import date
from decimal import Decimal
from email.utils import parseaddr
from types import SimpleNamespace
from unittest import mock

import pytest
from django.conf import settings
from django.core import mail

from billing.services.email_service import PreBillingEmailService
from billing.services.family_email import BALANCE_OWING_LABEL, PAID, EmailChild, build

PAYMENT_URL = 'https://example.myhelcim.com/order/?token=abc123'
SIBLING_URL = 'https://example.myhelcim.com/order/?token=def456'
MONTH = date(2026, 10, 1)
CONTACT = SimpleNamespace(
    first_name='Pat', email='parent@example.com', get_full_name=lambda: 'Pat Parent',
)


def _child(name='Sam Student', payment_url=PAYMENT_URL, **kwargs):
    return EmailChild(
        name=name, lines=((date(2026, 10, 4), 60), (date(2026, 10, 11), 60)),
        amount=Decimal('120.00'), payment_url=payment_url, **kwargs,
    )


def _send(school, *children, **child):
    email = build(school, CONTACT, MONTH, children or [_child(**child)], note='', preview=False)
    return email, PreBillingEmailService.send_payment_request(email, school)


@pytest.mark.django_db
def test_sent_from_school_name_at_invoice_address(school_settings):
    school = school_settings.school

    _, (ok, _) = _send(school)

    assert ok
    assert len(mail.outbox) == 1
    name, address = parseaddr(mail.outbox[0].from_email)
    assert name == school.name
    assert address == settings.INVOICE_EMAIL_ADDRESS


@pytest.mark.django_db
def test_subject_names_school_and_period(school_settings):
    school = school_settings.school

    _send(school)

    assert mail.outbox[0].subject == f'{school.name} — invoice for October 2026'


@pytest.mark.django_db
def test_reply_to_is_the_school_setting_when_set(school_settings):
    school_settings.invoice_reply_to_email = 'office@example.org'
    school_settings.save()

    _send(school_settings.school)

    assert mail.outbox[0].reply_to == ['office@example.org']


@pytest.mark.django_db
def test_no_reply_to_when_setting_blank(school_settings):
    assert school_settings.invoice_reply_to_email == ''

    _send(school_settings.school)

    assert mail.outbox[0].reply_to == []


@pytest.mark.django_db
def test_no_reply_to_when_school_has_no_settings_row(school):
    _send(school)

    assert mail.outbox[0].reply_to == []


@pytest.mark.django_db
def test_text_only_message_with_one_payment_url_per_child_to_pay(school_settings):
    email, _ = _send(
        school_settings.school,
        _child('Ava Student'),
        _child('Ben Student', payment_url=SIBLING_URL),
        _child('Cal Student', payment_url='https://example.myhelcim.com/order/?token=paid', state=PAID),
    )

    (sent,) = mail.outbox
    message = sent.message()
    assert message.get_content_type() == 'text/plain'
    assert not message.is_multipart()
    assert sent.to == [CONTACT.email]
    assert sent.body == email.text
    assert sent.body.count(PAYMENT_URL) == sent.body.count(SIBLING_URL) == 1
    assert sent.body.count('https://') == 2


@pytest.mark.django_db
def test_balance_owing_line_only_when_something_is_owed(school_settings):
    """MAP-400: the family sees which part of the amount is from earlier lessons."""
    _send(school_settings.school, balance_owing=Decimal('25.00'))
    _send(school_settings.school, balance_owing=Decimal('0.00'))
    _send(school_settings.school)

    with_owing, zero, not_given = (message.body for message in mail.outbox)
    assert f'{BALANCE_OWING_LABEL}: $25.00' in with_owing
    assert 'Amount due: $120.00' in with_owing
    assert BALANCE_OWING_LABEL not in zero
    assert zero == not_given


@pytest.mark.django_db
def test_provider_failure_is_returned_not_raised(school_settings):
    """The caller stores the sentence on the invoice and offers Resend."""
    with mock.patch(
        'billing.services.email_service.EmailMessage.send', side_effect=RuntimeError('provider down'),
    ):
        _, (ok, message) = _send(school_settings.school)

    assert ok is False
    assert message == 'Failed to send email: provider down'
    assert mail.outbox == []

"""
MAP-402 — a note and one email per family.

A family is the invoices of one month that share a contact email. The office
writes one note per family and month; the family gets one email that lists
every child.

Months and the World helper are those of test_lesson_rows_truth: `NEXT` is the
month being invoiced, `THIS` an earlier one. Prices come from the school's
settings.
"""
import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APIClient

from billing.models import BillableContact, FamilyInvoiceNote, PreBillingInvoice
from tests.integration.billing.test_lesson_rows_truth import NEXT, THIS, World

pytestmark = pytest.mark.django_db
User = get_user_model()

NOT_FOUND = {'error': 'Invoice not found'}
NOTE_NOT_TEXT = {'error': 'The note must be text.'}
NOTE_TOO_LONG = {'error': 'The note can be at most 1,000 characters.'}
NOTE_LIMIT = 1000


@pytest.fixture
def world(school, school_settings, teacher_user, management_user):
    return World(school, school_settings, teacher_user, management_user)


def _contact(student):
    return BillableContact.objects.get(student=student, is_primary=True)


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

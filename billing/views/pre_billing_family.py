"""
billing/views/pre_billing_family.py

The family's note and its one email (MAP-402). A family is addressed by the
id of any one of its invoices: the contact email is never part of a URL.
Another school's invoice id is a 404.

Endpoints:
  PUT  /api/billing/management/pre-billing/<invoice_id>/family/note/ → management_pre_billing_family_note
"""
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from custom_auth.decorators import management_required
from ..models import PreBillingInvoice
from ..services import family_sending

NOT_FOUND = {'error': 'Invoice not found'}


@api_view(['PUT'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_family_note(request, invoice_id):
    """
    PUT /api/billing/management/pre-billing/<invoice_id>/family/note/

    Save the office's note to this family for the month. Body {"note": text}.
    One note per family and month, whichever sibling's invoice is named, and
    whatever the invoices' status. '' clears it.

    200 → {"note": <as stored: outer white space trimmed>}
    400 → the note is missing or not text, or longer than 1,000 characters.
    """
    try:
        family = family_sending.family_of(request.user.school, invoice_id)
    except PreBillingInvoice.DoesNotExist:
        return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
    body = request.data if isinstance(request.data, dict) else {}
    try:
        note = family_sending.save_note(family, body.get('note'), request.user)
    except family_sending.NoteRefused as refused:
        return Response({'error': str(refused)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({'note': note})

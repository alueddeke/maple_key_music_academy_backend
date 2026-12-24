"""
billing/views/pre_billing_family.py

The family's note and its one email (MAP-402). A family is addressed by the
id of any one of its invoices: the contact email is never part of a URL.
Another school's invoice id is a 404.

Endpoints:
  PUT  /api/billing/management/pre-billing/<invoice_id>/family/note/ → management_pre_billing_family_note
  GET  /api/billing/management/pre-billing/<invoice_id>/family/email-preview/ → management_pre_billing_family_email_preview
  POST /api/billing/management/pre-billing/<invoice_id>/family/send/ → management_pre_billing_family_send
  POST /api/billing/management/pre-billing/<invoice_id>/family/resend-email/ → management_pre_billing_family_resend_email

No transaction wraps these requests: every Helcim call and every email call
is made outside any transaction (STATE.md hard rule, T-19-03-06).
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


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_family_email_preview(request, invoice_id):
    """
    GET /api/billing/management/pre-billing/<invoice_id>/family/email-preview/

    The email a Send to family would send now, built by the same function as
    the send. Makes no Helcim call and changes nothing.

    200 → {"to", "subject", "text", "html"}. `html` is always null: the email
    is plain text. A child whose invoice is not sent yet shows
    "(link added when the invoice is sent)" where the payment link will be.
    400 → nothing to send this month, or the family has no primary contact.
    """
    try:
        family = family_sending.family_of(request.user.school, invoice_id)
    except PreBillingInvoice.DoesNotExist:
        return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
    try:
        email = family_sending.preview_family_email(family)
    except family_sending.FamilyRefused as refused:
        return Response({'error': str(refused)}, status=refused.status)
    return Response({
        'to': email.to, 'subject': email.subject, 'text': email.text, 'html': email.html,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_family_send(request, invoice_id):
    """
    POST /api/billing/management/pre-billing/<invoice_id>/family/send/

    Send to family: a Helcim invoice for each child who needs one, then one
    email listing every child with its own payment link. Pressing it again is
    the retry: only what is missing is done. The body is ignored.

    200 → {"sent": [ids of the invoices this call sent], "failed":
    [{"invoice_id", "error"}], "email_sent", "email_error"}. While `failed` is not empty no
    email is sent. With `failed` empty and `email_sent` false, the invoices
    exist and `email_error` says why the email did not go out.
    400 → nothing to send, already sent, or no primary contact.
    409 → this family is being sent right now, or a send run is live for the
    month. Every 4xx means nothing was attempted and nothing changed.
    """
    try:
        result = family_sending.send_family(request.user.school, invoice_id)
    except PreBillingInvoice.DoesNotExist:
        return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
    except family_sending.FamilyRefused as refused:
        return Response({'error': str(refused)}, status=refused.status)
    return Response(result)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@management_required
def management_pre_billing_family_resend_email(request, invoice_id):
    """
    POST /api/billing/management/pre-billing/<invoice_id>/family/resend-email/

    Send the family's one email again, with the payment links and the note as
    they are now. No Helcim call. The body is ignored.

    200 → {"email_sent": true, "email_error": ""}
    502 → {"error"}: the provider did not take the email; the same text is
    stored on the sent and adjusted invoices the email listed.
    400 → no invoice of the family is sent yet, a child with an amount owing
    is not sent yet (the child is named), or no primary contact.
    409 → this family is being sent right now. Every 4xx means nothing was
    attempted and nothing changed.
    """
    try:
        ok, error = family_sending.resend_family_email(request.user.school, invoice_id)
    except PreBillingInvoice.DoesNotExist:
        return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
    except family_sending.FamilyRefused as refused:
        return Response({'error': str(refused)}, status=refused.status)
    if not ok:
        return Response({'error': error}, status=status.HTTP_502_BAD_GATEWAY)
    return Response({'email_sent': True, 'email_error': ''})


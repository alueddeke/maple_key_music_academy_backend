"""
One-time cleanup after the Student Billing switch ships (MAP-399, Requirement 5).

Deletes PreBillingInvoice rows in status ``draft`` whose student has Student
Billing off. Sent, adjusted and paid invoices are never touched. Dry run by
default; pass --apply to delete.

A draft that sits in a send run (InvoiceSendItem) is reported and left alone:
the run is the record of what was queued.

Usage:
    docker compose exec api python manage.py clear_drafts_for_disabled_students
    docker compose exec api python manage.py clear_drafts_for_disabled_students --apply
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from billing.models import InvoiceSendItem, PreBillingInvoice


class Command(BaseCommand):
    help = (
        'Delete draft pre-billing invoices of students with Student Billing off. '
        'Dry run unless --apply is given.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Delete the drafts. Without it nothing is changed.',
        )

    def handle(self, *args, **options):
        apply = options['apply']
        drafts = list(
            PreBillingInvoice.objects
            .filter(status='draft', student__student_billing_enabled=False)
            .select_related('student', 'school')
            .order_by('school_id', 'period_start', 'id')
        )
        in_run_ids = set(
            InvoiceSendItem.objects
            .filter(invoice__in=drafts)
            .values_list('invoice_id', flat=True)
        )
        deletable = [d for d in drafts if d.id not in in_run_ids]
        kept = [d for d in drafts if d.id in in_run_ids]

        if not apply:
            self.stdout.write(self.style.WARNING('DRY RUN — nothing will be deleted.'))

        for draft in deletable:
            self.stdout.write(self._line('delete', draft))
        for draft in kept:
            self.stdout.write(self._line('keep (in a send run)', draft))

        if apply and deletable:
            with transaction.atomic():
                PreBillingInvoice.objects.filter(
                    id__in=[d.id for d in deletable],
                    status='draft',
                    student__student_billing_enabled=False,
                ).delete()

        verb = 'Deleted' if apply else 'Would delete'
        self.stdout.write(
            f'{verb} {len(deletable)} draft(s); kept {len(kept)} draft(s) that are in a send run.'
        )
        if not apply and deletable:
            self.stdout.write('Run again with --apply to delete.')

    @staticmethod
    def _line(action, draft):
        return (
            f'  {action}: invoice {draft.id} — {draft.student.get_full_name()} '
            f'({draft.student.email}), {draft.school.name}, '
            f'{draft.period_start:%Y-%m}, ${draft.amount}'
        )

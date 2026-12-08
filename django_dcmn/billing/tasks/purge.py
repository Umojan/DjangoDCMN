"""Retention (DESIGN §2.1)."""

from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .. import flags
from ..models import Invoice, InvoiceAction, InvoiceLine

CLOSED = timedelta(days=90)
ABANDONED = timedelta(days=2)
BATCH = 500
BATCHES = 10


@shared_task(name='billing.tasks.purge_billing_pii', soft_time_limit=50, time_limit=60)
def purge_billing_pii() -> str:
    """Beat, daily 03:50 UTC: clear client data of closed invoices and abandoned drafts."""
    if not flags.enabled():
        return 'skipped'
    cleared = sum(_purge_batch() for _ in range(BATCHES))
    old = InvoiceAction.objects.filter(ip__isnull=False, created_at__lt=timezone.now() - CLOSED)
    # The ip goes with its invoice; an action without one after the same time.
    old.filter(Q(invoice__isnull=True) | Q(invoice__pii_purged_at__isnull=False)).update(ip=None)
    return f'cleared {cleared}'


def _purge_batch() -> int:
    now = timezone.now()
    due = Q(closed_at__lt=now - CLOSED) | Q(stage='discarded', closed_at__lt=now - ABANDONED)
    with transaction.atomic():
        ids = list(Invoice.objects.filter(due, pii_purged_at__isnull=True, is_open=False).order_by('pk')
                   .values_list('pk', flat=True)[:BATCH])
        Invoice.objects.filter(pk__in=ids).update(
            recipient_name='', recipient_email='', recipient_phone='', line_names=[], pii_purged_at=now)
        InvoiceLine.objects.filter(invoice__in=ids).exclude(note='').update(note='')
    return len(ids)

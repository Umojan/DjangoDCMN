"""The send job and the cleanup of our Square drafts (DESIGN §2.4)."""

from celery import shared_task

from .. import flags, send, slots


@shared_task(name='billing.tasks.process_invoice', soft_time_limit=50, time_limit=60)
def process_invoice(invoice_id: int) -> str:
    """Send a confirmed invoice: one run of the steps of §2.4."""
    if not flags.enabled():
        return 'skipped'
    with slots.take() as free:
        return send.process(invoice_id) if free else slots.put_back(process_invoice, invoice_id)


@shared_task(name='billing.tasks.cleanup_invoice', soft_time_limit=50, time_limit=60)
def cleanup_invoice(invoice_id: int) -> str:
    """Remove the Square draft of an invoice in stage `cleanup`."""
    if not flags.enabled():
        return 'skipped'
    with slots.take() as free:
        return send.cleanup(invoice_id) if free else slots.put_back(cleanup_invoice, invoice_id)

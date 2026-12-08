"""The client scan (DESIGN §2.9)."""

from celery import shared_task

from .. import flags, scan, slots


@shared_task(name='billing.tasks.scan_client', soft_time_limit=50, time_limit=60)
def scan_client(scan_id: str) -> str:
    """Find the profiles and invoices of one client; reads only."""
    if not flags.enabled():
        return 'skipped'
    with slots.take() as free:
        if not free:
            return slots.put_back(scan_client, scan_id)
        scan.run(scan_id)
        return 'done'

"""Zoho copy of the totals (DESIGN §5.6)."""

from celery import shared_task
from django.conf import settings

from .. import flags, notes, slots, zoho_sync

NO_SLOT_WAIT_S = 5


@shared_task(name='billing.tasks.sync_account', soft_time_limit=50, time_limit=60)
def sync_account(account_id: int) -> str:
    """Write the Square_* fields and the queued Notes of one OrderAccount."""
    if not flags.enabled():
        return 'skipped'
    with slots.take() as free:
        if not free:
            if not getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False):   # eager ignores the countdown: no end
                sync_account.apply_async((account_id,), countdown=NO_SLOT_WAIT_S)
            return 'no_slot'
        result = zoho_sync.write_account(account_id)
        if result not in ('off', 'retry'):
            wait_s = notes.flush(account_id)
            if wait_s:
                zoho_sync.postpone(account_id, wait_s)
        return result

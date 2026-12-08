"""Webhook events (DESIGN §4.2)."""

from celery import shared_task

from .. import events, flags, slots
from ..models import SquareEvent


@shared_task(name='billing.tasks.apply_square_event', soft_time_limit=50, time_limit=60)
def apply_square_event(event_id: int) -> str:
    """Apply one SquareEvent (row id)."""
    if not flags.enabled() or flags.effective_mode() == 'off':   # the row stays `new`
        return 'skipped'
    with slots.take() as free:
        if not free:
            return slots.put_back(apply_square_event, event_id)
        event = SquareEvent.objects.filter(pk=event_id).first()
        if event is None or event.state not in ('new', 'retry', 'working'):   # queued twice
            return 'skipped'
        return events.apply(event)

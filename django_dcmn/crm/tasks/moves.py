"""Tasks of a lead move (crm/moves.py)."""

import logging

from celery import shared_task
from django.db import DatabaseError

from orders.zoho_errors import ZohoTransientError

from .. import moves
from ..alerts import alert_ops

logger = logging.getLogger(__name__)

RETRY_S = (20, 60, 180)   # then the reconciler takes over (crm.tasks.links)
CALL_WAIT_S = 300      # the call's own Zoho sync usually takes seconds
CALL_TRIES = 12


@shared_task(name='crm.tasks.finish_move', bind=True, acks_late=True, max_retries=len(RETRY_S))
def finish_move(self, link_id: int) -> str:
    """Copy the rest of the old card and delete it; a short Zoho outage is retried here, a long one by the
    reconciler."""
    try:
        return moves.finish(link_id)
    except ZohoTransientError as exc:
        if self.request.retries >= len(RETRY_S):
            return 'unfinished'
        raise self.retry(exc=exc, countdown=RETRY_S[self.request.retries])


@shared_task(name='crm.tasks.absorb_phone_lead', bind=True, acks_late=True, max_retries=CALL_TRIES)
def absorb_phone_lead(self, phone_lead_id: int, order_id: int, deal_id: str) -> str:
    """The apostille lead of a call goes into the deal of the paid FBI order the client then placed."""
    try:
        outcome = moves.absorb(phone_lead_id, order_id, deal_id)
    except (moves.NotYet, ZohoTransientError, DatabaseError) as exc:   # the last: this process is ahead of a migration
        if self.request.retries >= CALL_TRIES:
            alert_ops('call_not_absorbed', f'{phone_lead_id}:{order_id}', 'FBI order: the call has its own lead',
                      f'The client of paid FBI order #{order_id} called first (phone lead #{phone_lead_id}), and that '
                      f'lead could not be joined with the order ({type(exc).__name__}). Check Apostille Services for '
                      f'a lead of the same client and move it into deal {deal_id}.')
            return 'given_up'
        raise self.retry(exc=exc, countdown=CALL_WAIT_S)
    logger.info('phone_lead_absorbed lead=%s order=%s outcome=%s', phone_lead_id, order_id, outcome)
    return outcome

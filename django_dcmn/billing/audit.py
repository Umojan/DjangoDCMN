"""The audit log (DESIGN §2.1 InvoiceAction)."""

from .models import InvoiceAction
from .types import Actor

KINDS = frozenset({
    'panel_opened', 'scan_done', 'customer_picked', 'customer_created', 'customer_completed', 'decided', 'attached',
    'detached', 'reviewed', 'extra_confirmed', 'send_confirmed', 'returned', 'step_ok', 'step_failed', 'published',
    'promoted_by_sync', 'status_changed', 'link_copied', 'cancel_refused', 'canceled', 'discarded', 'zoho_written',
    'zoho_blocked', 'note_written', 'contact_created', 'paused', 'price_changed', 'link_rotated', 'mismatch',
})
CALLERS = frozenset({'panel', 'gmail', 'system', 'admin'})
SYSTEM: Actor = {'kind': 'system'}
_CALLER_OF_KIND = {'staff': 'panel', 'gmail': 'gmail', 'system': 'system', 'admin': 'admin'}
_ACTOR_IDS = ('kind', 'staff_user_id', 'gmail_actor_id')   # a login may be an email address


def caller_of(actor: Actor) -> str:
    return _CALLER_OF_KIND[actor['kind']]


def record(kind: str, *, caller: str, actor: Actor, invoice=None, account=None, ip=None, data=None) -> InvoiceAction:
    """`data` holds ids, cents and codes only: never a name, an email or a phone."""
    if kind not in KINDS or caller not in CALLERS:
        raise ValueError(f'unknown audit kind or caller: {kind}, {caller}')
    return InvoiceAction.objects.create(
        kind=kind, caller=caller, actor={key: actor[key] for key in _ACTOR_IDS if key in actor},
        invoice=invoice, account=account or (invoice.account if invoice is not None else None), ip=ip,
        data=data or {})

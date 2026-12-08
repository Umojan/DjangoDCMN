"""Notes on the Zoho record of an invoice (DESIGN §5.6 rule 10).

`note` only writes an outbox row: it is called inside transactions and web requests. `flush` (in the
`sync_account` task) posts what is not on the record yet. Titles are the key, so a Note is never doubled.
"""

import logging
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from crm import zoho

from . import audit, status, zoho_sync
from .messages import zoho as messages
from .models import Invoice, InvoiceAction, OrderAccount
from .money import fmt
from .zoho_port import get_port

logger = logging.getLogger(__name__)

QUEUED, WRITTEN = 'note_queued', 'note_written'
REFUNDS = ('Partially Refunded', 'Refunded')
KEEP_DAYS = 7
NOTE_WAIT_S = 120
LOCK_KEY = 'billing:notes:{account_id}'


def note(invoice: Invoice, event: str) -> None:
    """Queue a Note on the invoice's record: 'sent', 'returned', 'extra', 'attached', 'detached' or a Zoho status.

    For 'detached' call it before the record changes: the Note goes to `invoice.account` of this moment.
    """
    if invoice.account_id is None:
        return
    # The outbox is a row of the audit table, written here and read by `flush`; it is not an audited action.
    InvoiceAction.objects.create(kind=QUEUED, invoice=invoice, account=invoice.account, data={
        'event': event, 'title': _title(invoice, event), 'code': invoice.return_code,
        'paid_cents': invoice.paid_net_cents, 'total_cents': invoice.total_cents,
        'owed': status.owed(invoice)}, **zoho_sync.SYSTEM)
    zoho_sync.mark_dirty([invoice.account])


def flush(account_id: int) -> int:
    """Post the queued Notes of one record; the seconds to wait when some are left, else 0."""
    account = OrderAccount.objects.get(pk=account_id)
    pending = _pending(account)
    if not pending or account.zoho_state == 'off':
        return 0
    if not zoho_sync.gate_open():
        return zoho_sync.GATE_WAIT_S
    if not cache.add(LOCK_KEY.format(account_id=account_id), 1, zoho_sync.LEASE_S):
        return NOTE_WAIT_S   # two runs would both miss the title and post twice
    port = get_port()
    try:
        if not zoho_sync.record_allowed(port, account):
            return zoho_sync.NOT_TEST_WAIT_S
        titles = {str(row.get('Note_Title') or '') for row in port.list_notes(account.module, account.record_id)}
        for action in pending:
            title = action.data['title']
            if title not in titles:
                port.add_note(account.module, account.record_id, title, _content(action))
                titles.add(title)
            audit.record(WRITTEN, invoice=action.invoice, account=account,
                         data={'event': action.data['event'], 'title': title}, **zoho_sync.SYSTEM)
    except (zoho.ZohoTransient, zoho.ZohoPermanent) as exc:
        logger.warning('billing_note_failed module=%s id=%s code=%s', account.module, account.record_id, exc.code)
        return NOTE_WAIT_S
    finally:
        cache.delete(LOCK_KEY.format(account_id=account_id))
    return 0


def _pending(account: OrderAccount) -> list[InvoiceAction]:
    rows = InvoiceAction.objects.filter(account=account)
    written = {data.get('title') for data in rows.filter(kind=WRITTEN).values_list('data', flat=True)}
    queued = rows.filter(kind=QUEUED, created_at__gte=timezone.now() - timedelta(days=KEEP_DAYS))
    by_title = {action.data['title']: action for action in queued.select_related('invoice').order_by('-pk')}
    return sorted((action for title, action in by_title.items() if title not in written), key=lambda row: row.pk)


def _title(invoice: Invoice, event: str) -> str:
    words = messages.NOTE_TITLES.get(event, event)
    if event in REFUNDS:   # two partial refunds are two Notes
        words += f' {fmt(invoice.refunded_cents)}'
    if event == 'returned' and invoice.generation > 1:
        words += f' ({invoice.generation})'
    return f'DCMN · {invoice.ref} · {words}'


def _content(action: InvoiceAction) -> str:
    from . import link   # link reads Square through modules that import this one

    invoice, data = action.invoice, action.data
    event = data['event']
    if event == 'returned':
        code = data.get('code') or ''
        reason = messages.RETURN_REASONS.get(code) or (messages.RETURN_REASON_SQUARE if code else '')
        return f'{messages.NOTE_LEADS["returned"]} {reason}'.strip()
    lead = messages.NOTE_LEADS.get(f'sent_{invoice.delivery}' if event == 'sent' else event, '')
    parts = [lead.format(reason=invoice.extra_reason),
             messages.NOTE_MONEY.format(paid=fmt(data['paid_cents']), total=fmt(data['total_cents']))]
    parts.append(_owed(data['owed']))
    parts.append(link.stable_url(invoice))
    login = (invoice.confirmed_by or {}).get('login')
    by = f' · by {login}' if login and event not in ('attached', 'detached') else ''
    return ' '.join(part for part in parts if part) + by


def _owed(parts: list) -> str:
    """`parts` is status.owed, read back from JSON."""
    if len(parts) < 2:
        texts = [(messages.NOTE_BALANCE if due else messages.NOTE_BALANCE_NO_DATE).format(balance=fmt(cents), due=due)
                 for cents, due in parts]
        return ' '.join(texts)
    (now, due), *rest = parts
    return messages.NOTE_NEXT.format(now=fmt(now), due=due, balance=fmt(sum(cents for cents, _due in rest)),
                                     later=rest[-1][1])

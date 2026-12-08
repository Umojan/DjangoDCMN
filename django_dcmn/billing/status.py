"""Status from Square objects and the rollup of a record (DESIGN §2.6, §2.7).

Square objects come as dicts with the field names of billing/square/types.py (SquareRequest, SquarePayment,
SquareRefund), so `dataclasses.asdict` gives them.
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from django.db import transaction
from django.db.models import Q

from .models import Invoice, OrderAccount
from .money import fmt

OPEN_STATUSES = frozenset({'SCHEDULED', 'UNPAID', 'PARTIALLY_PAID', 'PAYMENT_PENDING'})
REFUNDED_STATUSES = frozenset({'REFUNDED', 'PARTIALLY_REFUNDED'})
STOPPED_STATUSES = frozenset({'CANCELED', 'FAILED'})
NOT_BILLED_STATUSES = frozenset({'', 'DRAFT', 'DELETED'})
# Any other word keeps the old status and alerts `billing_unknown_status` (apply_snapshot).
KNOWN_STATUSES = OPEN_STATUSES | REFUNDED_STATUSES | STOPPED_STATUSES | {'PAID', 'DRAFT', 'DELETED'}
PAID_DAYS = 180
LEDGER_MAX = 1900


@dataclass(frozen=True)
class SquareFacts:
    square_status: str
    version: int
    started_at: datetime
    total_cents: int
    requests: tuple[dict, ...]
    payments: tuple[dict, ...]
    refunds: tuple[dict, ...]
    number: str
    public_url: str
    title: str
    created_at: datetime | None
    updated_at: datetime | None


@dataclass(frozen=True)
class Derived:
    status: str   # '' for a DRAFT, and for a word of Square we do not know (keep the old one)
    is_open: bool
    is_dead: bool
    payment_pending: bool
    total_cents: int
    paid_gross_cents: int
    refunded_cents: int
    refund_pending_cents: int
    paid_net_cents: int
    balance_due_cents: int
    next_due: date | None
    mismatch: bool


@dataclass(frozen=True)
class Rollup:
    status: str
    invoiced_cents: int
    paid_cents: int
    refunded_cents: int
    balance_cents: int
    open_count: int
    next_due: date | None
    link_invoice_id: int | None
    number: str
    ledger: str
    empty: bool


# --- One invoice ------------------------------------------------------------------------------------

def derive(facts: SquareFacts, *, stored_total_cents: int) -> Derived:
    word = facts.square_status
    is_open = word in OPEN_STATUSES
    completed = [payment for payment in facts.payments if payment['status'] == 'COMPLETED']
    paid_by_payments = sum(payment['amount_cents'] for payment in completed)
    requested = sum(request['computed_cents'] for request in facts.requests) or facts.total_cents
    paid_by_requests = sum(request['completed_cents'] for request in facts.requests)

    total = requested
    settled = word == 'PAID' and requested == paid_by_requests
    if stored_total_cents and not (is_open or word == 'DRAFT' or settled):
        total = stored_total_cents   # a closed invoice may show less than it asked for
    paid_gross = paid_by_requests
    if word in STOPPED_STATUSES or (word in REFUNDED_STATUSES and paid_gross < total):
        paid_gross = paid_by_payments
    if word in REFUNDED_STATUSES:
        total = max(total, paid_gross)

    refunded, pending, unread = _refunds(facts)
    status = _status(facts, paid_gross=paid_gross, refunded=refunded,
                     refundable=sum(payment['total_cents'] for payment in completed))
    return Derived(
        status=status, is_open=is_open, is_dead=_dead(word, paid_gross, total),
        payment_pending=word == 'PAYMENT_PENDING', total_cents=total, paid_gross_cents=paid_gross,
        refunded_cents=refunded, refund_pending_cents=pending, paid_net_cents=max(0, paid_gross - refunded),
        balance_due_cents=max(0, total - paid_gross) if is_open else 0,
        next_due=_next_due(facts.requests) if is_open else None,
        mismatch=unread or ((is_open or word == 'PAID') and paid_gross != paid_by_payments))


def _refunds(facts: SquareFacts) -> tuple[int, int, bool]:
    """(completed, pending, a refund could not be read). An unread one: the refunded amount of its payment."""
    done = pending = 0
    unread = False
    by_id = {refund['id']: refund for refund in facts.refunds}
    for payment in facts.payments:
        mine = [refund for refund in by_id.values() if refund['payment_id'] == payment['id']]
        pending += sum(refund['amount_cents'] for refund in mine if refund['status'] == 'PENDING')
        if set(payment['refund_ids']) - set(by_id):
            unread = True
            done += payment['refunded_cents']
        else:
            done += sum(refund['amount_cents'] for refund in mine if refund['status'] == 'COMPLETED')
    return done, pending, unread


def _status(facts: SquareFacts, *, paid_gross: int, refunded: int, refundable: int) -> str:
    """The table of §2.6, first match wins."""
    word = facts.square_status
    if word == 'REFUNDED':
        return 'Refunded'
    if word == 'PARTIALLY_REFUNDED':
        return 'Partially Refunded'
    if (word in STOPPED_STATUSES or word == 'PAID') and refunded > 0:
        return 'Refunded' if refunded >= refundable else 'Partially Refunded'
    if word == 'FAILED':
        return 'Failed'
    if word == 'CANCELED':
        return 'Canceled'
    if word == 'PAID':
        return 'Paid in Full'
    if word not in OPEN_STATUSES:
        return ''
    if paid_gross == 0:
        return 'Unpaid'
    if any(request['type'] == 'DEPOSIT' and request['completed_cents'] >= request['computed_cents']
           for request in facts.requests):
        return 'Deposit Paid'
    return 'Partially Paid'


def _dead(word: str, paid_gross_cents: int, total_cents: int) -> bool:
    return (word in STOPPED_STATUSES or word == 'DELETED'
            or (word in REFUNDED_STATUSES and paid_gross_cents < total_cents))


def _next_due(requests: Sequence[dict]) -> date | None:
    """The earliest due date that is not paid."""
    return min((date.fromisoformat(request['due_date']) for request in requests
                if request.get('due_date') and request['completed_cents'] < request['computed_cents']), default=None)


def owed(invoice: Invoice) -> list[tuple[int, str]]:
    """(cents, due date) of what is still to pay, the next date first. The plan before the first read from Square."""
    if invoice.source == 'dcmn' and invoice.stage == 'published' and not invoice.square_status:
        if invoice.payment_plan == 'deposit':
            plan = [(invoice.deposit_cents, invoice.due_deposit), (invoice.balance_cents_planned, invoice.due_balance)]
        else:
            plan = [(invoice.total_cents, invoice.due_full)]
        return [(cents, due.isoformat() if due else '') for cents, due in plan if cents]
    balance = invoice.balance_due_cents
    if not balance:
        return []
    by_date: dict[str, int] = {}
    for row in invoice.requests:
        left = row.get('computed_cents', 0) - row.get('completed_cents', 0)
        if row.get('due_date') and left > 0:
            by_date[row['due_date']] = by_date.get(row['due_date'], 0) + left
    if len(by_date) == 1:
        return [(balance, *by_date)]
    if sum(by_date.values()) != balance:   # no date is better than a wrong one
        return [(balance, '')]
    return [(by_date[due], due) for due in sorted(by_date)]


def is_dead(invoice: Invoice) -> bool:
    """It asks for nothing: canceled, failed, deleted, or a refund of a canceled deposit."""
    return _dead(invoice.square_status, invoice.paid_gross_cents, invoice.total_cents)


def _when(invoice: Invoice) -> datetime:
    return invoice.published_at or invoice.square_created_at or invoice.created_at


def money_class(invoice: Invoice, *, today: date) -> Literal['open', 'paid', 'closed']:
    word = invoice.square_status
    if word in OPEN_STATUSES or (word == 'DRAFT' and invoice.source == 'square_manual'):
        return 'open'
    if word in ('PAID', 'PARTIALLY_REFUNDED') and not is_dead(invoice) \
            and (today - _when(invoice).date()).days <= PAID_DAYS:
        return 'paid'
    return 'closed'


# --- A record ---------------------------------------------------------------------------------------

def rollup(invoices: Sequence[Invoice]) -> Rollup:
    """The totals of a record by the status in Square, not by our stage: a real invoice always counts."""
    rows = sorted((invoice for invoice in invoices
                   if invoice.mode == 'live' and invoice.square_status not in NOT_BILLED_STATUSES),
                  key=lambda invoice: (_when(invoice), invoice.pk), reverse=True)
    if not rows:
        return Rollup(status='', invoiced_cents=0, paid_cents=0, refunded_cents=0, balance_cents=0, open_count=0,
                      next_due=None, link_invoice_id=None, number='', ledger='', empty=True)
    open_rows = [invoice for invoice in rows if invoice.is_open]
    linked = (open_rows or rows)[0]
    due = [value for value in (_next_due(invoice.requests) for invoice in open_rows) if value]
    return Rollup(
        status=_rollup_status(rows, open_rows),
        invoiced_cents=sum(invoice.paid_gross_cents if is_dead(invoice) else invoice.total_cents for invoice in rows),
        paid_cents=sum(invoice.paid_net_cents for invoice in rows),
        refunded_cents=sum(min(invoice.refunded_cents, invoice.paid_gross_cents) for invoice in rows),
        balance_cents=sum(invoice.balance_due_cents for invoice in rows),
        open_count=len(open_rows), next_due=min(due, default=None), link_invoice_id=linked.pk,
        number=linked.invoice_number, ledger=_ledger(rows), empty=False)


def _rollup_status(rows: list[Invoice], open_rows: list[Invoice]) -> str:
    alive = [invoice for invoice in rows if not is_dead(invoice)]
    if open_rows:
        if sum(invoice.paid_net_cents for invoice in alive) == 0:
            return 'Unpaid'
        return 'Deposit Paid' if all(row.status == 'Deposit Paid' for row in open_rows) else 'Partially Paid'
    if not alive:
        return rows[0].status
    for invoice in alive:   # a word of Square we do not know is not "paid"
        if invoice.square_status not in REFUNDED_STATUSES | {'PAID'}:
            return invoice.status
    if all(invoice.status == 'Refunded' for invoice in alive):
        return 'Refunded'
    if any(invoice.refunded_cents > 0 or invoice.status in ('Refunded', 'Partially Refunded') for invoice in alive):
        return 'Partially Refunded'
    return 'Paid in Full'


def _ledger(rows: list[Invoice]) -> str:
    """One line per invoice, newest first, cut by whole lines."""
    lines = [_ledger_line(invoice) for invoice in rows]
    if len('\n'.join(lines)) <= LEDGER_MAX:
        return '\n'.join(lines)
    kept = lines
    while kept and len('\n'.join([*kept, _older(len(lines) - len(kept))])) > LEDGER_MAX:
        kept = kept[:-1]
    return '\n'.join([*kept, _older(len(lines) - len(kept))])


def _older(count: int) -> str:
    return f'+{count} older, see the panel'


def _ledger_line(invoice: Invoice) -> str:
    parts = [invoice.ref if invoice.source == 'dcmn' else 'Made by hand']
    if invoice.invoice_number:
        parts.append(f'#{invoice.invoice_number}')
    parts += [fmt(invoice.total_cents), invoice.status]
    if invoice.paid_net_cents:
        parts.append(f'paid {fmt(invoice.paid_net_cents)}')
    open_parts = owed(invoice)
    if open_parts:
        words = ('due', *['balance'] * (len(open_parts) - 1))
        parts.append(', '.join(f'{word} {fmt(cents)}' + (f' by {due}' if due else '')
                               for word, (cents, due) in zip(words, open_parts, strict=True)))
    if invoice.refund_pending_cents:
        parts.append(f'refund pending {fmt(invoice.refund_pending_cents)}')
    if invoice.is_extra:
        parts.append('extra charge')
    return ' · '.join(part for part in parts if part)


def counted_invoices(account: OrderAccount) -> list[Invoice]:
    """The invoices of the record; for a quote also those of its child orders."""
    mine = Q(account=account)
    if account.kind == 'quote' and account.record_id:
        mine |= Q(account__parent_quote_id=account.record_id, account__environment=account.environment)
    return list(Invoice.objects.filter(mine, environment=account.environment))


def refresh_account(account: OrderAccount) -> bool:   # stores it; True if dirty
    """Stores the rollup and the hash of the Zoho fields. True when Zoho does not have them yet; a record that never
    had an invoice stays clean. The caller (zoho_sync) changes zoho_state."""
    from . import zoho_sync

    with transaction.atomic():
        row = OrderAccount.objects.select_for_update().get(pk=account.pk)
        roll = rollup(counted_invoices(row))
        row.status, row.next_due, row.open_count = roll.status, roll.next_due, roll.open_count
        row.invoiced_cents, row.paid_cents = roll.invoiced_cents, roll.paid_cents
        row.refunded_cents, row.balance_cents = roll.refunded_cents, roll.balance_cents
        row.link_invoice_id = roll.link_invoice_id
        fields = zoho_sync.desired_fields(row, roll)
        if not row.written_hash and all(value is None for value in fields.values()):
            row.rollup_hash = ''
        else:
            row.rollup_hash = hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode()).hexdigest()
        stored = ['status', 'next_due', 'open_count', 'invoiced_cents', 'paid_cents', 'refunded_cents',
                  'balance_cents', 'link_invoice', 'rollup_hash']
        row.save(update_fields=stored)
    account.refresh_from_db(fields=stored)
    return row.rollup_hash != row.written_hash

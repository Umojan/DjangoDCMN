"""Square is the truth: read an invoice with its money and bring our row to it (DESIGN §4.2, §2.6).

A webhook, the scan, the sweep and the send job all end in `sync_invoice`. `match_or_mirror` finds the row of a
Square invoice; it is the only code that makes a mirror of one made by hand.
"""

import logging
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from crm import rules as crm_rules
from crm.alerts import alert_ops
from crm.models import ServiceSignal
from quotes.models import GAQL_MODULE

from . import audit, drafts, flags, notes, states, zoho_sync
from .models import IN_FLIGHT_STAGES, Invoice, SquareCustomerLink
from .square.client import SquareClient, client as square_client
from .square.types import SquareConflict, SquareInvoice, SquareOrder, SquarePermanent
from .status import KNOWN_STATUSES, SquareFacts, derive
from .types import RecipientInput

logger = logging.getLogger(__name__)

SYSTEM = {'caller': 'system', 'actor': audit.SYSTEM}
NOTE_STATUSES = frozenset({'Deposit Paid', 'Partially Paid', 'Paid in Full', 'Partially Refunded', 'Refunded',
                           'Canceled', 'Failed'})
SEEN = timedelta(seconds=60)
PII_DAYS = 90
ALERT_EVERY_S = 24 * 3600
# What an account or a manager sees of an invoice; a change of it is a change.
WATCHED = ('square_status', 'status', 'is_open', 'payment_pending', 'total_cents', 'paid_gross_cents',
           'refunded_cents', 'refund_pending_cents', 'paid_net_cents', 'balance_due_cents', 'requests',
           'invoice_number')


def reader() -> SquareClient:
    """Live: a client that may also remove a stray draft of ours. Else reads only."""
    return square_client('write' if flags.effective_mode() == 'live' else 'read')


def _invoices():
    return Invoice.objects.filter(environment=flags.environment())


# --- One invoice ------------------------------------------------------------------------------------

def sync_invoice(square_invoice_id: str, *, reason: str, client=None) -> Invoice | None:
    """Read it with its order, payments and refunds. None: it is gone, or a stray draft of ours."""
    started = timezone.now()
    client = client or reader()
    raw = client.get_invoice(square_invoice_id)
    if raw is None:
        return deleted(square_invoice_id)
    order = client.get_order(raw.order_id) if raw.order_id else None
    payments, refunds = _money(order, client)
    invoice = match_or_mirror(raw, client, order=order)
    if invoice is None:
        return None
    stage, status, refunded = invoice.stage, invoice.status, invoice.refunded_cents
    facts = SquareFacts(
        square_status=raw.status, version=raw.version, started_at=started,
        total_cents=order.total_cents if order else 0, requests=tuple(asdict(item) for item in raw.requests),
        payments=payments, refunds=refunds, number=raw.number, public_url=raw.public_url, title=raw.title,
        created_at=moment_of(raw.created_at), updated_at=moment_of(raw.updated_at))
    with transaction.atomic():
        changed = apply_snapshot(invoice, facts, raw)
        if stage != 'published' and invoice.stage == 'published':
            announce(invoice)
        if changed:
            _changed(invoice, reason=reason, status=status, refunded_cents=refunded)
    if changed and invoice.status == 'Paid in Full' and status != 'Paid in Full':
        _emit_paid(invoice)
    return invoice


def _money(order: SquareOrder | None, client) -> tuple[tuple[dict, ...], tuple[dict, ...]]:
    """A payment or a refund Square does not know is left out: `derive` sees that the sums differ."""
    payments, refunds = [], []
    for payment_id in order.payment_ids if order else ():
        payment = _or_none(client.get_payment, payment_id)
        if payment is None:
            continue
        payments.append(asdict(payment))
        refunds += [refund for refund_id in payment.refund_ids if (refund := _or_none(client.get_refund, refund_id))]
    return tuple(payments), tuple(asdict(refund) for refund in refunds)


def _or_none(read, object_id: str):
    try:
        return read(object_id)
    except SquarePermanent as exc:
        if exc.http_status == 404:
            return None
        raise


def apply_snapshot(invoice: Invoice, facts: SquareFacts, raw: SquareInvoice) -> bool:
    """Stores what Square says; True when something a person sees is different. An older snapshot is dropped, also
    at the same version: a refund does not always change it, and each change starts a newer read."""
    with transaction.atomic():
        row = Invoice.objects.select_for_update().get(pk=invoice.pk)
        changed = False
        if not _older(row, facts) and not (row.source == 'dcmn' and raw.status == 'DRAFT'):
            # A DRAFT of ours is compared with the version the send job stored, so it must stay the stored one.
            if row.source == 'dcmn' and raw.status != 'DELETED' and row.stage != 'published':
                states.promote(row, reason='sync')
            before = [getattr(row, name) for name in WATCHED]
            mismatch = _take(row, facts, raw)
            changed = before != [getattr(row, name) for name in WATCHED]
            _save(row)
            if mismatch and changed:
                _mismatch(row, 'payments', 'billing_mismatch',
                          f'{row.ref}: the payments do not add up to what the invoice says is paid, or a refund could '
                          'not be read. The amounts of the invoice are shown.')
    invoice.refresh_from_db()
    return changed


def _older(row: Invoice, facts: SquareFacts) -> bool:
    return ((row.square_version is not None and facts.version < row.square_version)
            or (row.snapshot_started_at is not None and facts.started_at < row.snapshot_started_at))


def _take(row: Invoice, facts: SquareFacts, raw: SquareInvoice) -> bool:
    """Facts of Square into the row; True when the amounts disagree."""
    known = raw.status in KNOWN_STATUSES
    row.square_version, row.square_status = facts.version, raw.status[:24]
    row.square_created_at, row.square_updated_at = facts.created_at, facts.updated_at
    row.snapshot_started_at, row.last_synced_at = facts.started_at, timezone.now()
    row.square_customer_id = raw.customer_id or row.square_customer_id
    row.invoice_number, row.timezone = facts.number[:191], raw.timezone[:64] or row.timezone
    row.location_id = raw.location_id[:64] or row.location_id
    if public_host(facts.public_url):
        row.public_url, row.public_url_at = facts.public_url[:500], timezone.now()
    if row.source == 'square_manual':
        row.title = facts.title[:255]
        for name, value in _hashes(raw).items():
            setattr(row, name, value)
    if not known:   # the old status and amounts stay
        alert_daily('billing_unknown_status', raw.status[:24], 'Square invoices: a new status word',
                    f'Square says {raw.status[:24]} for {row.ref}. The last known status is kept.')
        return False
    derived = derive(facts, stored_total_cents=row.total_cents)
    row.requests = [{'type': item['type'], 'due_date': item['due_date'], 'computed_cents': item['computed_cents'],
                     'completed_cents': item['completed_cents']} for item in facts.requests]
    row.status, row.is_open, row.payment_pending = derived.status, derived.is_open, derived.payment_pending
    row.total_cents, row.paid_gross_cents = derived.total_cents, derived.paid_gross_cents
    row.refunded_cents, row.refund_pending_cents = derived.refunded_cents, derived.refund_pending_cents
    row.paid_net_cents, row.balance_due_cents = derived.paid_net_cents, derived.balance_due_cents
    if derived.is_open or raw.status == 'DRAFT':
        row.closed_at = None
    else:
        row.closed_at = row.closed_at or facts.updated_at or timezone.now()
    return derived.mismatch


def _save(row: Invoice) -> None:
    """`billing_one_open_primary` is never allowed to lose money state: the second open one is an extra charge."""
    if row.source == 'dcmn' and row.is_open and not row.is_extra and row.account_id and Invoice.objects.filter(
            account=row.account_id, is_open=True, is_extra=False, source='dcmn', mode='live').exclude(
            pk=row.pk).exists():
        row.is_extra = True
    try:
        with transaction.atomic():
            row.save()
    except IntegrityError:
        row.is_extra = True
        row.save()
        _mismatch(row, 'second_open', 'billing_second_open',
                  f'{row.ref} is a second open invoice on its record. It is kept as an extra charge. Check the record.')


def _mismatch(row: Invoice, code: str, kind: str, text: str) -> None:
    audit.record('mismatch', invoice=row, data={
        'code': code, 'paid_gross_cents': row.paid_gross_cents, 'refunded_cents': row.refunded_cents}, **SYSTEM)
    transaction.on_commit(lambda: alert_ops(kind, row.ref, 'Square invoices: the amounts need a look', text))


def announce(invoice: Invoice) -> None:
    """The Notes of a sent invoice. Titles are keys, so a second call adds nothing."""
    notes.note(invoice, 'sent')
    if invoice.is_extra and invoice.extra_reason:
        notes.note(invoice, 'extra')


def announce_return(invoice: Invoice) -> None:
    """A Note for a send that came back when nobody looked any more (the panel polls for a minute)."""
    if invoice.stage == 'building' and invoice.confirmed_at and timezone.now() - invoice.confirmed_at > SEEN:
        notes.note(invoice, 'returned')


def _changed(invoice: Invoice, *, reason: str, status: str, refunded_cents: int) -> None:
    audit.record('status_changed', invoice=invoice, data={
        'reason': reason, 'from': status, 'to': invoice.status, 'square_status': invoice.square_status,
        'paid_cents': invoice.paid_net_cents, 'refunded_cents': invoice.refunded_cents,
        'balance_cents': invoice.balance_due_cents}, **SYSTEM)
    if invoice.account_id is None:
        return
    zoho_sync.mark_dirty([invoice.account])
    if invoice.status in NOTE_STATUSES and (invoice.status, invoice.refunded_cents) != (status, refunded_cents):
        notes.note(invoice, invoice.status)


def _emit_paid(invoice: Invoice) -> None:
    """A signal for the service engine; its rule is off by default."""
    quote = invoice.account.quote if invoice.account_id else None
    if quote is None or not flags.emit_signals():
        return
    signal, made = ServiceSignal.objects.get_or_create(
        dedupe_key=f'invoice_paid:qr:{quote.pk}:*',
        defaults={'kind': 'invoice_paid', 'source_kind': 'quote', 'source_key': f'qr:{quote.pk}',
                  'source_module': GAQL_MODULE, 'source_record_id': quote.zoho_record_id or '', 'quote': quote,
                  'service_key': '*', 'data': {'invoice': invoice.ref}})
    if not made:
        return
    try:
        crm_rules.evaluate(signal)
    except Exception:   # the payment is stored; a rule is not a reason to read it again
        logger.exception('billing_signal_failed signal=%s', signal.pk)


def deleted(square_invoice_id: str) -> Invoice | None:
    """Square does not know it any more: only a DRAFT can be deleted."""
    invoice = _invoices().select_related('account').filter(square_invoice_id=square_invoice_id).first()
    if invoice is None or not square_invoice_id:
        return None
    if invoice.source == 'dcmn':
        if invoice.stage in IN_FLIGHT_STAGES:
            _draft_gone(invoice)
        else:
            alert_daily('billing_invoice_gone', invoice.ref, f'Square invoices: {invoice.ref} is not in Square',
                        f'Square does not find {invoice.ref}, which was sent. Its last state is kept.')
            _invoices().filter(pk=invoice.pk).update(last_synced_at=timezone.now())
        invoice.refresh_from_db()
        return invoice
    if invoice.square_status != 'DELETED':
        _invoices().filter(pk=invoice.pk).update(
            square_status='DELETED', status='', is_open=False, payment_pending=False, balance_due_cents=0,
            closed_at=timezone.now(), last_synced_at=timezone.now())
        invoice.refresh_from_db()
        audit.record('status_changed', invoice=invoice, data={'to': 'DELETED'}, **SYSTEM)
        if invoice.account_id:
            zoho_sync.mark_dirty([invoice.account])
    return invoice


def _draft_gone(invoice: Invoice) -> None:
    """Our DRAFT was deleted: by our cleanup, or in the dashboard."""
    try:
        with transaction.atomic():
            if invoice.stage != 'cleanup':
                _invoices().filter(pk=invoice.pk, stage=invoice.stage).update(square_invoice_id='')
            states.return_to_draft(invoice, 'draft_changed')
            announce_return(invoice)
    except states.StageConflict:   # the send job was faster
        logger.info('billing_draft_gone_late ref=%s', invoice.ref)


# --- Whose invoice is it ----------------------------------------------------------------------------

def match_or_mirror(raw: SquareInvoice, client, *, order: SquareOrder | None = None) -> Invoice | None:
    """Our row of a Square invoice: by its id, its order id, or the metadata of its order (only our app writes it);
    else its mirror. None: a stray draft of ours, which is removed and stands for nothing."""
    invoice = _invoices().filter(square_invoice_id=raw.id).first()
    if invoice is not None:
        return invoice
    invoice = _invoices().filter(square_order_id=raw.order_id, source='dcmn').first() if raw.order_id else None
    if order is None and raw.order_id:
        order = client.get_order(raw.order_id)
    generation = None
    if invoice is None and order is not None:
        invoice = _of_metadata(order)
        generation = order.metadata.get('dcmn_generation')
    if invoice is None:
        return _mirror(raw, order)
    if generation is None:
        generation = str(invoice.generation)   # found by its own order id
    return _give_ids(invoice, raw, str(generation)) or _stray(invoice, raw, str(generation), client)


def _of_metadata(order: SquareOrder) -> Invoice | None:
    try:
        public_id = uuid.UUID(order.metadata.get('dcmn_invoice') or '')
    except ValueError:
        return None
    return _invoices().filter(public_id=public_id, source='dcmn').first()


def _give_ids(invoice: Invoice, raw: SquareInvoice, generation: str) -> Invoice | None:
    """A webhook that came before the answer of CreateInvoice, or an answer that was lost."""
    with transaction.atomic():
        row = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if row.stage not in IN_FLIGHT_STAGES or str(row.generation) != generation or row.square_invoice_id:
            return row if row.square_invoice_id == raw.id else None
        row.square_invoice_id = raw.id
        row.square_order_id = row.square_order_id or raw.order_id
        row.save(update_fields=['square_invoice_id', 'square_order_id', 'updated_at'])
    return row


def _stray(invoice: Invoice, raw: SquareInvoice, generation: str, client) -> Invoice | None:
    """A Square invoice of ours that our row does not wait for."""
    data = {'square_invoice_id': raw.id, 'square_status': raw.status, 'generation': generation,
            'stage': invoice.stage}
    if raw.status == 'DRAFT':
        # purpose read (scan, dry run): it asks nobody for money, a later read in live mode removes it.
        if getattr(client, 'purpose', '') != 'write':
            return None
        try:
            client.delete_invoice(raw.id, version=raw.version)
        except SquareConflict:
            return None
        audit.record('mismatch', invoice=invoice, data={'code': 'stray_deleted', **data}, **SYSTEM)
        _alert_stray(invoice, 'a draft of an earlier try was found in Square and removed')
        return None
    with transaction.atomic():
        row = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if not row.square_invoice_id and str(row.generation) == generation:
            Invoice.objects.filter(pk=row.pk).update(square_invoice_id=raw.id, square_order_id=raw.order_id)
            states.promote(row, reason='stray')
        else:
            row = _second_row(row, raw)
        audit.record('mismatch', invoice=row, data={'code': 'stray_sent', **data}, **SYSTEM)
    _alert_stray(row, f'{raw.status} in Square, {invoice.ref} was {invoice.stage} here. It counts on its record')
    return row


def _second_row(invoice: Invoice, raw: SquareInvoice) -> Invoice:
    """The same client and record, another real invoice."""
    return Invoice.objects.create(
        environment=invoice.environment, source='dcmn', stage='published', account=invoice.account,
        origin_account=invoice.origin_account, owner=invoice.owner, party_key=invoice.party_key,
        zoho_contact_id=invoice.zoho_contact_id, email_hash=invoice.email_hash, phone_hash=invoice.phone_hash,
        square_invoice_id=raw.id, square_order_id=raw.order_id, square_customer_id=raw.customer_id,
        title=raw.title[:255], is_extra=True, published_at=moment_of(raw.updated_at) or timezone.now(),
        pii_purged_at=timezone.now())


def _alert_stray(invoice: Invoice, text: str) -> None:
    alert_ops('billing_stray_invoice', invoice.ref, f'Square invoices: a stray invoice of {invoice.ref}',
              f'{invoice.ref}: {text}. Check it in the admin.')


def _mirror(raw: SquareInvoice, order: SquareOrder | None) -> Invoice:
    """The mirror of an invoice made by hand: hashes of the client only. Its exact money comes with a full sync."""
    link = SquareCustomerLink.objects.filter(
        environment=flags.environment(), square_customer_id=raw.customer_id).order_by('-is_primary', 'pk').first() \
        if raw.customer_id else None
    row = Invoice(
        environment=flags.environment(), source='square_manual', stage='imported', square_invoice_id=raw.id,
        square_order_id=raw.order_id, party_key=link.party_key if link else '',
        zoho_contact_id=link.zoho_contact_id if link else '')
    facts = SquareFacts(
        square_status=raw.status, version=raw.version, started_at=timezone.now(), total_cents=0,
        requests=tuple(asdict(item) for item in raw.requests), payments=(), refunds=(), number=raw.number,
        public_url=raw.public_url, title=raw.title, created_at=moment_of(raw.created_at),
        updated_at=moment_of(raw.updated_at))
    _take(row, facts, raw)
    row.snapshot_started_at = row.last_synced_at = None   # no payment was read yet
    row.published_at = row.square_created_at if raw.status != 'DRAFT' else None
    if order is not None and not _purged(row):
        row.line_names = [line.name[:255] for line in order.lines[:3] if line.name]
    try:
        with transaction.atomic():
            row.save()
    except IntegrityError:   # another worker was first
        return _invoices().filter(square_invoice_id=raw.id).first() or _invoices().get(square_order_id=raw.order_id)
    return row


def _purged(row: Invoice) -> bool:
    """Closed so long ago that nothing about the client is stored (§2.1 retention)."""
    return row.pii_purged_at is not None or (
        row.closed_at is not None and timezone.now() - row.closed_at > timedelta(days=PII_DAYS))


def _hashes(raw: SquareInvoice) -> dict:
    who = drafts.normalise(RecipientInput('', raw.recipient_email, raw.recipient_phone))
    return {'email_hash': who.email_hash, 'phone_hash': who.phone_hash}


def absorb(raws: list[SquareInvoice], client) -> None:
    """The result of a search: unknown invoices get a row, changed ones are read again."""
    raws = list({raw.id: raw for raw in raws}.values())
    known = {row.square_invoice_id: row for row in _invoices().filter(square_invoice_id__in=[raw.id for raw in raws])}
    unknown = [raw for raw in raws if raw.id not in known]
    orders = {order.id: order for order in client.batch_orders([raw.order_id for raw in unknown if raw.order_id])} \
        if unknown else {}
    for raw in raws:
        row = known.get(raw.id) or match_or_mirror(raw, client, order=orders.get(raw.order_id))
        if row is None or (row.source == 'dcmn' and raw.status == 'DRAFT'):
            continue
        if (row.square_version, row.square_status) != (raw.version, raw.status):
            sync_invoice(raw.id, reason='search', client=client)


# --- Helpers ----------------------------------------------------------------------------------------

def public_host(url: str) -> bool:
    """A payment page of Square: https and one of its own hosts."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').lower()
    except ValueError:
        return False
    return parts.scheme == 'https' and any(
        host == name or host.endswith(f'.{name}') for name in ('squareup.com', 'squareupsandbox.com'))


def moment_of(value: str) -> datetime | None:
    try:
        return parse_datetime(value) if value else None
    except ValueError:
        return None


def alert_daily(kind: str, alert_key: str, subject: str, body: str) -> None:
    if cache.add(f'billing:alert:{kind}:{alert_key}', 1, ALERT_EVERY_S):
        alert_ops(kind, alert_key, subject, body)

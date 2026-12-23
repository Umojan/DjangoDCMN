"""Webhook inbox (DESIGN §4.1, §4.2). An event only says "look again": Square is always read."""

import json
import logging
import re
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from crm.alerts import alert_ops

from . import customers, flags, notes, sync
from .models import Invoice, SquareEvent
from .square import signature
from .square.types import SquareCircuitOpen, SquareError, SquarePermanent

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = 'x-square-hmacsha256-signature'
BAD_SIGNATURES_HOUR = 10
BAD_KEY = 'billing:webhook:bad:{hour}'
ID_RE = re.compile(r'[A-Za-z0-9_:.-]{1,191}')
TYPE_RE = re.compile(r'[a-z0-9_.]{1,64}')
MERGE_MAX = 50

LEASE_S = 120
RETRY_S = (30, 120, 600, 1800, 3600)
RETRY_LATER_S = 4 * 3600
GIVE_UP = timedelta(days=3)
CHARGE_FAILED = 'Automatic charge failed'   # the title of the Note
INVOICE_EVENTS = frozenset({
    'invoice.created', 'invoice.published', 'invoice.updated', 'invoice.payment_made',
    'invoice.scheduled_charge_failed', 'invoice.canceled', 'invoice.refunded', 'invoice.deleted'})
REFUND_EVENTS = frozenset({'refund.created', 'refund.updated'})
CUSTOMER_EVENTS = frozenset({'customer.created', 'customer.deleted'})
BOOKING_EVENTS = frozenset({'booking.created', 'booking.updated'})


# --- Storing ----------------------------------------------------------------------------------------

def store(headers: Mapping[str, str], body: bytes) -> tuple[SquareEvent | None, int]:
    """(a new row or None, HTTP status). The body is never stored."""
    key, url = flags.webhook_key(), flags.webhook_url()
    if not key or not url:
        return None, 503
    given = {name.lower(): value for name, value in headers.items()}
    if not signature.verify(key, url, body, given.get(SIGNATURE_HEADER, '')):
        _count_bad_signature()
        return None, 403
    data = _parse(body)
    if data is None:
        alert_ops('square_webhook_shape', 'shape', 'Square webhook: a signed body that we do not understand',
                  'A webhook with a good signature has no event_id or type. Check the subscription and its version.')
        return None, 400
    return _insert(data, given), 200


def _count_bad_signature() -> None:
    key = BAD_KEY.format(hour=int(time.time() // 3600))
    count = 1 if cache.add(key, 1, 3660) else cache.incr(key)
    if count > BAD_SIGNATURES_HOUR:
        alert_ops('square_webhook_signature', 'signature', 'Square webhook: bad signatures',
                  f'{count} requests with a bad signature in this hour. Check SQUARE_WEBHOOK_URL and '
                  'SQUARE_WEBHOOK_SIGNATURE_KEY, and that only one subscription uses the URL.')


def _parse(body: bytes) -> dict | None:
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict) or not TYPE_RE.fullmatch(str(data.get('type') or '')):
        return None
    return data if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', str(data.get('event_id') or '')) else None


def _insert(data: dict, headers: dict[str, str]) -> SquareEvent | None:
    payload = _dict(data.get('data'))
    environment = flags.environment()
    said = headers.get('square-environment', '').strip().lower()
    foreign = bool(said) and said != environment
    if foreign:
        sync.alert_daily('square_webhook_environment', said[:20], 'Square webhook of another environment',
                         f'An event says {said[:20]}, we are {environment or "not set"}. It is ignored.')
    values = {
        'environment': environment, 'event_type': data['type'], 'location_id': _id(data.get('location_id'))[:64],
        'object_type': str(payload.get('type') or '')[:64], 'object_id': _id(payload.get('id')),
        'refs': _refs(payload), 'event_created_at': _time(data.get('created_at')),
        'retry_number': _number(headers.get('square-retry-number')), 'state': 'ignored' if foreign else 'new'}
    try:
        with transaction.atomic():
            event, created = SquareEvent.objects.get_or_create(event_id=data['event_id'], defaults=values)
    except IntegrityError:   # a parallel delivery
        return None
    return event if created and not foreign else None


def _refs(payload: dict) -> dict[str, Any]:
    """Ids only, by an allow-list."""
    container = _dict(payload.get('object'))
    item = _dict(container.get(str(payload.get('type') or '')))
    merge = _dict(_dict(container.get('event_context')).get('merge'))
    recipient = _dict(item.get('primary_recipient'))
    sources = merge.get('from_customer_ids')
    refs = {'order_id': _id(item.get('order_id')), 'payment_id': _id(item.get('payment_id')),
            'customer_id': _id(item.get('customer_id')) or _id(recipient.get('customer_id')),
            'merge_from': [_id(value) for value in sources[:MERGE_MAX]] if isinstance(sources, list) else [],
            'merge_to': _id(merge.get('to_customer_id')),
            'booking_id': _id(item.get('id')) if payload.get('type') == 'booking' else ''}
    refs['merge_from'] = [value for value in refs['merge_from'] if value]
    return {name: value for name, value in refs.items() if value}


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _id(value) -> str:
    return value if isinstance(value, str) and ID_RE.fullmatch(value) else ''


def _number(value) -> int | None:
    return int(value) if isinstance(value, str) and re.fullmatch(r'[0-9]{1,4}', value) else None


def _time(value) -> datetime | None:
    try:
        moment = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return moment if moment and moment.tzinfo else None


# --- Applying ---------------------------------------------------------------------------------------

def apply(event: SquareEvent) -> str:
    """'done', 'ignored', 'retry' or 'dead' ('busy': another worker has it). A done or dead event can be replayed."""
    now = timezone.now()
    free = Q(lease_until__isnull=True) | Q(lease_until__lte=now)
    if not SquareEvent.objects.filter(free, pk=event.pk).update(
            state='working', lease_until=now + timedelta(seconds=LEASE_S)):
        return 'busy'
    event.refresh_from_db()
    try:
        state, code = ('ignored', 'environment') if event.environment != flags.environment() else (_dispatch(event), '')
    except SquareCircuitOpen as exc:   # no call was made
        return _finish(event, 'retry', exc.code, next_at=now + timedelta(seconds=RETRY_S[0]))
    except SquareError as exc:
        return _retry(event, exc.code or type(exc).__name__)
    except Exception as exc:
        logger.exception('billing_event_failed event=%s', event.pk)
        return _retry(event, type(exc).__name__)
    return _finish(event, state, code, finished_at=timezone.now(), attempts=event.attempts + 1)


def _retry(event: SquareEvent, code: str) -> str:
    attempts, now = event.attempts + 1, timezone.now()
    # A replay starts again; its first tries do not depend on the age of the event.
    if now - event.received_at > GIVE_UP and attempts > len(RETRY_S):
        alert_ops('billing_event_dead', event.event_type, 'Square invoices: an event could not be applied',
                  f'{event.event_type} {event.object_id}: {code} after {attempts} tries. The nightly sweep reads the '
                  f'invoice again. Replay: manage.py billing_replay --event {event.event_id}')
        return _finish(event, 'dead', code, finished_at=now, attempts=attempts)
    delay = RETRY_S[attempts - 1] if attempts <= len(RETRY_S) else RETRY_LATER_S
    return _finish(event, 'retry', code, next_at=now + timedelta(seconds=delay), attempts=attempts)


def _finish(event: SquareEvent, state: str, code: str, **values) -> str:
    SquareEvent.objects.filter(pk=event.pk).update(state=state, error_code=code[:60], lease_until=None, **values)
    event.refresh_from_db()
    return state


def _dispatch(event: SquareEvent) -> str:
    if event.event_type in INVOICE_EVENTS and event.object_id:
        invoice = sync.sync_invoice(event.object_id, reason=event.event_type)
        if event.event_type == 'invoice.scheduled_charge_failed' and invoice is not None:
            notes.note(invoice, CHARGE_FAILED)
        return 'done'
    if event.event_type in REFUND_EVENTS:
        return _refund(event)
    if event.event_type in CUSTOMER_EVENTS:
        return _customer(event)
    if event.event_type in BOOKING_EVENTS:
        from booking import engine   # it imports billing

        booking_id = event.refs.get('booking_id') or event.object_id
        return 'done' if booking_id and engine.sync(booking_id) is not None else 'ignored'
    return 'ignored'


def _refund(event: SquareEvent) -> str:
    """`order_id` of a refund is its return order (N9): the payment is the way to the invoice."""
    client = sync.reader()
    order_ids: list[str] = []
    if event.refs.get('payment_id'):
        try:
            order_ids.append(client.get_payment(event.refs['payment_id']).order_id)
        except SquarePermanent as exc:
            if exc.http_status != 404:
                raise
    invoice = _by_order(order_ids)
    if invoice is None and event.refs.get('order_id'):
        order = client.get_order(event.refs['order_id'])
        invoice = _by_order(list(order.source_order_ids)) if order is not None else None
    if invoice is None:   # a sale that is no invoice
        return 'ignored'
    sync.sync_invoice(invoice.square_invoice_id, reason=event.event_type, client=client)
    return 'done'


def _by_order(order_ids: list[str]) -> Invoice | None:
    return Invoice.objects.filter(
        environment=flags.environment(), square_order_id__in=[order_id for order_id in order_ids if order_id],
    ).exclude(square_invoice_id='').first()


def _customer(event: SquareEvent) -> str:
    if event.refs.get('merge_from') and event.refs.get('merge_to'):
        customers.apply_merge(event.refs['merge_from'], event.refs['merge_to'])
        return 'done'
    if event.event_type == 'customer.deleted' and event.object_id:
        customers.mark_deleted(event.object_id)
        return 'done'
    return 'ignored'

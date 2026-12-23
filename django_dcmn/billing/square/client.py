"""Typed Square calls, retries, circuit and purposes (DESIGN §3.2 to §3.4).

A call that the purpose or the mode does not allow raises WriteBlocked before any HTTP. Reads are tried again
here; writes never are, the step runner repeats them with the same key.
"""

import hashlib
import json as jsonlib
import logging
import random
import re
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timezone
from typing import Literal

from django.core.cache import cache
from django.utils.dateparse import parse_datetime

from crm.alerts import alert_ops

from .. import flags
from . import transport as http
from .types import (Availability, Location, SquareAuth, SquareBooking, SquareCircuitOpen, SquareCustomer,
                    SquareInvoice, SquareOrder, SquarePayment, SquarePermanent, SquareRefund, SquareService,
                    SquareTransient, SquareUnknown, TeamMember, TeamProfile, WriteBlocked)

logger = logging.getLogger(__name__)

Purpose = Literal['read', 'write', 'ops']

READS = frozenset({'token_status', 'list_locations', 'search_customers', 'get_customer', 'calculate_order',
                   'get_order', 'batch_orders', 'search_orders', 'get_invoice', 'search_invoices', 'get_payment',
                   'get_refund', 'list_refunds', 'booking_profile', 'list_services', 'list_team_profiles',
                   'get_team_member', 'search_availability', 'get_booking', 'list_bookings'})
WRITES = frozenset({'create_customer', 'update_customer', 'create_order', 'cancel_order', 'create_invoice',
                    'publish_invoice', 'cancel_invoice', 'delete_invoice', 'create_booking', 'update_booking',
                    'cancel_booking'})
OPS = frozenset({'list_subscriptions', 'create_subscription', 'update_subscription', 'test_subscription'})
SAFE_TO_REPEAT = READS | {'list_subscriptions'}
ALLOWED = {'read': READS, 'write': READS | WRITES, 'ops': READS | OPS}
MODES = {'read': ('dry_run', 'live'), 'write': ('live',), 'ops': ('off', 'dry_run', 'live')}

RETRY_WAITS_S = (0.5, 1.5)
RETRY_AFTER_MAX_S = 2.0

CIRCUIT_KEY = 'billing:square:circuit'
CIRCUIT_FAILURES_KEY = 'billing:square:circuit:failures'
CIRCUIT_THRESHOLD = 5
CIRCUIT_WINDOW_S = 120
CIRCUIT_OPEN_S = 60
AUTH_FAILED_KEY = 'billing:square:auth_failed'
AUTH_FAILED_S = 600

MAX_PAGES = 50
PAGE = {'customers': 100, 'orders': 500, 'invoices': 200, 'services': 100, 'team': 100, 'bookings': 100}
BATCH = 100
_ID_RE = re.compile(r'[A-Za-z0-9_:-]{1,255}')


# --- Idempotency (§3.3) ---------------------------------------------------------------------------

def key(invoice, step: str) -> str:
    """36 characters, the same for every try of `step` in this generation. CreateCustomer has its own key."""
    return str(uuid.uuid5(invoice.public_id, f'{invoice.environment}:{step}:{invoice.generation}'))


def body_hash(body: dict) -> str:
    """Stored with the key; another hash for the same key raises BodyChanged in the step runner."""
    return hashlib.sha256(jsonlib.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


# --- Circuit --------------------------------------------------------------------------------------

def circuit_is_open() -> bool:
    """Loops check it before each item."""
    open_until = cache.get(CIRCUIT_KEY)
    return bool(open_until) and time.time() < open_until


def _record_failure() -> None:
    now = time.time()
    recent = [t for t in (cache.get(CIRCUIT_FAILURES_KEY) or []) if now - t < CIRCUIT_WINDOW_S] + [now]
    if len(recent) >= CIRCUIT_THRESHOLD:
        cache.set(CIRCUIT_KEY, now + CIRCUIT_OPEN_S, CIRCUIT_OPEN_S)
        cache.delete(CIRCUIT_FAILURES_KEY)
        logger.warning('square_circuit_open failures=%s open_s=%s', len(recent), CIRCUIT_OPEN_S)
    else:
        cache.set(CIRCUIT_FAILURES_KEY, recent, CIRCUIT_WINDOW_S)


# --- Client ---------------------------------------------------------------------------------------

def client(purpose: Purpose, *, tries: int = 3, timeout: http.Timeout | None = None) -> 'SquareClient':
    """`tries=1` in a web request; `timeout` only for the public link (transport.LINK_TIMEOUT)."""
    return SquareClient(purpose, tries=tries, timeout=timeout)


def paginate(call: Callable[[str], dict], item_key: str) -> list[dict]:
    """Every item of `call(cursor)`, or an error: a partial list is never returned as complete."""
    items, cursor = [], ''
    for _ in range(MAX_PAGES):
        body = call(cursor)
        items += _items(body, item_key)
        cursor = body.get('cursor') or ''
        if not cursor:
            return items
    raise SquareTransient('too_many_pages')


class SquareClient:
    def __init__(self, purpose: Purpose, *, tries: int = 3, timeout: http.Timeout | None = None):
        self.purpose = purpose
        self.tries = tries
        self.timeout = timeout
        self.square_version = ''   # Square-Version of the last answer, for square_check

    # Calls

    def _check(self, op: str) -> None:
        if op not in ALLOWED[self.purpose]:
            raise WriteBlocked('purpose', op=op)
        if not http.configured():
            raise WriteBlocked('not_configured', op=op)
        if flags.effective_mode() not in MODES[self.purpose]:
            raise WriteBlocked('mode', op=op)
        if circuit_is_open():
            raise SquareCircuitOpen('CIRCUIT_OPEN', op=op)
        if self.purpose != 'ops' and cache.get(AUTH_FAILED_KEY):   # square_check must see a repaired token at once
            raise SquareAuth('AUTH_FAILED', op=op, http_status=401)

    def _call(self, op: str, method: str, path: str, *, json: dict | None = None, params: dict | None = None) -> dict:
        is_read = op in SAFE_TO_REPEAT
        tries = self.tries if is_read else 1
        timeout = self.timeout or (http.READ_TIMEOUT if is_read else http.WRITE_TIMEOUT)
        attempt = 0
        while True:
            self._check(op)
            transport = http.get_transport()
            try:
                body = transport.request(op, method, path, json=json, params=params, timeout=timeout)
            except SquareTransient as exc:
                _record_failure()
                attempt += 1
                wait = _retry_wait(exc, attempt)
                if attempt >= tries or wait is None:
                    raise
                transport.sleep(wait)
            except SquareAuth:
                cache.set(AUTH_FAILED_KEY, 1, AUTH_FAILED_S)
                alert_ops('square_auth', 'square', 'Square refused our access token',
                          'Square answered 401. Invoices can not be sent or read. Run manage.py square_check.')
                raise
            except SquarePermanent as exc:
                if exc.http_status == 410:
                    alert_ops('square_version_retired', op, 'Square retired an endpoint that we use',
                              f'{op} answered 410 for Square-Version {http.SQUARE_VERSION}.')
                raise
            else:
                self.square_version = transport.square_version
                if self.purpose == 'ops':
                    cache.delete(AUTH_FAILED_KEY)
                return body

    def _find(self, op: str, path: str, item_key: str, kind):
        """None only for Square's own NOT_FOUND: a 404 of a proxy is not a deleted object."""
        try:
            return _parse(kind, op, self._call(op, 'GET', path), item_key)
        except SquarePermanent as exc:
            if exc.http_status == 404 and exc.code == 'NOT_FOUND':
                return None
            raise

    def _search(self, op: str, path: str, item_key: str, kind, body: dict) -> list:
        def page(cursor: str) -> dict:
            return self._call(op, 'POST', path, json=body | ({'cursor': cursor} if cursor else {}))

        return _parse_all(kind, op, paginate(page, item_key))

    # Account

    def token_status(self) -> dict:
        return self._call('token_status', 'POST', '/oauth2/token/status')

    def list_locations(self) -> list[Location]:
        body = self._call('list_locations', 'GET', '/v2/locations')
        return _parse_all(Location, 'list_locations', _items(body, 'locations'))

    # Customers

    def search_customers(self, *, reference_id=None, email=None, phone=None) -> list[SquareCustomer]:
        """All pages. Exact filters, joined with AND."""
        given = {'reference_id': reference_id, 'email_address': email, 'phone_number': phone}
        filters = {name: {'exact': value} for name, value in given.items() if value}
        if not filters:   # Square would answer with every client
            raise ValueError('search_customers needs a filter')
        return self._search('search_customers', '/v2/customers/search', 'customers', SquareCustomer,
                            {'query': {'filter': filters}, 'limit': PAGE['customers']})

    def get_customer(self, customer_id: str) -> SquareCustomer | None:
        return self._find('get_customer', f'/v2/customers/{_id(customer_id)}', 'customer', SquareCustomer)

    def create_customer(self, body: dict) -> SquareCustomer:   # key inside the body
        answer = self._call('create_customer', 'POST', '/v2/customers', json=body)
        return _parse(SquareCustomer, 'create_customer', answer, 'customer')

    def update_customer(self, customer_id: str, body: dict) -> SquareCustomer:   # version inside
        answer = self._call('update_customer', 'PUT', f'/v2/customers/{_id(customer_id)}', json=body)
        return _parse(SquareCustomer, 'update_customer', answer, 'customer')

    # Orders

    def calculate_order(self, order: dict) -> SquareOrder:
        answer = self._call('calculate_order', 'POST', '/v2/orders/calculate', json={'order': order})
        return _parse(SquareOrder, 'calculate_order', answer, 'order', needs_id=False)

    def create_order(self, body: dict) -> SquareOrder:
        return _parse(SquareOrder, 'create_order', self._call('create_order', 'POST', '/v2/orders', json=body), 'order')

    def get_order(self, order_id: str) -> SquareOrder | None:
        return self._find('get_order', f'/v2/orders/{_id(order_id)}', 'order', SquareOrder)

    def batch_orders(self, order_ids: Sequence[str]) -> list[SquareOrder]:
        """Unknown ids are left out by Square."""
        ids, found = list(dict.fromkeys(order_ids)), []
        for start in range(0, len(ids), BATCH):
            body = self._call('batch_orders', 'POST', '/v2/orders/batch-retrieve',
                              json={'order_ids': ids[start:start + BATCH]})
            found += _parse_all(SquareOrder, 'batch_orders', _items(body, 'orders'))
        return found

    def search_orders(self, *, customer_id: str, location_id: str) -> list[SquareOrder]:
        return self._search('search_orders', '/v2/orders/search', 'orders', SquareOrder, {
            'location_ids': [location_id], 'limit': PAGE['orders'],
            'query': {'filter': {'customer_filter': {'customer_ids': [customer_id]}}}})

    def cancel_order(self, order_id: str, *, version: int, location_id: str, key: str) -> None:
        self._call('cancel_order', 'PUT', f'/v2/orders/{_id(order_id)}', json={
            'idempotency_key': key, 'order': {'location_id': location_id, 'version': version, 'state': 'CANCELED'}})

    # Invoices

    def create_invoice(self, body: dict) -> SquareInvoice:
        answer = self._call('create_invoice', 'POST', '/v2/invoices', json=body)
        return _parse(SquareInvoice, 'create_invoice', answer, 'invoice')

    def get_invoice(self, invoice_id: str) -> SquareInvoice | None:
        return self._find('get_invoice', f'/v2/invoices/{_id(invoice_id)}', 'invoice', SquareInvoice)

    def publish_invoice(self, invoice_id: str, *, version: int, key: str) -> SquareInvoice:
        answer = self._call('publish_invoice', 'POST', f'/v2/invoices/{_id(invoice_id)}/publish',
                            json={'version': version, 'idempotency_key': key})
        return _parse(SquareInvoice, 'publish_invoice', answer, 'invoice')

    def cancel_invoice(self, invoice_id: str, *, version: int) -> SquareInvoice:
        answer = self._call('cancel_invoice', 'POST', f'/v2/invoices/{_id(invoice_id)}/cancel',
                            json={'version': version})
        return _parse(SquareInvoice, 'cancel_invoice', answer, 'invoice')

    def delete_invoice(self, invoice_id: str, *, version: int) -> None:
        self._call('delete_invoice', 'DELETE', f'/v2/invoices/{_id(invoice_id)}', params={'version': version})

    def search_invoices(self, *, location_id: str, customer_id: str | None = None, limit: int | None = None,
                        stop_before: datetime | None = None, cursor: str = '') -> tuple[list[SquareInvoice], str]:
        """Newest first, as (invoices, next cursor).

        Without `limit`: every page, and the cursor is ''. With `limit`: one page of that size and the cursor of
        the next one. `stop_before` ends the list at the first invoice that did not change since then. The
        publish date, by which Square sorts, is not in the object, and `updated_at` is never before it; only a
        SCHEDULED invoice is sorted by a date in the future.
        """
        filters = {'location_ids': [location_id]} | ({'customer_ids': [customer_id]} if customer_id else {})
        body = {'query': {'filter': filters, 'sort': {'field': 'INVOICE_SORT_DATE', 'order': 'DESC'}},
                'limit': limit or PAGE['invoices']}
        found: list[SquareInvoice] = []
        for _ in range(1 if limit else MAX_PAGES):
            answer = self._call('search_invoices', 'POST', '/v2/invoices/search',
                                json=body | ({'cursor': cursor} if cursor else {}))
            page = _parse_all(SquareInvoice, 'search_invoices', _items(answer, 'invoices'))
            fresh = list(_until(page, stop_before))
            found += fresh
            cursor = '' if len(fresh) < len(page) else answer.get('cursor') or ''
            if not cursor or limit:
                return found, cursor
        raise SquareTransient('too_many_pages', op='search_invoices')

    # Payments

    def get_payment(self, payment_id: str) -> SquarePayment:
        answer = self._call('get_payment', 'GET', f'/v2/payments/{_id(payment_id)}')
        return _parse(SquarePayment, 'get_payment', answer, 'payment')

    def get_refund(self, refund_id: str) -> SquareRefund:
        answer = self._call('get_refund', 'GET', f'/v2/refunds/{_id(refund_id)}')
        return _parse(SquareRefund, 'get_refund', answer, 'refund')

    def list_refunds(self, *, location_id: str, limit: int) -> list[SquareRefund]:
        """The newest `limit` ones, at most 100."""
        body = self._call('list_refunds', 'GET', '/v2/refunds',
                          params={'location_id': location_id, 'limit': limit, 'sort_order': 'DESC'})
        return _parse_all(SquareRefund, 'list_refunds', _items(body, 'refunds'))

    # Appointments (app `booking`)

    def booking_profile(self) -> dict:
        """`support_seller_level_writes`: the plan of the account lets an app book."""
        return _object('booking_profile', self._call('booking_profile', 'GET', '/v2/bookings/business-booking-profile'),
                       'business_booking_profile')

    def list_services(self) -> list[SquareService]:
        def page(cursor: str) -> dict:
            return self._call('list_services', 'POST', '/v2/catalog/search-catalog-items', json={
                'product_types': ['APPOINTMENTS_SERVICE'], 'limit': PAGE['services']}
                | ({'cursor': cursor} if cursor else {}))

        try:
            return [service for item in paginate(page, 'items') for service in SquareService.parse_item(item)]
        except (AttributeError, TypeError, ValueError):
            raise SquareUnknown('bad_body', op='list_services') from None

    def list_team_profiles(self) -> list[TeamProfile]:
        def page(cursor: str) -> dict:
            return self._call('list_team_profiles', 'GET', '/v2/bookings/team-member-booking-profiles',
                              params={'limit': PAGE['team']} | ({'cursor': cursor} if cursor else {}))

        return _parse_all(TeamProfile, 'list_team_profiles', paginate(page, 'team_member_booking_profiles'))

    def get_team_member(self, team_id: str) -> TeamMember | None:
        return self._find('get_team_member', f'/v2/team-members/{_id(team_id)}', 'team_member', TeamMember)

    def search_availability(self, *, service_id: str, location_id: str, start: datetime, end: datetime,
                            team_id: str = '') -> list[Availability]:
        """One free person per time; with `team_id` the times of that person. The range is 1 to 31 days."""
        segment = {'service_variation_id': service_id}
        if team_id:
            segment['team_member_id_filter'] = {'any': [team_id]}
        body = self._call('search_availability', 'POST', '/v2/bookings/availability/search', json={'query': {'filter': {
            'start_at_range': {'start_at': _utc(start), 'end_at': _utc(end)}, 'location_id': location_id,
            'segment_filters': [segment]}}})
        return _parse_all(Availability, 'search_availability', _items(body, 'availabilities'))

    def search_around(self, booking_id: str, *, start: datetime, end: datetime) -> list[Availability]:
        """Free times for the same appointment, as if it was not in the calendar."""
        body = self._call('search_availability', 'POST', '/v2/bookings/availability/search', json={'query': {'filter': {
            'start_at_range': {'start_at': _utc(start), 'end_at': _utc(end)}, 'booking_id': booking_id}}})
        return _parse_all(Availability, 'search_availability', _items(body, 'availabilities'))

    def get_booking(self, booking_id: str) -> SquareBooking | None:
        return self._find('get_booking', f'/v2/bookings/{_id(booking_id)}', 'booking', SquareBooking)

    def list_bookings(self, *, start: datetime, end: datetime, team_id: str = '', customer_id: str = ''
                      ) -> list[SquareBooking]:
        """Those that start in the range, at most 31 days, also the canceled ones."""
        given = {'team_member_id': team_id, 'customer_id': customer_id, 'start_at_min': _utc(start),
                 'start_at_max': _utc(end), 'limit': PAGE['bookings']}
        filters = {name: value for name, value in given.items() if value}

        def page(cursor: str) -> dict:
            return self._call('list_bookings', 'GET', '/v2/bookings', params=filters | (
                {'cursor': cursor} if cursor else {}))

        return _parse_all(SquareBooking, 'list_bookings', paginate(page, 'bookings'))

    def create_booking(self, body: dict) -> SquareBooking:   # key inside the body
        return _parse(SquareBooking, 'create_booking', self._call(
            'create_booking', 'POST', '/v2/bookings', json=body), 'booking')

    def update_booking(self, booking_id: str, body: dict) -> SquareBooking:   # version inside
        return _parse(SquareBooking, 'update_booking', self._call(
            'update_booking', 'PUT', f'/v2/bookings/{_id(booking_id)}', json=body), 'booking')

    def cancel_booking(self, booking_id: str, *, version: int, key: str) -> SquareBooking:
        return _parse(SquareBooking, 'cancel_booking', self._call(
            'cancel_booking', 'POST', f'/v2/bookings/{_id(booking_id)}/cancel',
            json={'idempotency_key': key, 'booking_version': version}), 'booking')

    # Webhook subscriptions

    def list_subscriptions(self) -> list[dict]:   # ops; signature_key removed
        def page(cursor: str) -> dict:
            params = {'include_disabled': 'true'} | ({'cursor': cursor} if cursor else {})
            return self._call('list_subscriptions', 'GET', '/v2/webhooks/subscriptions', params=params)

        return [_no_key(item) for item in paginate(page, 'subscriptions')]

    def create_subscription(self, body: dict) -> dict:   # ops
        return _no_key(_object('create_subscription', self._call(
            'create_subscription', 'POST', '/v2/webhooks/subscriptions', json=body), 'subscription'))

    def update_subscription(self, subscription_id: str, body: dict) -> dict:   # ops
        return _no_key(_object('update_subscription', self._call(
            'update_subscription', 'PUT', f'/v2/webhooks/subscriptions/{_id(subscription_id)}', json=body),
            'subscription'))

    def test_subscription(self, subscription_id: str, event_type: str) -> dict:
        answer = self._call('test_subscription', 'POST', f'/v2/webhooks/subscriptions/{_id(subscription_id)}/test',
                            json={'event_type': event_type})
        # Production sends the fields bare; the API reference shows them inside subscription_test_result.
        return answer if 'status_code' in answer else _object('test_subscription', answer, 'subscription_test_result')


def _retry_wait(exc: SquareTransient, attempt: int) -> float | None:
    """Seconds before the next try of a read; None when Square asks for more time than a read may wait."""
    if exc.retry_after is not None:
        return exc.retry_after if exc.retry_after <= RETRY_AFTER_MAX_S else None
    return RETRY_WAITS_S[min(attempt, len(RETRY_WAITS_S)) - 1] * random.uniform(0.8, 1.2)


def _until(page: Iterable[SquareInvoice], stop_before: datetime | None):
    for invoice in page:
        changed = parse_datetime(invoice.updated_at) if stop_before and invoice.status != 'SCHEDULED' else None
        if changed and changed < stop_before:
            return
        yield invoice


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _id(value: str) -> str:
    """An id of Square inside a path: an empty or odd one would be another endpoint."""
    if not _ID_RE.fullmatch(value or ''):
        raise SquarePermanent('BAD_ID')
    return value


def _items(body: dict, item_key: str) -> list[dict]:
    items = body.get(item_key) or []
    if not isinstance(items, list):
        raise SquareTransient('bad_body')
    return items


def _object(op: str, body: dict, item_key: str) -> dict:
    value = body.get(item_key)
    if not isinstance(value, dict):
        raise SquareUnknown('bad_body', op=op)
    return value


def _parse(kind, op: str, body: dict, item_key: str, *, needs_id: bool = True):
    parsed = _parse_all(kind, op, [_object(op, body, item_key)])[0]
    if needs_id and not parsed.id:
        raise SquareUnknown('bad_body', op=op)
    return parsed


def _parse_all(kind, op: str, items: list) -> list:
    try:
        return [kind.parse(item) for item in items]
    except (AttributeError, TypeError, ValueError):
        raise SquareUnknown('bad_body', op=op) from None


def _no_key(subscription: dict) -> dict:
    return {name: value for name, value in subscription.items() if name != 'signature_key'}

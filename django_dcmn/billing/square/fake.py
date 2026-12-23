"""FakeSquare: the rules of the Square API that the app depends on, without a network (DESIGN §3.6).

`FakeTransport` is what `get_transport()` returns in the `fake` environment. Ids come from counters, so a run is
deterministic; `handle()` answers one HTTP request, `request()` adds the injected faults, the actors below play
the client and the staff in the Square dashboard, and `emit()` returns the signed webhooks.

Keys that start with `_` live in the store only and are never in an answer.
"""

import copy
import json as jsonlib
import random
import re
import threading
import uuid
from collections.abc import Callable, Collection
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .. import flags
from . import signature
from .client import body_hash
from .transport import SQUARE_VERSION, error_from
from .types import SquareTransient, SquareUnknown

MERCHANT_ID = 'MERCHANT_FAKE'
DEFAULT_LOCATION = 'L_DC'
EVENT_TYPES = frozenset({
    'invoice.created', 'invoice.published', 'invoice.updated', 'invoice.payment_made',
    'invoice.scheduled_charge_failed', 'invoice.canceled', 'invoice.refunded', 'invoice.deleted', 'refund.created',
    'refund.updated', 'customer.created', 'customer.deleted', 'booking.created', 'booking.updated'})
OPEN = ('SCHEDULED', 'UNPAID', 'PARTIALLY_PAID')
METHODS = ('card', 'square_gift_card', 'bank_account', 'buy_now_pay_later', 'cash_app_pay')
EMAIL_RE = re.compile(r'[^@\s]+@[^@\s]+\.[^@\s]+')
PHONE_RE = re.compile(r'\+?\d{9,16}')
CACHE_KEY = 'billing:fake_square'


class Refused(Exception):
    def __init__(self, status: int, code: str, field: str = ''):
        super().__init__(code)
        self.status, self.code, self.field = status, code, field


@dataclass(frozen=True)
class Call:
    op: str
    method: str
    path: str
    json: dict | None
    params: dict | None


@dataclass(frozen=True)
class WebhookRequest:
    event_id: str
    type: str
    url: str
    body: bytes
    headers: dict


# --- Stores ---------------------------------------------------------------------------------------

def empty_state() -> dict:
    def location(location_id: str, name: str, status: str = 'ACTIVE') -> dict:
        return {'id': location_id, 'name': name, 'status': status, 'timezone': 'America/New_York',
                'currency': 'USD', 'country': 'US', 'language_code': 'en-US', 'merchant_id': MERCHANT_ID,
                'business_name': 'DC Mobile Notary', 'type': 'PHYSICAL', 'created_at': '2024-01-02T15:00:00.000Z',
                'capabilities': ['CREDIT_CARD_PROCESSING', 'AUTOMATIC_TRANSFERS'],
                'address': {'address_line_1': '1629 K St NW', 'address_line_2': 'Suite 300', 'locality': 'Washington',
                            'administrative_district_level_1': 'DC', 'postal_code': '20006', 'country': 'US'}}

    def service(service_id: str, name: str, minutes: int, team: list[str], bookable: bool = True) -> dict:
        return {'type': 'ITEM', 'id': f'item_{service_id}', 'present_at_all_locations': True, 'item_data': {
            'name': name, 'product_type': 'APPOINTMENTS_SERVICE', 'variations': [{
                'type': 'ITEM_VARIATION', 'id': service_id, 'version': 1700000000001, 'item_variation_data': {
                    'name': 'Regular', 'service_duration': minutes * 60000, 'available_for_booking': bookable,
                    'team_member_ids': team}}]}}

    locations = [location(DEFAULT_LOCATION, 'Washington DC'), location('L_VA', 'Virginia'),
                 location('L_OLD', 'Old office', 'INACTIVE')]
    return {'counters': {}, 'locations': {item['id']: item for item in locations}, 'customers': {}, 'orders': {},
            'invoices': {}, 'payments': {}, 'refunds': {}, 'subscriptions': {}, 'keys': {}, 'events': [],
            # What Square may do and its docs do not say: {'address': 'ask'|'lose' (for good), 'only_bookable': True}
            'quirks': {}, 'faults': [], 'bookings': {}, 'services': [
                service('SVC_NOTARY', 'Notary services', 60, ['TM_ANN', 'TM_BOB']),
                service('SVC_FINGER', 'Fingerprinting services', 30, ['TM_ANN', 'TM_BOB', 'TM_CAT']),
                service('SVC_RON', 'Remote Online Notarization (1 document)', 30, ['TM_CAT']),
                service('SVC_FEE', 'Shipping fee', 30, [], bookable=False)],
            'team': {'TM_ANN': {'name': 'Ann', 'email': 'ann@staff.example', 'bookable': True},
                     'TM_BOB': {'name': 'Bob', 'email': 'bob@staff.example', 'bookable': True},
                     'TM_CAT': {'name': 'Cat', 'email': '', 'bookable': False}}}


class DictStore:
    """Tests."""

    def __init__(self):
        self._state = empty_state()

    def load(self) -> dict:
        return copy.deepcopy(self._state)

    def save(self, state: dict) -> None:
        self._state = state


class CacheStore:
    """Staging: the web process and the next requests see one Square."""

    def load(self) -> dict:
        return empty_state() | (cache.get(CACHE_KEY) or {})   # an older state gets the keys that came later

    def save(self, state: dict) -> None:
        cache.set(CACHE_KEY, state, None)


_current: 'FakeTransport | None' = None


def current() -> 'FakeTransport':
    global _current
    if _current is None:
        _current = FakeTransport(CacheStore() if getattr(settings, 'BILLING_DEMO_CRM', False) else DictStore())
    return _current


def reset(**options) -> 'FakeTransport':
    """A new empty Square (tests: in setUp)."""
    global _current
    _current = FakeTransport(DictStore(), **options)
    return _current


# --- Helpers --------------------------------------------------------------------------------------

def usd(cents: int) -> dict:
    return {'amount': cents, 'currency': 'USD'}


def _cents(money, field: str) -> int:
    amount = money.get('amount') if isinstance(money, dict) else None
    if type(amount) is not int or amount < 0 or money.get('currency') != 'USD':
        raise Refused(400, 'INVALID_VALUE', field)
    return amount


def _percent(cents: int, percent: str) -> int:
    return int((cents * Decimal(percent) / 100).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


def _limit(data: dict, field: str, longest: int, shortest: int = 0) -> None:
    value = data.get(field)
    if value is not None and not (isinstance(value, str) and shortest <= len(value) <= longest):
        raise Refused(400, 'VALUE_TOO_LONG' if isinstance(value, str) and value else 'INVALID_VALUE', field)


def _public(data: dict) -> dict:
    return copy.deepcopy({name: value for name, value in data.items() if not name.startswith('_')})


def _utc_text(moment: datetime) -> str:
    return moment.astimezone(dt_timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _digits(phone: str) -> str:
    return re.sub(r'\D', '', phone)[-10:]


def _page(items: list, limit, cursor, *, default: int, most: int) -> tuple[list, str]:
    size = default if limit is None else int(limit)
    start = int(cursor or 0) if str(cursor or 0).isdigit() else -1
    if not 1 <= size <= most:
        raise Refused(400, 'INVALID_VALUE', 'limit')
    if start < 0:
        raise Refused(400, 'INVALID_CURSOR', 'cursor')
    return items[start:start + size], str(start + size) if start + size < len(items) else ''


def _answer(key: str, items: list, cursor: str = '') -> dict:
    return ({key: items} if items else {}) | ({'cursor': cursor} if cursor else {})


class FakeTransport:
    """`search_lag_s`: a new profile is not in the search yet. `url_delay_s`: a published invoice has no link yet."""

    square_version = SQUARE_VERSION

    def __init__(self, store=None, *, clock: Callable[[], datetime] = timezone.now, search_lag_s: float = 0,
                 url_delay_s: float = 0):
        self.store = store or DictStore()
        self.clock = clock
        self.search_lag_s = search_lag_s
        self.url_delay_s = url_delay_s
        self.calls: list[Call] = []
        self._offset = timedelta()
        self._lock = threading.RLock()
        self._state: dict = {}

    # --- Transport -------------------------------------------------------------------------------

    def request(self, op: str, method: str, path: str, *, json: dict | None = None, params: dict | None = None,
                timeout: tuple[float, float]) -> dict:
        with self._lock:
            json = jsonlib.loads(jsonlib.dumps(json))
            self.calls.append(Call(op, method, path, json, params))
            fault = self._next_fault(op)
            if fault and fault['when'] == 'before':
                raise _fault_error(op, fault)
            status, body = self.handle(method, path, json=json, params=params)
            if fault:
                raise _fault_error(op, fault)
        self.square_version = '' if op == 'token_status' else SQUARE_VERSION   # as the real one (2026-12-20)
        if status != 200:
            raise error_from(op, status, body)
        return body

    def sleep(self, seconds: float) -> None:
        """The waits of the client between two reads take no time."""

    def handle(self, method: str, path: str, *, json: dict | None = None, params: dict | None = None
               ) -> tuple[int, dict]:
        """The HTTP status and the body of one request. A refused one changes nothing."""
        for route_method, pattern, name, writes in ROUTES:
            match = re.fullmatch(pattern, path)
            if match and route_method == method:
                try:
                    with self._world(save=writes):
                        return 200, getattr(self, name)(*match.groups(), json or {}, params or {})
                except Refused as exc:
                    return exc.status, {'errors': [{
                        'category': 'INVALID_REQUEST_ERROR', 'code': exc.code, 'detail': 'detail of Square',
                        **({'field': exc.field} if exc.field else {})}]}
        return 404, {'errors': [{'category': 'INVALID_REQUEST_ERROR', 'code': 'NOT_FOUND', 'detail': 'no route'}]}

    @contextmanager
    def _world(self, *, save: bool = True):
        """One request or one actor: the state is saved only when it ends well. Not to be nested."""
        with self._lock:
            self._state = self.store.load()
            yield self._state
            if save:
                self.store.save(self._state)

    # --- Faults ----------------------------------------------------------------------------------

    def fail_next(self, op: str, kind: str, when: Literal['before', 'after'] = 'before') -> None:
        """The next call of `op` fails. kind: timeout · connection · 429 · 500 · 401 · <status>:<CODE>.

        'after' means that Square did the work and the answer was lost.
        """
        with self._world() as state:
            state['faults'].append({'op': op, 'kind': kind, 'when': when})

    def _next_fault(self, op: str) -> dict | None:
        fault = next((item for item in self.store.load()['faults'] if item['op'] == op), None)
        if fault:
            with self._world() as state:
                state['faults'].remove(fault)
        return fault

    # --- Time, ids, events -----------------------------------------------------------------------

    def advance(self, **delta) -> None:
        self._offset += timedelta(**delta)

    def now(self) -> datetime:
        return self.clock() + self._offset

    def _stamp(self) -> str:
        return self.now().astimezone(dt_timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')

    def _number(self, name: str) -> int:
        counters = self._state['counters']
        counters[name] = counters.get(name, 0) + 1
        return counters[name]

    def _new_id(self, prefix: str) -> str:
        return f'{prefix}_{self._number(prefix):04}'

    def _touch(self, item: dict) -> None:
        item['version'] += 1
        item['updated_at'] = self._stamp()

    def _event(self, event_type: str, kind: str, item: dict, *, extra: dict | None = None) -> None:
        data = {'type': kind, 'id': item['id']}
        if event_type in ('invoice.deleted', 'customer.deleted'):
            data['deleted'] = True
        if event_type != 'invoice.deleted':
            data['object'] = {kind: _public(item)} | (extra or {})
        body = {'merchant_id': MERCHANT_ID, 'type': event_type,
                'event_id': str(uuid.uuid5(uuid.NAMESPACE_OID, f'event {self._number("evt")}')),
                'created_at': self._stamp(), 'data': data}
        if item.get('location_id'):
            body['location_id'] = item['location_id']
        self._state['events'].append(body)

    def _invoice_event(self, invoice: dict, *event_types: str) -> None:
        for event_type in event_types:
            self._event(event_type, 'invoice', invoice)

    def _get(self, kind: str, item_id: str, field: str = '') -> dict:
        item = self._state[kind].get(item_id)
        if item is None:
            raise Refused(404, 'NOT_FOUND', field)
        return item

    def _once(self, key: str | None, longest: int, op: str, body: dict, work: Callable[[], dict]) -> dict:
        """Same key and same body: the first answer. Another body, or another endpoint: refused."""
        if not key:
            return work()
        if len(key) > longest:
            raise Refused(400, 'VALUE_TOO_LONG', 'idempotency_key')
        digest, known = body_hash({'op': op, 'body': body}), self._state['keys'].get(key)
        if known is None:
            known = self._state['keys'][key] = {'hash': digest, 'answer': copy.deepcopy(work())}
        elif known['hash'] != digest:
            raise Refused(400, 'IDEMPOTENCY_KEY_REUSED', 'idempotency_key')
        return copy.deepcopy(known['answer'])

    # --- Account ---------------------------------------------------------------------------------

    def _token_status(self, json: dict, params: dict) -> dict:
        return {'scopes': [], 'expires_at': '', 'client_id': 'sq0idp-fake', 'merchant_id': MERCHANT_ID}

    def _list_locations(self, json: dict, params: dict) -> dict:
        return {'locations': [_public(item) for item in self._state['locations'].values()]}

    # --- Customers -------------------------------------------------------------------------------

    def _check_customer(self, data: dict) -> None:
        for field, longest in (('given_name', 300), ('family_name', 300), ('company_name', 500),
                               ('reference_id', 100)):
            _limit(data, field, longest)
        email, phone = data.get('email_address'), data.get('phone_number')
        if email and not (len(email) <= 254 and EMAIL_RE.fullmatch(email)):
            raise Refused(400, 'INVALID_EMAIL_ADDRESS', 'email_address')
        if phone and not PHONE_RE.fullmatch(phone):
            raise Refused(400, 'INVALID_PHONE_NUMBER', 'phone_number')

    def _new_customer(self, data: dict) -> dict:
        now = self._stamp()
        customer = {'id': self._new_id('cus'), 'created_at': now, 'updated_at': now, 'version': 0,
                    'creation_source': 'THIRD_PARTY', 'preferences': {'email_unsubscribed': False},
                    **{name: data[name] for name in ('given_name', 'family_name', 'company_name', 'email_address',
                                                     'phone_number', 'reference_id') if data.get(name)}}
        self._state['customers'][customer['id']] = customer
        return customer

    def _create_customer(self, json: dict, params: dict) -> dict:
        if not any(json.get(name) for name in ('given_name', 'family_name', 'company_name', 'email_address',
                                               'phone_number')):
            raise Refused(400, 'BAD_REQUEST')
        self._check_customer(json)

        def work() -> dict:
            customer = self._new_customer(json)
            self._event('customer.created', 'customer', customer)
            return {'customer': _public(customer)}

        return self._once(json.get('idempotency_key'), 192, 'create_customer', json, work)

    def _get_customer(self, customer_id: str, json: dict, params: dict) -> dict:
        return {'customer': _public(self._get('customers', customer_id))}

    def _update_customer(self, customer_id: str, json: dict, params: dict) -> dict:
        customer = self._get('customers', customer_id)
        if json.get('version', customer['version']) != customer['version']:
            raise Refused(409, 'CONFLICT', 'version')
        self._check_customer(json)
        customer.update({name: value for name, value in json.items() if name != 'version'})
        self._touch(customer)
        return {'customer': _public(customer)}

    def _search_customers(self, json: dict, params: dict) -> dict:
        wanted = {}
        for field, match in json.get('query', {}).get('filter', {}).items():
            if field not in ('email_address', 'phone_number', 'reference_id') or set(match) != {'exact'}:
                raise Refused(400, 'BAD_REQUEST', f'query.filter.{field}')
            wanted[field] = match['exact']
        seen_before = self.now() - timedelta(seconds=self.search_lag_s)
        found = [customer for customer in self._state['customers'].values()
                 if datetime.fromisoformat(customer['created_at']) <= seen_before
                 and all(_digits(customer.get(field, '')) == _digits(value) if field == 'phone_number'
                         else customer.get(field) == value for field, value in wanted.items())]
        items, cursor = _page(found, json.get('limit'), json.get('cursor'), default=100, most=100)
        return _answer('customers', [_public(item) for item in items], cursor)

    # --- Appointments ----------------------------------------------------------------------------

    def _booking_profile(self, json: dict, params: dict) -> dict:
        return {'business_booking_profile': {'seller_id': MERCHANT_ID, 'booking_enabled': True,
                                             'support_seller_level_writes': True}}

    def _list_services(self, json: dict, params: dict) -> dict:
        if json.get('product_types') != ['APPOINTMENTS_SERVICE']:
            raise Refused(400, 'BAD_REQUEST', 'product_types')
        return _answer('items', copy.deepcopy(self._state['services']))

    def _list_team_profiles(self, json: dict, params: dict) -> dict:
        return _answer('team_member_booking_profiles', [
            {'team_member_id': team_id, 'display_name': item['name'], 'is_bookable': item['bookable']}
            for team_id, item in self._state['team'].items()])

    def _get_team_member(self, team_id: str, json: dict, params: dict) -> dict:
        item = self._get('team', team_id)
        return {'team_member': {'id': team_id, 'given_name': item['name'], 'status': 'ACTIVE',
                                **({'email_address': item['email']} if item['email'] else {})}}

    def _service(self, service_id: str, field: str) -> dict:
        found = [item['item_data']['variations'][0] for item in self._state['services']
                 if item['item_data']['variations'][0]['id'] == service_id]
        if not found:
            raise Refused(400, 'NOT_FOUND', field)
        return found[0]

    def _busy(self, team_id: str, start: datetime, minutes: int, away: str = '') -> bool:
        end = start + timedelta(minutes=minutes)
        for booking in self._state['bookings'].values():
            if booking['status'] in ('ACCEPTED', 'PENDING') and booking['id'] != away:
                begin = datetime.fromisoformat(booking['start_at'])
                for segment in booking['appointment_segments']:
                    finish = begin + timedelta(minutes=segment['duration_minutes'])
                    if segment['team_member_id'] == team_id and begin < end and start < finish:
                        return True
                    begin = finish
        return False

    def _search_availability(self, json: dict, params: dict) -> dict:
        """Monday to Friday, 9:00 to 17:00 in New York, every half hour."""
        given = json.get('query', {}).get('filter', {})
        begin, end = (datetime.fromisoformat(given['start_at_range'][name]) for name in ('start_at', 'end_at'))
        if not timedelta(days=1) <= end - begin <= timedelta(days=31):
            raise Refused(400, 'BAD_REQUEST', 'query.filter.start_at_range')
        booking = self._get('bookings', given['booking_id']) if given.get('booking_id') else None
        if booking is not None:   # the same appointment again, and it is not in its own way
            given = given | {'location_id': booking['location_id'], 'segment_filters': [
                {'service_variation_id': booking['appointment_segments'][0]['service_variation_id'],
                 'team_member_id_filter': {'any': [booking['appointment_segments'][0]['team_member_id']]}}]}
        if given.get('location_id') not in self._state['locations']:
            raise Refused(400, 'BAD_REQUEST', 'query.filter.location_id')
        segment = given['segment_filters'][0]
        service = self._service(segment['service_variation_id'], 'query.filter.segment_filters')
        details = service['item_variation_data']
        wanted = segment.get('team_member_id_filter', {}).get('any') or details['team_member_ids']
        if booking is None and not set(wanted) & set(details['team_member_ids']):   # measured on the live account
            raise Refused(400, 'BAD_REQUEST', 'query.filter.segment_filters[0].team_member_id_filter')
        minutes, zone, found = details['service_duration'] // 60000, ZoneInfo('America/New_York'), []
        minutes = booking['appointment_segments'][0]['duration_minutes'] if booking is not None else minutes
        away = booking['id'] if booking is not None else ''
        moment = begin.astimezone(zone).replace(minute=0, second=0, microsecond=0)
        while moment < end:
            open_hours = moment.weekday() < 5 and moment.hour >= 9 and (
                moment + timedelta(minutes=minutes)) <= moment.replace(hour=17, minute=0)
            if open_hours and moment >= max(begin, self.now()):
                free = next((team_id for team_id in wanted if team_id in details['team_member_ids']
                             and not self._busy(team_id, moment, minutes, away)), None)
                if free:
                    found.append({'start_at': _utc_text(moment), 'location_id': given['location_id'],
                                  'appointment_segments': [{
                                      'duration_minutes': minutes, 'service_variation_id': service['id'],
                                      'service_variation_version': service['version'], 'team_member_id': free}]})
            moment += timedelta(minutes=30)
        return _answer('availabilities', found)

    def _check_segments(self, segments) -> list[dict]:
        if not segments:
            raise Refused(400, 'MISSING_REQUIRED_PARAMETER', 'booking.appointment_segments')
        for segment in segments:
            service = self._service(segment.get('service_variation_id'), 'service_variation_id')
            if segment.get('service_variation_version') != service['version']:
                raise Refused(400, 'BAD_REQUEST', 'service_variation_version')
            if segment.get('team_member_id') not in self._state['team']:
                raise Refused(400, 'BAD_REQUEST', 'team_member_id')
            person = self._state['team'][segment['team_member_id']]
            if self._state['quirks'].get('only_bookable') and not person['bookable']:
                raise Refused(400, 'BAD_REQUEST', 'base')
        return [{'duration_minutes': self._service(segment['service_variation_id'], '')['item_variation_data'][
            'service_duration'] // 60000, 'any_team_member': False, 'intermission_minutes': 0, **segment}
            for segment in segments]

    def _create_booking(self, json: dict, params: dict) -> dict:
        data = json.get('booking') or {}

        def work() -> dict:
            customer = self._state['customers'].get(data.get('customer_id'))
            if customer is None:
                raise Refused(400, 'BAD_REQUEST', 'customer_id')
            if not customer.get('phone_number'):
                raise Refused(400, 'BAD_REQUEST', 'phone')
            if data.get('location_id') not in self._state['locations']:
                raise Refused(400, 'BAD_REQUEST', 'location_id')
            if data.get('location_type') not in ('BUSINESS_LOCATION', 'CUSTOMER_LOCATION'):
                raise Refused(400, 'BAD_REQUEST', 'location_type')
            address = data.get('address') or {}
            if data['location_type'] == 'CUSTOMER_LOCATION' and not address.get('address_line_1') \
                    or 'country' in address:   # measured on the live account
                raise Refused(400, 'BAD_REQUEST', 'booking.address')
            for name in ('customer_note', 'seller_note'):
                _limit(data, name, 4096)
            return {'booking': _public(self._new_booking(data, source='API'))}

        return self._once(json.get('idempotency_key'), 255, 'create_booking', json, work)

    def _new_booking(self, data: dict, *, source: str) -> dict:
        now = self._stamp()
        booking = {'id': self._new_id('bkg'), 'version': 0, 'status': 'ACCEPTED', 'created_at': now, 'updated_at': now,
                   'all_day': False, 'source': source, **copy.deepcopy(data),
                   'appointment_segments': self._check_segments(data.get('appointment_segments'))}
        self._state['bookings'][booking['id']] = booking
        self._event('booking.created', 'booking', booking)
        return booking

    def _get_booking(self, booking_id: str, json: dict, params: dict) -> dict:
        return {'booking': _public(self._get('bookings', booking_id))}

    def _list_bookings(self, json: dict, params: dict) -> dict:
        begin, end = (datetime.fromisoformat(params[name]) for name in ('start_at_min', 'start_at_max'))
        if not timedelta() < end - begin <= timedelta(days=31):
            raise Refused(400, 'BAD_REQUEST', 'start_at_max')
        found = [item for item in self._state['bookings'].values()
                 if begin <= datetime.fromisoformat(item['start_at']) <= end
                 and params.get('customer_id') in (None, item['customer_id'])
                 and params.get('team_member_id') in (None, *(segment['team_member_id']
                                                              for segment in item['appointment_segments']))]
        items, cursor = _page(found, params.get('limit'), params.get('cursor'), default=100, most=100)
        return _answer('bookings', [_public(item) for item in items], cursor)

    def _change_booking(self, booking: dict, **changes) -> dict:
        booking.update(changes)
        self._touch(booking)
        self._event('booking.updated', 'booking', booking)
        return {'booking': _public(booking)}

    def _update_booking(self, booking_id: str, json: dict, params: dict) -> dict:
        booking, change = self._get('bookings', booking_id), dict(json.get('booking') or {})

        def work() -> dict:
            if change.pop('version', booking['version']) != booking['version']:
                raise Refused(409, 'CONFLICT', 'version')
            if booking['status'] not in ('ACCEPTED', 'PENDING'):
                raise Refused(400, 'BAD_REQUEST', 'status')
            if set(change) - {'start_at', 'appointment_segments', 'customer_note', 'seller_note', 'address'} \
                    or 'address' in change and booking['location_type'] != 'CUSTOMER_LOCATION':
                raise Refused(400, 'BAD_REQUEST', 'booking')
            address, had = change.pop('address', None), booking.get('address')
            quirk = self._state['quirks'].get('address')
            if 'country' in (address or {}):
                raise Refused(400, 'BAD_REQUEST', 'booking.address')
            if quirk == 'ask' and had and not address:
                raise Refused(400, 'BAD_REQUEST', 'address1')
            if had or address:   # measured on the live account: an update takes the one that is there away
                change['address'] = {} if had or quirk == 'lose' else address
            if 'appointment_segments' in change:
                change['appointment_segments'] = self._check_segments(change['appointment_segments'])
            return self._change_booking(booking, **change)

        return self._once(json.get('idempotency_key'), 255, 'update_booking', json | {'id': booking_id}, work)

    def _cancel_booking(self, booking_id: str, json: dict, params: dict) -> dict:
        booking = self._get('bookings', booking_id)

        def work() -> dict:
            if json.get('booking_version') != booking['version']:
                raise Refused(409, 'CONFLICT', 'booking_version')
            if booking['status'] != 'ACCEPTED':
                raise Refused(400, 'BAD_REQUEST', 'base')
            return self._change_booking(booking, status='CANCELLED_BY_SELLER')

        return self._once(json.get('idempotency_key'), 255, 'cancel_booking', json | {'id': booking_id}, work)

    # --- Orders ----------------------------------------------------------------------------------

    def _priced(self, data: dict) -> dict:
        """The order with the amounts of Square: bankers rounding, a line discount never below zero."""
        location = self._state['locations'].get(data.get('location_id'))
        if location is None or location['status'] != 'ACTIVE':
            raise Refused(400, 'BAD_REQUEST', 'order.location_id')
        if data.get('taxes') or data.get('service_charges'):
            raise Refused(400, 'BAD_REQUEST', 'order.taxes')   # the app never sends them
        _limit(data, 'reference_id', 40)
        _limit(data, 'customer_id', 191)
        metadata = data.get('metadata') or {}
        if len(metadata) > 10 or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,60}', name) or not isinstance(value, str)
                                     or not 1 <= len(value) <= 255 for name, value in metadata.items()):
            raise Refused(400, 'INVALID_VALUE', 'order.metadata')
        discounts = self._check_discounts(data)
        lines, uids = [], set()
        for index, item in enumerate(data.get('line_items') or ()):
            line = self._price_line(item, index, discounts)
            if line['uid'] in uids:
                raise Refused(400, 'BAD_REQUEST', f'order.line_items[{index}].uid')
            uids.add(line['uid'])
            lines.append(line)
        if not lines:
            raise Refused(400, 'BAD_REQUEST', 'order.line_items')
        total = sum(line['total_money']['amount'] for line in lines)
        off = sum(line['total_discount_money']['amount'] for line in lines)
        for discount in discounts.values():
            discount['applied_money'] = usd(sum(applied['applied_money']['amount'] for line in lines
                                                for applied in line.get('applied_discounts', ())
                                                if applied['discount_uid'] == discount['uid']))
        zero = usd(0)
        amounts = {'total_money': usd(total), 'tax_money': zero, 'discount_money': usd(off), 'tip_money': zero,
                   'service_charge_money': zero}
        kept = {name: copy.deepcopy(data[name]) for name in ('customer_id', 'reference_id', 'metadata')
                if data.get(name)}
        return {'location_id': location['id'], **kept, 'source': {'name': 'DCMN Invoices'},
                'state': data.get('state', 'OPEN'), 'line_items': lines,
                **({'discounts': list(discounts.values())} if discounts else {}), 'total_money': usd(total),
                'total_tax_money': zero, 'total_discount_money': usd(off), 'total_tip_money': zero,
                'total_service_charge_money': zero, 'net_amounts': amounts, 'net_amount_due_money': usd(total)}

    def _check_discounts(self, data: dict) -> dict[str, dict]:
        discounts = {}
        for index, item in enumerate(data.get('discounts') or ()):
            field = f'order.discounts[{index}]'
            # ORDER scope would also cut the government fees, so the app never sends it.
            if not item.get('uid') or item['uid'] in discounts or item.get('scope') != 'LINE_ITEM':
                raise Refused(400, 'BAD_REQUEST', field)
            _limit(item, 'uid', 60, 1)
            _limit(item, 'name', 255, 1)
            if item.get('type') == 'FIXED_AMOUNT':
                _cents(item.get('amount_money'), f'{field}.amount_money')
            elif item.get('type') != 'FIXED_PERCENTAGE' or not re.fullmatch(r'\d{1,3}(\.\d{1,4})?',
                                                                            str(item.get('percentage'))):
                raise Refused(400, 'BAD_REQUEST', field)
            discounts[item['uid']] = copy.deepcopy(item)
        return discounts

    def _price_line(self, item: dict, index: int, discounts: dict[str, dict]) -> dict:
        field = f'order.line_items[{index}]'
        quantity = item.get('quantity')
        if not isinstance(quantity, str) or not re.fullmatch(r'[1-9]\d{0,11}', quantity):
            raise Refused(400, 'INVALID_VALUE', f'{field}.quantity')
        for name, longest in (('name', 512), ('note', 2000), ('uid', 60)):
            _limit(item, name, longest)
        base = _cents(item.get('base_price_money'), f'{field}.base_price_money')
        left = gross = base * int(quantity)
        applied = []
        chosen = [entry.get('discount_uid') for entry in item.get('applied_discounts') or ()]
        if not set(chosen) <= set(discounts):
            raise Refused(400, 'BAD_REQUEST', f'{field}.applied_discounts')
        # Square takes the percentages first, then the fixed amounts.
        for discount in sorted((discounts[uid] for uid in chosen), key=lambda entry: entry['type'] == 'FIXED_AMOUNT'):
            off = (min(left, discount['amount_money']['amount']) if discount['type'] == 'FIXED_AMOUNT'
                   else _percent(left, discount['percentage']))
            left -= off
            applied.append({'uid': f'{item.get("uid") or index}-{discount["uid"]}', 'discount_uid': discount['uid'],
                            'applied_money': usd(off)})
        return {'uid': item.get('uid') or self._new_id('line'), 'name': item.get('name', ''), 'quantity': quantity,
                **({'note': item['note']} if item.get('note') else {}), 'item_type': 'ITEM',
                'base_price_money': usd(base), 'variation_total_price_money': usd(gross),
                'gross_sales_money': usd(gross), 'total_tax_money': usd(0), 'total_discount_money': usd(gross - left),
                'total_money': usd(left), 'total_service_charge_money': usd(0),
                **({'applied_discounts': applied} if applied else {})}

    def _new_order(self, data: dict) -> dict:
        now = self._stamp()
        order = {'id': self._new_id('ord'), **self._priced(data), 'version': 0, 'created_at': now, 'updated_at': now}
        if order['state'] not in ('OPEN', 'DRAFT'):
            raise Refused(400, 'BAD_REQUEST', 'order.state')
        self._state['orders'][order['id']] = order
        return order

    def _calculate_order(self, json: dict, params: dict) -> dict:
        return {'order': self._priced(json.get('order') or {})}

    def _create_order(self, json: dict, params: dict) -> dict:
        return self._once(json.get('idempotency_key'), 192, 'create_order', json,
                          lambda: {'order': _public(self._new_order(json.get('order') or {}))})

    def _get_order(self, order_id: str, json: dict, params: dict) -> dict:
        return {'order': _public(self._get('orders', order_id))}

    def _batch_orders(self, json: dict, params: dict) -> dict:
        ids = json.get('order_ids') or []
        if not 1 <= len(ids) <= 100:
            raise Refused(400, 'BAD_REQUEST', 'order_ids')
        orders = self._state['orders']
        return _answer('orders', [_public(orders[order_id]) for order_id in ids if order_id in orders])

    def _search_orders(self, json: dict, params: dict) -> dict:
        locations, query = json.get('location_ids') or [], json.get('query', {}).get('filter', {})
        customers = query.get('customer_filter', {}).get('customer_ids')
        if not 1 <= len(locations) <= 10 or set(query) - {'customer_filter'}:
            raise Refused(400, 'BAD_REQUEST', 'query')
        found = [order for order in reversed(self._state['orders'].values()) if order['location_id'] in locations
                 and (not customers or order.get('customer_id') in customers)]
        items, cursor = _page(found, json.get('limit'), json.get('cursor'), default=500, most=1000)
        return _answer('orders', [_public(item) for item in items], cursor)

    def _update_order(self, order_id: str, json: dict, params: dict) -> dict:
        order, change = self._get('orders', order_id), json.get('order') or {}

        def work() -> dict:
            if change.get('version') != order['version']:
                raise Refused(409, 'VERSION_MISMATCH', 'order.version')
            if change.get('location_id') != order['location_id'] or order['state'] in ('COMPLETED', 'CANCELED'):
                raise Refused(400, 'BAD_REQUEST', 'order')
            if change.get('state') != 'CANCELED' or self._invoice_of(order):
                raise Refused(400, 'BAD_REQUEST', 'order.state')   # the app only cancels an order without an invoice
            order['state'] = 'CANCELED'
            self._touch(order)
            return {'order': _public(order)}

        return self._once(json.get('idempotency_key'), 192, 'update_order', json | {'id': order_id}, work)

    def _invoice_of(self, order: dict) -> dict | None:
        return next((item for item in self._state['invoices'].values() if item['order_id'] == order['id']), None)

    # --- Invoices --------------------------------------------------------------------------------

    def _invoice_answer(self, invoice: dict) -> dict:
        view = _public(invoice)
        if invoice.get('_url_at', '') > self._stamp():
            view.pop('public_url', None)
        return {'invoice': view}

    def _recipient(self, customer_id: str) -> dict:
        """The snapshot Square takes when the recipient is set."""
        customer = self._state['customers'].get(customer_id)
        if customer is None:
            raise Refused(400, 'CUSTOMER_NOT_FOUND', 'invoice.primary_recipient.customer_id')
        if not customer.get('email_address') and not customer.get('phone_number'):
            raise Refused(400, 'BAD_REQUEST', 'invoice.primary_recipient.customer_id')
        return {'customer_id': customer_id} | {name: customer[name] for name in (
            'given_name', 'family_name', 'company_name', 'email_address', 'phone_number') if customer.get(name)}

    def _requests(self, items: list, total: int) -> list[dict]:
        """One BALANCE, or one DEPOSIT and then one BALANCE; together always the total of the order."""
        field = 'invoice.payment_requests'
        kinds = [item.get('request_type') for item in items]
        if 'INSTALLMENT' in kinds:
            raise Refused(403, 'MERCHANT_SUBSCRIPTION_NOT_FOUND', field)
        if kinds not in (['BALANCE'], ['DEPOSIT', 'BALANCE']):
            raise Refused(400, 'BAD_REQUEST', field)
        deposit, requests = 0, []
        for index, item in enumerate(items):
            fixed, percent = item.get('fixed_amount_requested_money'), item.get('percentage_requested')
            try:
                date.fromisoformat(item.get('due_date') or '')
            except ValueError:
                raise Refused(400, 'INVALID_VALUE', f'{field}[{index}].due_date') from None
            if 'tipping_enabled' in item and index < len(items) - 1:
                raise Refused(400, 'BAD_REQUEST', f'{field}[{index}].tipping_enabled')
            if item.get('automatic_payment_source', 'NONE') != 'NONE':
                raise Refused(400, 'BAD_REQUEST', f'{field}[{index}].automatic_payment_source')
            if item['request_type'] == 'DEPOSIT':
                if bool(fixed) == bool(percent):
                    raise Refused(400, 'BAD_REQUEST', f'{field}[{index}]')
                deposit = _cents(fixed, field) if fixed else _percent(total, percent)
                if not 0 < deposit < total:
                    raise Refused(400, 'INVALID_VALUE', f'{field}[{index}]')
            elif fixed or percent:
                raise Refused(400, 'BAD_REQUEST', f'{field}[{index}]')
            requests.append({
                'uid': item.get('uid') or self._new_id('req'), 'request_type': item['request_type'],
                'due_date': item['due_date'], 'tipping_enabled': bool(item.get('tipping_enabled')),
                **({'fixed_amount_requested_money': usd(deposit)} if fixed else {}),
                **({'percentage_requested': percent} if percent else {}),
                'computed_amount_money': usd(deposit if item['request_type'] == 'DEPOSIT' else total - deposit),
                'total_completed_amount_money': usd(0), 'automatic_payment_source': 'NONE'})
        return requests

    def _new_invoice(self, data: dict, *, member: str = '') -> dict:
        order = self._state['orders'].get(data.get('order_id'))
        if order is None or order['state'] != 'OPEN' or order.get('tenders') or self._invoice_of(order):
            raise Refused(400, 'BAD_REQUEST', 'invoice.order_id')
        if data.get('location_id', order['location_id']) != order['location_id']:
            raise Refused(400, 'BAD_REQUEST', 'invoice.location_id')
        if data.get('custom_fields'):
            raise Refused(403, 'MERCHANT_SUBSCRIPTION_NOT_FOUND', 'invoice.custom_fields')
        if data.get('delivery_method') not in ('EMAIL', 'SHARE_MANUALLY'):
            raise Refused(400, 'BAD_REQUEST', 'invoice.delivery_method')
        methods = {name: bool((data.get('accepted_payment_methods') or {}).get(name)) for name in METHODS}
        requests = self._requests(data.get('payment_requests') or [], order['total_money']['amount'])
        if not any(methods.values()) or (methods['buy_now_pay_later'] and len(requests) > 1):
            raise Refused(400, 'BAD_REQUEST', 'invoice.accepted_payment_methods')
        for field, longest in (('title', 255), ('description', 65536), ('invoice_number', 191)):
            _limit(data, field, longest, 1)
        number = data.get('invoice_number') or f'{self._number("invoice_number"):06}'
        if any(item['invoice_number'] == number and item['location_id'] == order['location_id']
               for item in self._state['invoices'].values()):
            raise Refused(400, 'BAD_REQUEST', 'invoice.invoice_number')
        customer_id = (data.get('primary_recipient') or {}).get('customer_id')
        location, now = self._state['locations'][order['location_id']], self._stamp()
        invoice = {
            'id': self._new_id('inv'), 'version': 0, 'location_id': location['id'], 'order_id': order['id'],
            **({'primary_recipient': self._recipient(customer_id)} if customer_id else {}),
            'payment_requests': requests, 'delivery_method': data['delivery_method'], 'invoice_number': number,
            'title': data.get('title') or location['business_name'],
            **({'description': data['description']} if data.get('description') else {}),
            **({'scheduled_at': data['scheduled_at']} if data.get('scheduled_at') else {}),
            'status': 'DRAFT', 'timezone': location['timezone'], 'created_at': now, 'updated_at': now,
            'accepted_payment_methods': methods,
            'store_payment_method_enabled': bool(data.get('store_payment_method_enabled')),
            **({'creator_team_member_id': member} if member else {}), '_sort': now,
        }
        self._state['invoices'][invoice['id']] = invoice
        self._invoice_event(invoice, 'invoice.created')
        return invoice

    def _create_invoice(self, json: dict, params: dict) -> dict:
        return self._once(json.get('idempotency_key'), 128, 'create_invoice', json,
                          lambda: self._invoice_answer(self._new_invoice(json.get('invoice') or {})))

    def _get_invoice(self, invoice_id: str, json: dict, params: dict) -> dict:
        return self._invoice_answer(self._get('invoices', invoice_id))

    def _search_invoices(self, json: dict, params: dict) -> dict:
        query = json.get('query') or {}
        filters, sort = query.get('filter') or {}, query.get('sort') or {}
        locations, customers = filters.get('location_ids') or [], filters.get('customer_ids') or []
        if set(filters) - {'location_ids', 'customer_ids'} or len(locations) != 1 or len(customers) > 1:
            raise Refused(400, 'BAD_REQUEST', 'query.filter')
        if sort.get('field', 'INVOICE_SORT_DATE') != 'INVOICE_SORT_DATE':
            raise Refused(400, 'BAD_REQUEST', 'query.sort.field')
        found = [item for item in self._state['invoices'].values() if item['location_id'] in locations
                 and (not customers or item.get('primary_recipient', {}).get('customer_id') in customers)]
        found.sort(key=lambda item: (item['_sort'], item['id']), reverse=sort.get('order', 'DESC') == 'DESC')
        items, cursor = _page(found, json.get('limit'), json.get('cursor'), default=100, most=200)
        return _answer('invoices', [self._invoice_answer(item)['invoice'] for item in items], cursor)

    def _check_version(self, invoice: dict, version) -> None:
        if version != invoice['version']:
            raise Refused(409, 'VERSION_MISMATCH', 'version')

    def _publish(self, invoice: dict) -> None:
        if invoice['status'] != 'DRAFT':
            raise Refused(400, 'BAD_REQUEST', 'invoice.status')
        recipient = invoice.get('primary_recipient')
        if not recipient:
            raise Refused(400, 'BAD_REQUEST', 'invoice.primary_recipient')
        if invoice['delivery_method'] == 'EMAIL' and not recipient.get('email_address'):
            raise Refused(400, 'BAD_REQUEST', 'invoice.primary_recipient.email_address')
        today = self.now().astimezone(ZoneInfo(invoice['timezone'])).date()
        if any(date.fromisoformat(item['due_date']) < today for item in invoice['payment_requests']):
            raise Refused(400, 'BAD_REQUEST', 'invoice.payment_requests')
        scheduled = invoice.get('scheduled_at', '')
        if scheduled > self._stamp():
            invoice |= {'status': 'SCHEDULED', '_sort': scheduled}
        else:
            # A host of Square, so that the host check of the public link is the real one.
            invoice |= {'status': 'UNPAID', '_sort': self._stamp(),
                        'public_url': f'https://squareupsandbox.com/pay-invoice/{invoice["id"]}',
                        'next_payment_amount_money': invoice['payment_requests'][0]['computed_amount_money']}
        if self.url_delay_s:
            ready = (self.now() + timedelta(seconds=self.url_delay_s)).astimezone(dt_timezone.utc)
            invoice['_url_at'] = ready.isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        self._touch(invoice)
        self._invoice_event(invoice, 'invoice.published', 'invoice.updated')

    def _publish_invoice(self, invoice_id: str, json: dict, params: dict) -> dict:
        invoice = self._get('invoices', invoice_id)

        def work() -> dict:
            self._check_version(invoice, json.get('version'))
            self._publish(invoice)
            return self._invoice_answer(invoice)

        return self._once(json.get('idempotency_key'), 128, 'publish_invoice', json | {'id': invoice_id}, work)

    def _cancel_invoice(self, invoice_id: str, json: dict, params: dict) -> dict:
        invoice = self._get('invoices', invoice_id)
        self._check_version(invoice, json.get('version'))
        if invoice['status'] not in OPEN:
            raise Refused(400, 'BAD_REQUEST', 'invoice.status')
        order = self._state['orders'][invoice['order_id']]
        if invoice['status'] == 'PARTIALLY_PAID':
            # Square keeps only what was paid, as one line without the old ones.
            paid = usd(sum(item['total_completed_amount_money']['amount'] for item in invoice['payment_requests']))
            zero = usd(0)
            line = {'uid': self._new_id('line'), 'quantity': '1', 'item_type': 'CUSTOM_AMOUNT',
                    'base_price_money': paid, 'variation_total_price_money': paid, 'gross_sales_money': paid,
                    'total_tax_money': zero, 'total_discount_money': zero, 'total_money': paid,
                    'total_service_charge_money': zero}
            order.pop('discounts', None)
            order |= {'state': 'COMPLETED', 'line_items': [line], 'total_money': paid, 'total_discount_money': zero,
                      'net_amount_due_money': zero,
                      'net_amounts': order['net_amounts'] | {'total_money': paid, 'discount_money': zero}}
        else:
            order['state'] = 'CANCELED'
        self._touch(order)
        self._close(invoice, 'CANCELED')
        self._invoice_event(invoice, 'invoice.canceled', 'invoice.updated')
        return self._invoice_answer(invoice)

    def _close(self, invoice: dict, status: str) -> None:
        invoice['status'] = status
        invoice.pop('next_payment_amount_money', None)
        self._touch(invoice)

    def _delete_invoice(self, invoice_id: str, json: dict, params: dict) -> dict:
        invoice = self._get('invoices', invoice_id)
        if params.get('version') is not None:
            self._check_version(invoice, int(params['version']))
        if invoice['status'] != 'DRAFT':
            raise Refused(400, 'BAD_REQUEST', 'invoice.status')
        order = self._state['orders'][invoice['order_id']]
        order['state'] = 'CANCELED'
        self._touch(order)
        del self._state['invoices'][invoice_id]
        self._invoice_event(invoice, 'invoice.deleted')
        return {}

    # --- Payments and refunds (reads) ------------------------------------------------------------

    def _get_payment(self, payment_id: str, json: dict, params: dict) -> dict:
        return {'payment': _public(self._get('payments', payment_id))}

    def _get_refund(self, refund_id: str, json: dict, params: dict) -> dict:
        return {'refund': _public(self._get('refunds', refund_id))}

    def _list_refunds(self, json: dict, params: dict) -> dict:
        found = [item for item in reversed(self._state['refunds'].values())
                 if item['location_id'] == params.get('location_id', item['location_id'])]
        items, cursor = _page(found, params.get('limit'), params.get('cursor'), default=100, most=100)
        return _answer('refunds', [_public(item) for item in items], cursor)

    # --- Webhook subscriptions -------------------------------------------------------------------

    def _list_subscriptions(self, json: dict, params: dict) -> dict:
        found = [item for item in self._state['subscriptions'].values()
                 if item['enabled'] or params.get('include_disabled') == 'true']
        return _answer('subscriptions', [_public(item) for item in found])

    def _create_subscription(self, json: dict, params: dict) -> dict:
        data = json.get('subscription') or {}
        if not all(data.get(name) for name in ('name', 'event_types', 'notification_url')):
            raise Refused(400, 'BAD_REQUEST', 'subscription')

        def work() -> dict:
            now = self._stamp()
            item = {'id': self._new_id('wbhk'), 'name': data['name'], 'enabled': data.get('enabled', True),
                    'event_types': list(data['event_types']), 'notification_url': data['notification_url'],
                    'api_version': data.get('api_version', SQUARE_VERSION), 'signature_key': 'fake-signature-key',
                    'created_at': now, 'updated_at': now}
            self._state['subscriptions'][item['id']] = item
            return {'subscription': _public(item)}

        return self._once(json.get('idempotency_key'), 45, 'create_subscription', json, work)

    def _update_subscription(self, subscription_id: str, json: dict, params: dict) -> dict:
        item = self._get('subscriptions', subscription_id)
        item.update({name: value for name, value in (json.get('subscription') or {}).items() if name in (
            'name', 'enabled', 'event_types', 'notification_url', 'api_version')})
        item['updated_at'] = self._stamp()
        return {'subscription': {name: value for name, value in item.items() if name != 'signature_key'}}

    def _test_subscription(self, subscription_id: str, json: dict, params: dict) -> dict:
        item = self._get('subscriptions', subscription_id)
        if json.get('event_type') not in item['event_types']:
            raise Refused(400, 'BAD_REQUEST', 'event_type')
        payload = {'merchant_id': MERCHANT_ID, 'type': json['event_type'],
                   'event_id': str(uuid.uuid5(uuid.NAMESPACE_OID, f'event {self._number("evt")}')),
                   'created_at': self._stamp(), 'data': {'type': 'invoice', 'id': 'test', 'object': {}}}
        return {'notification_url': item['notification_url'], 'status_code': 200, 'passes_filter': True,
                'payload': payload}   # as production answers (2026-12-20), not as its reference says

    # --- Actors: the client ----------------------------------------------------------------------

    def pay(self, invoice_id: str, cents: int | None = None, *, tip_cents: int = 0, pending: bool = False) -> str:
        """Pay the next request (or `cents`); the payment id. `pending`: a bank payment until finish_payment()."""
        with self._world() as state:
            invoice = self._get('invoices', invoice_id)
            if invoice['status'] not in ('UNPAID', 'PARTIALLY_PAID'):
                raise Refused(400, 'BAD_REQUEST', 'invoice.status')
            open_cents = [request['computed_amount_money']['amount'] - request['total_completed_amount_money']['amount']
                          for request in invoice['payment_requests']]
            cents = next(amount for amount in open_cents if amount) if cents is None else cents
            if not 0 < cents <= sum(open_cents):
                raise Refused(400, 'INVALID_VALUE', 'amount_money')
            order, now = state['orders'][invoice['order_id']], self._stamp()
            payment = {'id': self._new_id('pay'), 'created_at': now, 'updated_at': now,
                       'amount_money': usd(cents), **({'tip_money': usd(tip_cents)} if tip_cents else {}),
                       'total_money': usd(cents + tip_cents), 'approved_money': usd(cents + tip_cents),
                       'status': 'PENDING' if pending else 'COMPLETED',
                       'source_type': 'BANK_ACCOUNT' if pending else 'CARD', 'location_id': invoice['location_id'],
                       'order_id': order['id'], 'customer_id': invoice['primary_recipient']['customer_id'],
                       'version_token': f'v{self._number("token")}'}
            state['payments'][payment['id']] = payment
            order.setdefault('tenders', []).append({
                'id': payment['id'], 'location_id': invoice['location_id'], 'transaction_id': order['id'],
                'created_at': now, 'amount_money': usd(cents + tip_cents), 'type': 'CARD',
                **({'tip_money': usd(tip_cents)} if tip_cents else {}), 'payment_id': payment['id']})
            if pending:
                invoice['status'] = 'PAYMENT_PENDING'
                self._touch(order)
                self._touch(invoice)
                self._invoice_event(invoice, 'invoice.updated')
            else:
                self._settle(invoice, order, cents)
            return payment['id']

    def finish_payment(self, payment_id: str, status: Literal['COMPLETED', 'FAILED'] = 'COMPLETED') -> None:
        with self._world() as state:
            payment = self._get('payments', payment_id)
            if payment['status'] != 'PENDING':
                raise Refused(400, 'BAD_REQUEST', 'payment.status')
            payment |= {'status': status, 'updated_at': self._stamp()}
            order = state['orders'][payment['order_id']]
            self._settle(self._invoice_of(order), order,
                         payment['amount_money']['amount'] if status == 'COMPLETED' else 0)

    def _settle(self, invoice: dict, order: dict, cents: int) -> None:
        """`cents` fill the requests in their order. A tip is never part of a request."""
        left = cents
        for request in invoice['payment_requests']:
            part = min(left, request['computed_amount_money']['amount']
                       - request['total_completed_amount_money']['amount'])
            request['total_completed_amount_money'] = usd(request['total_completed_amount_money']['amount'] + part)
            left -= part
        due = [request['computed_amount_money']['amount'] - request['total_completed_amount_money']['amount']
               for request in invoice['payment_requests']]
        paid = sum(item['total_completed_amount_money']['amount'] for item in invoice['payment_requests'])
        order['net_amount_due_money'] = usd(sum(due))
        if sum(due):
            invoice |= {'status': 'PARTIALLY_PAID' if paid else 'UNPAID',
                        'next_payment_amount_money': usd(next(amount for amount in due if amount))}
            self._touch(invoice)
        else:
            order['state'] = 'COMPLETED'
            self._close(invoice, 'PAID')
        self._touch(order)
        self._invoice_event(invoice, *(['invoice.payment_made'] if cents else []), 'invoice.updated')

    # --- Actors: the staff in the Square dashboard -----------------------------------------------

    def refund(self, payment_id: str, cents: int, status: Literal['COMPLETED', 'PENDING'] = 'COMPLETED') -> str:
        """The refund id. A deposit can be refunded only after the invoice is canceled."""
        with self._world() as state:
            payment = self._get('payments', payment_id)
            order = state['orders'][payment['order_id']]
            invoice = self._invoice_of(order)
            if payment['status'] != 'COMPLETED' or invoice['status'] not in ('PAID', 'CANCELED', 'FAILED',
                                                                             'PARTIALLY_REFUNDED'):
                raise Refused(400, 'REFUND_DECLINED', 'payment_id')
            taken = sum(state['refunds'][refund_id]['amount_money']['amount']
                        for refund_id in payment.get('refund_ids', ())
                        if state['refunds'][refund_id]['status'] in ('COMPLETED', 'PENDING'))
            if not 0 < cents <= payment['total_money']['amount'] - taken:
                raise Refused(400, 'REFUND_AMOUNT_INVALID', 'amount_money')
            now = self._stamp()
            back = {'id': self._new_id('ord'), 'location_id': payment['location_id'], 'state': 'COMPLETED',
                    'version': 0, 'returns': [{'uid': self._new_id('ret'), 'source_order_id': order['id']}],
                    'total_money': usd(0), 'created_at': now, 'updated_at': now}
            state['orders'][back['id']] = back
            refund = {'id': self._new_id('ref'), 'status': status, 'amount_money': usd(cents),
                      'payment_id': payment_id, 'order_id': back['id'], 'location_id': payment['location_id'],
                      'created_at': now, 'updated_at': now}
            state['refunds'][refund['id']] = refund
            payment['refund_ids'] = payment.get('refund_ids', []) + [refund['id']]
            self._event('refund.created', 'refund', refund)
            if status == 'COMPLETED':
                self._refunded(refund, payment, invoice)
            return refund['id']

    def finish_refund(self, refund_id: str, status: Literal['COMPLETED', 'REJECTED', 'FAILED'] = 'COMPLETED') -> None:
        with self._world() as state:
            refund = self._get('refunds', refund_id)
            if refund['status'] != 'PENDING':
                raise Refused(400, 'BAD_REQUEST', 'refund.status')
            refund |= {'status': status, 'updated_at': self._stamp()}
            payment = state['payments'][refund['payment_id']]
            if status == 'COMPLETED':
                self._refunded(refund, payment, self._invoice_of(state['orders'][payment['order_id']]))
            else:
                self._event('refund.updated', 'refund', refund)

    def _refunded(self, refund: dict, payment: dict, invoice: dict) -> None:
        """The completed amounts of the requests do not go down (DESIGN N6: only completed refunds count here)."""
        before = payment.get('refunded_money', usd(0))['amount']
        payment |= {'refunded_money': usd(before + refund['amount_money']['amount']), 'updated_at': self._stamp()}
        payments = [item for item in self._state['payments'].values()
                    if item['order_id'] == invoice['order_id'] and item['status'] == 'COMPLETED']
        whole = all(item.get('refunded_money', usd(0)) == item['total_money'] for item in payments)
        self._close(invoice, 'REFUNDED' if whole else 'PARTIALLY_REFUNDED')
        self._event('refund.updated', 'refund', refund)
        self._invoice_event(invoice, 'invoice.refunded', 'invoice.updated')

    def book_by_hand(self, customer_id: str, start: datetime, *, team_id: str = 'TM_ANN', minutes: int = 60,
                     service_id: str = 'SVC_NOTARY', **fields) -> str:
        """The staff books in the Square app."""
        with self._world():
            version = self._service(service_id, '')['version']
            return self._new_booking({
                'customer_id': customer_id, 'location_id': DEFAULT_LOCATION, 'location_type': 'BUSINESS_LOCATION',
                'start_at': _utc_text(start), 'appointment_segments': [{
                    'service_variation_id': service_id, 'service_variation_version': version,
                    'team_member_id': team_id, 'duration_minutes': minutes}], **fields},
                source='FIRST_PARTY_MERCHANT')['id']

    def change_by_hand(self, booking_id: str, *, start: datetime | None = None, status: str = '', team_id: str = '',
                       address: dict | None = None, minutes: int = 0) -> None:
        """The staff changes it in the Square app."""
        with self._world():
            booking = self._get('bookings', booking_id)
            changes = {'start_at': _utc_text(start) if start else '', 'status': status, 'address': address}
            if team_id or minutes:
                new = {'team_member_id': team_id, 'duration_minutes': minutes}
                changes['appointment_segments'] = [segment | {name: value for name, value in new.items() if value}
                                                   for segment in booking['appointment_segments']]
            self._change_booking(booking, **{name: value for name, value in changes.items() if value})

    def set_quirk(self, name: str, value) -> None:
        with self._world() as state:
            state['quirks'][name] = value

    def make_customer(self, **fields) -> str:
        """A profile made by hand; its fields are Square's names."""
        with self._world():
            self._check_customer(fields)
            customer = self._new_customer(fields) | {'creation_source': 'DIRECTORY'}
            self._state['customers'][customer['id']] = customer
            self._event('customer.created', 'customer', customer)
            return customer['id']

    def make_manual(self, customer_id: str, *, location_id: str = DEFAULT_LOCATION,
                    lines: Collection[tuple[str, int, int]] = (('Consultation', 1, 10000),),
                    deposit_cents: int = 0, draft: bool = False, **fields) -> str:
        """An invoice made by hand, `lines` as (name, quantity, unit cents); `fields` replace invoice fields."""
        with self._world():
            order = self._new_order({'location_id': location_id, 'customer_id': customer_id,
                                     'line_items': _manual_lines(lines)})
            due = (self.now() + timedelta(days=7)).date().isoformat()
            requests = [{'request_type': 'BALANCE', 'due_date': due}]
            if deposit_cents:
                requests.insert(0, {'request_type': 'DEPOSIT', 'due_date': due,
                                    'fixed_amount_requested_money': usd(deposit_cents)})
            invoice = self._new_invoice({
                'order_id': order['id'], 'primary_recipient': {'customer_id': customer_id},
                'delivery_method': 'EMAIL', 'title': 'Invoice', 'accepted_payment_methods': {'card': True},
                'payment_requests': requests, **fields}, member='TM_FAKE')
            if not draft:
                self._publish(invoice)
            return invoice['id']

    def edit_draft(self, invoice_id: str, *, lines: Collection[tuple[str, int, int]] | None = None,
                   customer_id: str = '', payment_requests: list[dict] | None = None, **fields) -> None:
        """Somebody edits a draft: its lines, its recipient (a new snapshot), its requests or any field."""
        with self._world() as state:
            invoice = self._get('invoices', invoice_id)
            if invoice['status'] != 'DRAFT':
                raise Refused(400, 'BAD_REQUEST', 'invoice.status')
            order = state['orders'][invoice['order_id']]
            if lines is not None:
                order.pop('discounts', None)
                order |= self._priced(order | {'line_items': _manual_lines(lines), 'discounts': []})
                self._touch(order)
            if lines is not None or payment_requests:
                given = payment_requests or [
                    {name: value for name, value in item.items() if name in (
                        'uid', 'request_type', 'due_date', 'fixed_amount_requested_money', 'percentage_requested')}
                    for item in invoice['payment_requests']]
                invoice['payment_requests'] = self._requests(given, order['total_money']['amount'])
            if customer_id:
                invoice['primary_recipient'] = self._recipient(customer_id)
            invoice.update(fields)
            self._touch(invoice)
            self._invoice_event(invoice, 'invoice.updated')

    def publish_in_dashboard(self, invoice_id: str) -> None:
        with self._world():
            self._publish(self._get('invoices', invoice_id))

    def cancel_in_dashboard(self, invoice_id: str) -> None:
        with self._world():
            self._cancel_invoice(invoice_id, {'version': self._get('invoices', invoice_id)['version']}, {})

    def fail_invoice(self, invoice_id: str) -> None:
        """Square stops an invoice for suspicious activity."""
        with self._world():
            invoice = self._get('invoices', invoice_id)
            self._close(invoice, 'FAILED')
            self._invoice_event(invoice, 'invoice.updated')

    def edit_customer(self, customer_id: str, **fields) -> None:
        """The snapshots on invoices stay as they are."""
        with self._world():
            customer = self._get('customers', customer_id)
            self._check_customer(fields)
            customer.update(fields)
            self._touch(customer)

    def delete_customer(self, customer_id: str) -> None:
        with self._world() as state:
            self._event('customer.deleted', 'customer', self._get('customers', customer_id))
            del state['customers'][customer_id]

    def merge_customers(self, a: str, b: str) -> str:
        """A new profile; both old ones are gone and can not be read. Invoices follow, orders do not."""
        with self._world() as state:
            old = [self._get('customers', a), self._get('customers', b)]
            merged = self._new_customer(old[1] | old[0])
            extra = {'event_context': {'merge': {'from_customer_ids': [a, b], 'to_customer_id': merged['id']}}}
            for invoice in state['invoices'].values():
                if invoice.get('primary_recipient', {}).get('customer_id') in (a, b):
                    invoice['primary_recipient']['customer_id'] = merged['id']
            self._event('customer.created', 'customer', merged, extra=extra)
            for customer in old:
                self._event('customer.deleted', 'customer', customer, extra=extra)
                del state['customers'][customer['id']]
            return merged['id']

    # --- Webhooks --------------------------------------------------------------------------------

    def emit(self, *, order: Literal['sent', 'reversed', 'random'] = 'sent', duplicate: bool = False,
             drop: Collection[str] = (), seed: int = 0, key: bytes | None = None, url: str | None = None
             ) -> list[WebhookRequest]:
        """The signed webhooks of everything that happened since the last emit(). `drop` names event types."""
        with self._world() as state:
            bodies, state['events'] = [item for item in state['events'] if item['type'] not in drop], []
        key = flags.webhook_key() if key is None else key
        url = flags.webhook_url() if url is None else url
        sent = [self._webhook(body, key, url, retry=False) for body in bodies]
        if duplicate:
            sent += [self._webhook(body, key, url, retry=True) for body in bodies]
        if order == 'reversed':
            sent.reverse()
        elif order == 'random':
            random.Random(seed).shuffle(sent)
        return sent

    def _webhook(self, data: dict, key: bytes, url: str, *, retry: bool) -> WebhookRequest:
        body = jsonlib.dumps(data).encode()
        headers = {'Content-Type': 'application/json', 'x-square-hmacsha256-signature': signature.sign(key, url, body),
                   'square-environment': flags.environment().capitalize(),
                   'square-initial-delivery-timestamp': data['created_at']}
        if retry:
            headers |= {'square-retry-number': '1', 'square-retry-reason': 'http_timeout'}
        return WebhookRequest(data['event_id'], data['type'], url, body, headers)


def _manual_lines(lines: Collection[tuple[str, int, int]]) -> list[dict]:
    return [{'name': name, 'quantity': str(quantity), 'base_price_money': usd(cents)}
            for name, quantity, cents in lines]


def _fault_error(op: str, fault: dict):
    kind = fault['kind']
    if kind == 'timeout':
        return SquareUnknown('TIMEOUT', op=op)
    if kind == 'connection':
        return SquareTransient('CONNECT', op=op) if fault['when'] == 'before' else SquareUnknown('NETWORK', op=op)
    status, _, code = kind.partition(':')
    code = code or {'401': 'UNAUTHORIZED', '429': 'RATE_LIMITED', '500': 'INTERNAL_SERVER_ERROR'}.get(status, '')
    return error_from(op, int(status), {'errors': [{'category': 'API_ERROR', 'code': code}]})


ID = r'([A-Za-z0-9_:-]+)'
# method, path, handler, changes the store
ROUTES = (
    ('POST', '/oauth2/token/status', '_token_status', False),
    ('GET', '/v2/locations', '_list_locations', False),
    ('POST', '/v2/customers/search', '_search_customers', False),
    ('POST', '/v2/customers', '_create_customer', True),
    ('GET', f'/v2/customers/{ID}', '_get_customer', False),
    ('PUT', f'/v2/customers/{ID}', '_update_customer', True),
    ('GET', '/v2/bookings/business-booking-profile', '_booking_profile', False),
    ('GET', '/v2/bookings/team-member-booking-profiles', '_list_team_profiles', False),
    ('POST', '/v2/bookings/availability/search', '_search_availability', False),
    ('POST', '/v2/catalog/search-catalog-items', '_list_services', False),
    ('GET', f'/v2/team-members/{ID}', '_get_team_member', False),
    ('GET', '/v2/bookings', '_list_bookings', False),
    ('POST', '/v2/bookings', '_create_booking', True),
    ('GET', f'/v2/bookings/{ID}', '_get_booking', False),
    ('PUT', f'/v2/bookings/{ID}', '_update_booking', True),
    ('POST', f'/v2/bookings/{ID}/cancel', '_cancel_booking', True),
    ('POST', '/v2/orders/calculate', '_calculate_order', False),
    ('POST', '/v2/orders/search', '_search_orders', False),
    ('POST', '/v2/orders/batch-retrieve', '_batch_orders', False),
    ('POST', '/v2/orders', '_create_order', True),
    ('GET', f'/v2/orders/{ID}', '_get_order', False),
    ('PUT', f'/v2/orders/{ID}', '_update_order', True),
    ('POST', '/v2/invoices/search', '_search_invoices', False),
    ('POST', '/v2/invoices', '_create_invoice', True),
    ('GET', f'/v2/invoices/{ID}', '_get_invoice', False),
    ('POST', f'/v2/invoices/{ID}/publish', '_publish_invoice', True),
    ('POST', f'/v2/invoices/{ID}/cancel', '_cancel_invoice', True),
    ('DELETE', f'/v2/invoices/{ID}', '_delete_invoice', True),
    ('GET', f'/v2/payments/{ID}', '_get_payment', False),
    ('GET', '/v2/refunds', '_list_refunds', False),
    ('GET', f'/v2/refunds/{ID}', '_get_refund', False),
    ('GET', '/v2/webhooks/subscriptions', '_list_subscriptions', False),
    ('POST', '/v2/webhooks/subscriptions', '_create_subscription', True),
    ('PUT', f'/v2/webhooks/subscriptions/{ID}', '_update_subscription', True),
    ('POST', f'/v2/webhooks/subscriptions/{ID}/test', '_test_subscription', True),
)

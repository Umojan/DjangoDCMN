"""The checks of manage.py square_check (DESIGN §8.3).

Reads only in Square; the one write is the location cache. A check carries codes and counts: never a token, a key,
an email, a name or a full merchant id.
"""

import json
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Literal
from urllib.parse import urlsplit

from django.apps import apps
from django.core.cache import cache
from django.db import connection
from django.db.models import Count
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from crm import schema, schema_spec
from crm.alerts import BEAT_HEARTBEAT_KEY, BEAT_STALE_AFTER_S
from quotes.flags import PII_HASH_SALT_MIN, pii_hash_salt

from . import flags, locations
from .messages import checks as messages
from .models import Invoice, PriceItem, SquareEvent
from .pricing import business_today
from .square import signature, transport
from .square.client import SquareClient, client
from .square.types import SquareAuth, SquareCircuitOpen, SquareError, WriteBlocked
from .zoho_port import demo_mode

State = Literal['PASS', 'FAIL', 'WARN', 'SKIP']

EVENT_TYPES = (
    'invoice.created', 'invoice.published', 'invoice.updated', 'invoice.payment_made',
    'invoice.scheduled_charge_failed', 'invoice.canceled', 'invoice.refunded', 'invoice.deleted', 'refund.created',
    'refund.updated', 'customer.created', 'customer.deleted', 'booking.created', 'booking.updated',
)
SCOPES = frozenset({   # of an OAuth token; a personal one has none
    'MERCHANT_PROFILE_READ', 'CUSTOMERS_READ', 'CUSTOMERS_WRITE', 'ORDERS_READ', 'ORDERS_WRITE', 'INVOICES_READ',
    'INVOICES_WRITE', 'PAYMENTS_READ',
})
CARDS = 'CREDIT_CARD_PROCESSING'
NOBODY = 'DCMN-CHECK-NOBODY'   # a customer that does not exist
EXPIRES_SOON = timedelta(days=14)
WEBHOOK_WAIT_S = 15
EVENT_LATE = timedelta(minutes=10)


@dataclass(frozen=True)
class Check:
    name: str
    state: State
    code: str
    hint: str


def run_checks(*, webhook_test: bool) -> list[Check]:
    return [*_config(), *_flags(), *_square(webhook_test=webhook_test), _signature(),
            Check('plan', 'WARN', 'not_checkable', messages.PLAN), *_zoho(), *_jobs()]


# --- Settings ---------------------------------------------------------------------------------------

def _config() -> Iterator[Check]:
    environment = flags.environment()
    if environment == 'fake':
        yield Check('config', 'SKIP', 'fake', messages.FAKE)
        return
    if not environment:
        yield Check('config', 'FAIL', 'environment', messages.ENVIRONMENT_BAD)
    values = {
        'SQUARE_ACCESS_TOKEN': flags.square_token(), 'SQUARE_LOCATION_IDS': flags.location_ids(),
        'SQUARE_WEBHOOK_URL': flags.webhook_url(), 'SQUARE_WEBHOOK_SIGNATURE_KEY': flags.webhook_key(),
        'PII_HASH_SALT': len(pii_hash_salt()) >= PII_HASH_SALT_MIN,
    }
    for name, value in values.items():
        if not value:
            yield Check('config', 'FAIL', 'missing', messages.ENV_MISSING.format(name=name))
    if flags.webhook_url() and not webhook_url_ok():
        yield Check('config', 'FAIL', 'webhook_url', messages.URL_BAD.format(path=webhook_path()))
    present = ', '.join(name for name, value in values.items() if value)
    if environment and present:
        yield Check('config', 'PASS', 'present', messages.ENV_PRESENT.format(environment=environment, names=present))


def webhook_path() -> str:
    return reverse('billing_square_webhook')


def webhook_url_ok() -> bool:
    """The URL Square signs: ours, and character by character the one of the subscription."""
    try:
        parts = urlsplit(flags.webhook_url())
    except ValueError:
        return False
    return (parts.scheme == 'https' and bool(parts.netloc) and parts.path == webhook_path()
            and not parts.query and not parts.fragment)


def _flags() -> Iterator[Check]:
    mode, reason = flags.effective_mode(), flags.mode_reason()
    refused = reason in ('not_configured', 'bad_config', 'fake_not_allowed')
    yield Check('flags', 'FAIL' if refused else 'PASS', mode, messages.MODE.format(reason=reason))
    if mode == 'off':
        yield Check('flags', 'SKIP', 'worker', messages.WORKER_OFF)
    elif flags.worker_hash_matches():
        yield Check('flags', 'PASS', 'worker', messages.WORKER_SAME)
    else:
        yield Check('flags', 'FAIL', 'config_split', messages.WORKER_DIFFERENT)


# --- Square -----------------------------------------------------------------------------------------

def _square(*, webhook_test: bool) -> Iterator[Check]:
    square = client('ops')
    later: list[tuple[str, Callable[[SquareClient], Iterator[Check]]]] = [
        ('locations', _locations), ('version', _version), ('reads', _reads), ('calculate', _calculate),
        ('webhook', _webhook)]
    names = ['token', 'environment', *(name for name, _ in later)]
    try:
        answer = square.token_status()
    except WriteBlocked as exc:
        for name in names:
            yield Check(name, 'SKIP', exc.code, messages.NOT_CONNECTED.format(code=exc.code))
    except SquareAuth as exc:
        yield Check('token', 'FAIL', exc.code, messages.TOKEN_REFUSED)
        yield Check('environment', 'FAIL', str(exc.http_status or ''),
                    messages.WRONG_ENVIRONMENT.format(environment=flags.environment()))
        for name in names[2:]:
            yield Check(name, 'SKIP', 'no_access', messages.NO_ACCESS)
    except SquareError as exc:
        yield _failed('token', exc)
        for name in names[1:]:
            yield Check(name, 'SKIP', 'no_answer', messages.NOT_CONNECTED.format(code=exc.code))
    else:
        yield from _token(answer)
        yield Check('environment', 'PASS', 'token_accepted',
                    messages.ENVIRONMENT_OK.format(environment=flags.environment()))
        for name, check in later:
            try:
                yield from check(square)
            except SquareError as exc:
                yield _failed(name, exc)
        if webhook_test:
            try:
                yield _webhook_test(square)
            except SquareError as exc:
                yield _failed('webhook_test', exc)
        else:
            yield Check('webhook_test', 'SKIP', 'not_asked', messages.TEST_SKIPPED)


def _failed(name: str, exc: SquareError) -> Check:
    hint = messages.CIRCUIT if isinstance(exc, SquareCircuitOpen) else messages.SQUARE_ERROR.format(op=exc.op)
    return Check(name, 'FAIL', exc.code, hint)


def _token(answer: dict) -> Iterator[Check]:
    scopes, expires = set(answer.get('scopes') or ()), str(answer.get('expires_at') or '')
    at = parse_datetime(expires) if expires else None
    if scopes and SCOPES - scopes:
        yield Check('token', 'FAIL', 'scopes', messages.TOKEN_SCOPES.format(scopes=', '.join(sorted(SCOPES - scopes))))
    soon = bool(expires) and (at is None or at - timezone.now() < EXPIRES_SOON)
    expiry = messages.TOKEN_EXPIRES.format(day=expires[:10]) if expires else messages.TOKEN_NO_EXPIRY
    yield Check('token', 'WARN' if soon else 'PASS', 'expires_soon' if soon else 'accepted',
                messages.TOKEN_OK.format(merchant=str(answer.get('merchant_id') or '')[-4:], expiry=expiry))


def _version(square: SquareClient) -> Iterator[Check]:
    """After `locations`: the token status answers without a Square-Version."""
    got = square.square_version
    same = got == transport.SQUARE_VERSION
    hint = messages.VERSION_OK if same else messages.VERSION_BAD
    yield Check('version', 'PASS' if same else 'FAIL', 'same' if same else 'other',
                hint.format(got=got or 'no version', version=transport.SQUARE_VERSION))


def _locations(square: SquareClient) -> Iterator[Check]:
    every = square.list_locations()
    cache.set(locations.CACHE_KEY.format(environment=flags.environment()), [asdict(item) for item in every],
              locations.CACHE_S)
    found, usable = {item.id: item for item in every}, 0
    for location_id in flags.location_ids():
        item = found.get(location_id)
        if item is None:
            yield Check('locations', 'FAIL', 'unknown', messages.LOCATION_MISSING.format(id=location_id))
        elif (item.status, item.currency, item.country) != ('ACTIVE', 'USD', 'US'):
            yield Check('locations', 'FAIL', 'not_usable', messages.LOCATION_BAD.format(
                id=location_id, status=item.status, currency=item.currency, country=item.country))
        else:
            usable += 1
            if CARDS not in item.capabilities:
                yield Check('locations', 'WARN', 'no_cards', messages.LOCATION_NO_CARDS.format(id=location_id))
    yield Check('locations', 'PASS' if usable else 'FAIL', 'usable', messages.LOCATIONS_OK.format(count=usable))


def _reads(square: SquareClient) -> Iterator[Check]:
    ids = flags.location_ids()
    calls: list[Callable[[], object]] = [lambda: square.search_customers(reference_id=NOBODY)]
    calls += [lambda location_id=location_id: square.search_invoices(location_id=location_id, limit=1)
              for location_id in ids]
    calls += [lambda: square.search_orders(customer_id=NOBODY, location_id=ids[0]),
              lambda: square.list_refunds(location_id=ids[0], limit=1)] if ids else []
    failed = False
    for call in calls:
        try:
            call()
        except SquareError as exc:
            failed = True
            yield _failed('reads', exc)
    if not failed and ids:
        yield Check('reads', 'PASS', 'readable', messages.READS_OK)


def _calculate(square: SquareClient) -> Iterator[Check]:
    for location_id in flags.location_ids()[:1]:
        order = square.calculate_order({'location_id': location_id, 'line_items': [
            {'name': 'DCMN check', 'quantity': '1', 'base_price_money': {'amount': 100, 'currency': 'USD'}}]})
        same = order.total_cents == 100
        yield Check('calculate', 'PASS' if same else 'FAIL', 'same' if same else 'other_total',
                    messages.CALCULATE_OK if same else messages.CALCULATE_BAD.format(cents=order.total_cents))


# --- Webhook ----------------------------------------------------------------------------------------

def enabled_on_our_url(subscriptions: list[dict]) -> list[dict]:
    return [item for item in subscriptions
            if item.get('enabled') and flags.webhook_url() and item.get('notification_url') == flags.webhook_url()]


def _webhook(square: SquareClient) -> Iterator[Check]:
    ours = enabled_on_our_url(square.list_subscriptions())
    if len(ours) != 1:
        yield Check('webhook', 'FAIL', 'two' if ours else 'none',
                    messages.WEBHOOK_TWO if ours else messages.WEBHOOK_NONE)
        return
    events, version = ours[0].get('event_types') or [], str(ours[0].get('api_version') or '')
    missing = [name for name in EVENT_TYPES if name not in events]
    if missing:
        yield Check('webhook', 'FAIL', 'events', messages.WEBHOOK_EVENTS.format(events=', '.join(missing)))
    if version != transport.SQUARE_VERSION:
        yield Check('webhook', 'FAIL', 'version', messages.WEBHOOK_VERSION.format(
            got=version or 'no version', version=transport.SQUARE_VERSION))
    if not missing and version == transport.SQUARE_VERSION:
        yield Check('webhook', 'PASS', 'subscribed', messages.WEBHOOK_OK.format(
            id=str(ours[0].get('id'))[-6:], count=len(events), version=version))


def _webhook_test(square: SquareClient) -> Check:
    ours = enabled_on_our_url(square.list_subscriptions())
    if len(ours) != 1:
        return Check('webhook_test', 'SKIP', 'no_subscription', messages.WEBHOOK_NONE)
    result = square.test_subscription(str(ours[0]['id']), 'invoice.updated')
    status = result.get('status_code')
    if status and not 200 <= int(status) < 300:
        return Check('webhook_test', 'FAIL', f'HTTP_{status}', messages.TEST_REFUSED.format(status=status))
    event_id = _event_id(result.get('payload'))
    for second in range(WEBHOOK_WAIT_S + 1):
        if second:
            time.sleep(1)
        if event_id and SquareEvent.objects.filter(event_id=event_id).exists():
            return Check('webhook_test', 'PASS', 'arrived', messages.TEST_OK)
    return Check('webhook_test', 'FAIL', 'not_arrived', messages.TEST_LOST.format(seconds=WEBHOOK_WAIT_S))


def _event_id(payload) -> str:
    """Production sends the event itself, the API reference shows it as text."""
    try:
        return str((payload if isinstance(payload, dict) else json.loads(payload))['event_id'])
    except (KeyError, TypeError, ValueError):
        return ''


def _signature() -> Check:
    key, url, body = flags.webhook_key(), flags.webhook_url(), b'{"type":"dcmn.check"}'
    if not key or not url:
        return Check('signature', 'FAIL', 'missing', messages.SIGNATURE_NONE)
    good = signature.verify(key, url, body, signature.sign(key, url, body))
    return Check('signature', 'PASS' if good else 'FAIL', 'round_trip',
                 messages.SIGNATURE_OK if good else messages.SIGNATURE_BAD)


# --- Our side ---------------------------------------------------------------------------------------

def _tables_missing() -> list[str]:
    here = set(connection.introspection.table_names())
    return sorted(model._meta.db_table for model in apps.get_app_config('billing').get_models()
                  if model._meta.db_table not in here)


def _zoho() -> Iterator[Check]:
    if demo_mode():
        yield Check('zoho', 'SKIP', 'demo', messages.ZOHO_DEMO)
        return
    known = 0
    for module in flags.MODULES:
        specs = schema_spec.SQUARE_CONTACT_FIELDS if module == 'Contacts' else schema_spec.SQUARE_FIELDS
        fields = schema.get_fields(module)
        if fields is None:
            yield Check('zoho', 'WARN', 'no_metadata', messages.ZOHO_UNKNOWN.format(module=module))
            continue
        missing = [spec.api_name for spec in specs if spec.api_name not in fields]
        known += len(specs) - len(missing)
        if missing:
            yield Check('zoho', 'FAIL', 'fields_missing', messages.ZOHO_MISSING.format(
                module=module, fields=', '.join(missing)))
    if known == square_field_count():
        yield Check('zoho', 'PASS', 'fields', messages.ZOHO_OK.format(count=known))


def square_field_count() -> int:
    return (len(flags.MODULES) - 1) * len(schema_spec.SQUARE_FIELDS) + len(schema_spec.SQUARE_CONTACT_FIELDS)


def _jobs() -> Iterator[Check]:
    missing = _tables_missing()
    if missing:
        yield Check('jobs', 'FAIL', 'tables', messages.TABLES_MISSING.format(tables=', '.join(missing)))
        yield Check('prices', 'SKIP', 'tables', messages.TABLES_MISSING.format(tables=', '.join(missing)))
        return
    beat = cache.get(BEAT_HEARTBEAT_KEY)
    fresh = beat is not None and time.time() - float(beat) <= BEAT_STALE_AFTER_S
    yield Check('jobs', 'PASS' if fresh else 'FAIL', 'beat', messages.BEAT_OK if fresh else messages.BEAT_STALE)
    events = SquareEvent.objects.filter(environment=flags.environment())
    late = events.filter(state='new', received_at__lt=timezone.now() - EVENT_LATE).count()
    if late and flags.enabled():
        yield Check('jobs', 'FAIL', 'events_late', messages.EVENTS_STUCK.format(count=late))
    elif late:
        yield Check('jobs', 'WARN', 'events_stored', messages.EVENTS_STORED.format(count=late))
    else:
        yield Check('jobs', 'PASS', 'events', messages.EVENTS_OK)
    dead = events.filter(state='dead').count()
    if dead:
        yield Check('jobs', 'WARN', 'events_dead', messages.EVENTS_DEAD.format(count=dead))
    invoices = Invoice.objects.filter(environment=flags.environment())
    stages = invoices.order_by().values_list('stage').annotate(Count('pk'))
    counts = ', '.join(f'{stage} {count}' for stage, count in sorted(stages)) or messages.NO_STAGES
    yield Check('jobs', 'PASS', 'stages', messages.STAGES.format(counts=counts))
    yield _prices()


def _prices() -> Check:
    """Never FAIL: without approved prices a manager can still type fees and other charges."""
    today = business_today()
    items = PriceItem.objects.exclude(amount_cents=None)
    approved = list(items.filter(approved=True))
    offered = sum(item.offered(today) for item in approved)
    return Check('prices', 'PASS' if offered else 'WARN', 'offered' if offered else 'none_offered',
                 messages.PRICES.format(offered=offered, approved=len(approved),
                                        unapproved=items.filter(approved=False).count(),
                                        expired=items.filter(valid_to__lt=today).count()))

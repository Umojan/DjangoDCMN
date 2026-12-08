"""Beat jobs that heal lost events and runs (DESIGN §4.3).

They never sleep, make at most 40 Square calls per run, look at the circuit before each item and claim a row
before they queue it, so a backlog does not grow.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMessage
from django.db.models import F, Q
from django.utils import timezone

from crm import zoho
from crm.alerts import SUBJECT_PREFIX, alert_ops, scrub

from .. import audit, customers, flags, locations, send, slots, states, sync, zoho_sync
from ..models import IN_FLIGHT_STAGES, Invoice, InvoiceAction, InvoiceLine, OrderAccount, SquareEvent
from ..money import fmt
from ..pricing import business_today
from ..square import transport
from ..square.client import circuit_is_open
from ..square.types import SquareAuth, SquareError, SquarePermanent, SquareTransient, WriteBlocked
from ..zoho_port import get_port
from .events import apply_square_event
from .send import cleanup_invoice, process_invoice
from .zoho import sync_account

logger = logging.getLogger(__name__)

MUTEX_KEY = 'billing:mutex:{name}'
MAX_CALLS = 40
CLAIM = timedelta(minutes=5)
BATCH = 20
STALE_DRAFT = timedelta(hours=24)
OPEN_EVERY = timedelta(minutes=30)
RECENT = timedelta(hours=24)
RECENT_EVERY = timedelta(minutes=10)
PENDING_EVERY = timedelta(hours=24)
UNKNOWN_MAX, UNKNOWN_CALLS = 5, 4

SWEEP_KEY = 'billing:sweep:{environment}'
SWEEP_KEEP_S = 20 * 3600
SWEEP_DAYS = 180
SWEEP_CLOSED_DAYS = 60
SWEEP_FRESH = timedelta(hours=6)
SWEEP_PAGE = 50
SWEEP_AGAIN_S, SWEEP_TROUBLE_S = 10, 120
SWEEP_FAILURES = 30
COMPARE_CALLS = 2
DAY = timedelta(hours=24)
TWO_OPEN = timedelta(minutes=10)
LEADS_MAX = 20
LIST_MAX = 20


class CallCounter:
    """A client that counts what it is asked."""

    def __init__(self, client):
        self.client, self.calls = client, 0

    def __getattr__(self, name):
        value = getattr(self.client, name)
        if callable(value):
            self.calls += 1
        return value


@contextmanager
def _mutex(name: str, seconds: int) -> Iterator[bool]:
    key = MUTEX_KEY.format(name=name)
    mine = cache.add(key, 1, seconds)
    try:
        yield mine
    finally:
        if mine:
            cache.delete(key)


# --- Tick -------------------------------------------------------------------------------------------

@shared_task(name='billing.tasks.tick', soft_time_limit=50, time_limit=60)
def tick() -> str:
    """Beat, every 60 s: expired leases and everything that is due."""
    if not flags.enabled():
        return 'skipped'
    with _mutex('tick', 60) as mine:
        if not mine:
            return 'busy'
        flags.publish_worker_hash()
        if flags.effective_mode() == 'off':
            return 'off'
        with slots.take() as free:
            if not free:
                return 'no_slot'   # the next tick is a minute away
            _settle_reservations()
            jobs = [*_due_invoices(), *_due_events(), *((sync_account, pk) for pk in zoho_sync.claim_due())]
            _discard_drafts()
    # Outside the slot: eager Celery runs the jobs here.
    for task, row_id in jobs:
        try:
            task.delay(row_id)
        except Exception:   # the broker is down: the claim ends and the next tick tries again
            logger.exception('billing_tick_not_queued task=%s id=%s', task.name, row_id)
    return f'queued {len(jobs)}'


def _past(name: str) -> Q:
    return Q(**{f'{name}__isnull': True}) | Q(**{f'{name}__lte': timezone.now()})


def _due_invoices() -> list[tuple]:
    """Sends, cleanups, and published invoices that have no link yet."""
    rows = Invoice.objects.filter(_past('lease_until'), environment=flags.environment(), source='dcmn', mode='live')
    due = list(rows.filter(_past('next_attempt_at'), stage__in=('queued', 'sending', 'cleanup'))
               .order_by(F('next_attempt_at').asc(nulls_first=True), 'pk')[:BATCH])
    due += rows.filter(stage='published', next_attempt_at__lte=timezone.now()).order_by('next_attempt_at')[:BATCH]
    Invoice.objects.filter(pk__in=[row.pk for row in due]).update(next_attempt_at=timezone.now() + CLAIM)
    return [(cleanup_invoice if row.stage == 'cleanup' else process_invoice, row.pk) for row in due]


def _due_events() -> list[tuple]:
    rows = SquareEvent.objects.filter(
        _past('lease_until'), _past('next_at'), state__in=('new', 'retry', 'working'),
        environment=flags.environment())
    due = list(rows.order_by('received_at', 'pk').values_list('pk', flat=True)[:BATCH])
    SquareEvent.objects.filter(pk__in=due).update(next_at=timezone.now() + CLAIM)
    return [(apply_square_event, pk) for pk in due]


def _discard_drafts() -> None:
    old = Invoice.objects.filter(source='dcmn', stage='building', updated_at__lt=timezone.now() - STALE_DRAFT)
    for invoice in old.order_by('pk')[:BATCH]:
        try:
            states.move(invoice, 'discarded', expected={'building'})
        except states.StageConflict:
            continue
        audit.record('discarded', caller='system', actor=audit.SYSTEM, invoice=invoice, data={'code': 'stale'})


def _settle_reservations() -> None:
    """CreateCustomer calls whose answer was lost, of invoices that are not being sent any more."""
    if not transport.configured():
        return
    for link in customers.stale_reservations(limit=3):
        try:
            customers.settle(link, sync.reader())
        except SquareError as exc:
            logger.warning('billing_reservation_not_settled link=%s code=%s', link.pk, exc.code)
            return


# --- Reconcile --------------------------------------------------------------------------------------

@shared_task(name='billing.tasks.reconcile_invoices', soft_time_limit=110, time_limit=120)
def reconcile_invoices() -> str:
    """Beat, every 10 minutes: unknown, open and recently published invoices."""
    if not flags.enabled():
        return 'skipped'
    if flags.effective_mode() == 'off' or not transport.configured():
        return 'off'
    with _mutex('reconcile', 120) as mine:
        if not mine:
            return 'busy'
        with slots.take() as free:
            return _reconcile() if free else slots.put_back(reconcile_invoices)


def _reconcile() -> str:
    client = CallCounter(sync.reader())
    unknown = Invoice.objects.select_related('account').filter(environment=flags.environment(), stage='unknown')
    for invoice in unknown.order_by('updated_at')[:UNKNOWN_MAX]:
        if circuit_is_open():
            return 'circuit'
        send.resolve_unknown(invoice)
        client.calls += UNKNOWN_CALLS
    done = 0
    for invoice in _stale_invoices()[:MAX_CALLS]:
        if client.calls >= MAX_CALLS or circuit_is_open():
            break
        if not _read_again(invoice, 'reconcile', client):
            break
        done += 1
    return f'read {done}'


def _stale_invoices():
    """Oldest first; that order is the cursor."""
    now = timezone.now()

    def older(span: timedelta) -> Q:
        return Q(last_synced_at__isnull=True) | Q(last_synced_at__lt=now - span)

    due = (Q(is_open=True) & older(OPEN_EVERY)
           | Q(published_at__gte=now - RECENT, source='dcmn') & older(RECENT_EVERY)
           | Q(refund_pending_cents__gt=0) & older(PENDING_EVERY)
           | Q(source='square_manual', account__isnull=False, last_synced_at__isnull=True))
    return Invoice.objects.filter(due, environment=flags.environment(), mode='live').exclude(square_invoice_id='') \
        .exclude(stage__in=IN_FLIGHT_STAGES).order_by(F('last_synced_at').asc(nulls_first=True), 'pk')


def _read_again(invoice: Invoice, reason: str, client) -> bool:
    """False: stop this run (Square is not well)."""
    try:
        sync.sync_invoice(invoice.square_invoice_id, reason=reason, client=client)
    except (SquareAuth, SquareTransient, WriteBlocked) as exc:
        logger.warning('billing_read_stopped reason=%s code=%s', reason, exc.code)
        return False
    except SquarePermanent as exc:   # this one only; it must not stay the first in the line
        logger.warning('billing_read_failed ref=%s code=%s', invoice.ref, exc.code)
        Invoice.objects.filter(pk=invoice.pk).update(last_synced_at=timezone.now())
    return True


# --- Nightly sweep ----------------------------------------------------------------------------------

@shared_task(name='billing.tasks.nightly_sweep', soft_time_limit=110, time_limit=120)
def nightly_sweep() -> str:
    """Beat, daily 08:15 UTC; continues by itself until its cursor ends."""
    if not flags.enabled():
        return 'skipped'
    if flags.effective_mode() == 'off':
        return 'off'
    with _mutex('sweep', 120) as mine:
        if not mine:
            return 'busy'
        with slots.take() as free:
            if not free:
                return slots.put_back(nightly_sweep)
            wait = _sweep()
    if wait and not getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False):
        nightly_sweep.apply_async(countdown=wait)
    return 'more' if wait else 'done'


def _sweep() -> int:
    """Seconds until the next run, 0 when it is over. The state is saved after each item."""
    key = SWEEP_KEY.format(environment=flags.environment())
    state: dict[str, Any] = cache.get(key) or {
        'phase': 'search' if transport.configured() else 'accounts', 'location': 0, 'cursor': '', 'todo': [],
        'after': 0, 'failures': 0}
    client = CallCounter(sync.reader()) if transport.configured() else None
    phases = {'search': _sweep_search, 'reread': _sweep_reread, 'accounts': _sweep_accounts}
    calls = 0   # Zoho
    while state['phase'] in phases:
        if (client.calls if client else 0) + calls >= MAX_CALLS:
            return SWEEP_AGAIN_S
        try:
            if state['phase'] != 'accounts' and circuit_is_open():
                raise SquareTransient('CIRCUIT_OPEN')
            phases[state['phase']](state, client)
        except (SquareAuth, WriteBlocked) as exc:
            logger.warning('billing_sweep_no_square code=%s', exc.code)
            state |= {'phase': 'accounts', 'after': 0}
        except SquareError as exc:
            state['failures'] += 1
            if state['failures'] > SWEEP_FAILURES:
                alert_ops('billing_sweep_failed', 'sweep', 'Square invoices: the nightly sweep did not finish',
                          f'Square kept failing ({exc.code}). The next night starts again.')
                state |= {'phase': 'accounts', 'after': 0}
            else:
                cache.set(key, state, SWEEP_KEEP_S)
                return SWEEP_TROUBLE_S
        calls += COMPARE_CALLS if state['phase'] == 'accounts' else 0
        cache.set(key, state, SWEEP_KEEP_S)
    cache.delete(key)
    send_digest()
    return 0


def _sweep_search(state: dict, client) -> None:
    """Newest first until 180 days ago, per location: unknown and changed invoices are read."""
    if state['todo']:
        square_id = state['todo'][0]
        try:
            sync.sync_invoice(square_id, reason='sweep', client=client)
        except (SquareAuth, SquareTransient, WriteBlocked):
            raise
        except SquarePermanent as exc:
            logger.warning('billing_sweep_item_failed code=%s', exc.code)
        state['todo'] = state['todo'][1:]
        return
    places = locations.every()
    if state['location'] >= len(places):
        state |= {'phase': 'reread', 'after': 0}
        return
    raws, cursor = client.search_invoices(
        location_id=places[state['location']].id, limit=SWEEP_PAGE, cursor=state['cursor'],
        stop_before=timezone.now() - timedelta(days=SWEEP_DAYS))
    known = {row.square_invoice_id: row for row in Invoice.objects.filter(
        environment=flags.environment(), square_invoice_id__in=[raw.id for raw in raws])}
    state['todo'] = [raw.id for raw in raws if _needs_read(known.get(raw.id), raw)]
    state |= {'cursor': cursor, 'location': state['location'] + (0 if cursor else 1)}


def _needs_read(row: Invoice | None, raw) -> bool:
    if row is None:
        return True
    if row.source == 'dcmn' and raw.status == 'DRAFT':   # of a send job
        return False
    return row.last_synced_at is None or (row.square_version, row.square_status) != (raw.version, raw.status)


def _sweep_reread(state: dict, client) -> None:
    """What the search does not prove: open ones, drafts that may be gone, refunds of the last 60 days."""
    now = timezone.now()
    due = Q(is_open=True) | Q(source='square_manual', square_status='DRAFT') \
        | Q(closed_at__gte=now - timedelta(days=SWEEP_CLOSED_DAYS)) | Q(refund_pending_cents__gt=0)
    rows = Invoice.objects.filter(due, environment=flags.environment(), mode='live', pk__gt=state['after']).filter(
        Q(last_synced_at__isnull=True) | Q(last_synced_at__lt=now - SWEEP_FRESH)).exclude(square_invoice_id='') \
        .exclude(square_status='DELETED').exclude(stage__in=IN_FLIGHT_STAGES)
    invoice = rows.order_by('pk').first()
    if invoice is None:
        state |= {'phase': 'accounts', 'after': 0}
        return
    if not _read_again(invoice, 'sweep', client):
        raise SquareTransient('sweep')
    state['after'] = invoice.pk


def _sweep_accounts(state: dict, client) -> None:
    account = OrderAccount.objects.filter(environment=flags.environment(), pk__gt=state['after']).exclude(
        written_hash='').exclude(zoho_state='off').order_by('pk').first()
    if account is None:
        state['phase'] = 'done'
        return
    try:
        zoho_sync.compare_account(account.pk)
    except Exception:   # one record does not stop the night
        logger.exception('billing_compare_failed account=%s', account.pk)
    state['after'] = account.pk


# --- Digest -----------------------------------------------------------------------------------------

def send_digest() -> None:
    day = business_today()
    recipients = flags.notify_emails()
    if not recipients or not cache.add(f'billing:digest:{day.isoformat()}', 1, SWEEP_KEEP_S):
        return
    message = EmailMessage(subject=f'{SUBJECT_PREFIX} Square invoices {day:%a %d %b %Y}', body=scrub(digest_text()),
                           from_email=settings.DEFAULT_FROM_EMAIL, to=recipients)
    try:
        message.send()
    except Exception:
        cache.delete(f'billing:digest:{day.isoformat()}')
        logger.exception('billing_digest_failed')


def digest_text() -> str:
    """References, amounts and codes only; never a name, an email or a phone."""
    since = timezone.now() - DAY
    rows = Invoice.objects.filter(environment=flags.environment(), mode='live')
    sent = rows.filter(source='dcmn', stage='published', published_at__gte=since)
    open_rows = rows.filter(is_open=True)
    sections = [
        ('Sent in 24 hours', [f'{row.ref} · {fmt(row.total_cents)} · {row.status}' for row in sent[:LIST_MAX]]),
        ('Open', [f'{open_rows.filter(source="dcmn").count()} ours, '
                  f'{open_rows.filter(source="square_manual").count()} made by hand']),
        ('Overdue', [_name(row) for row in open_rows if _overdue(row)][:LIST_MAX]),
        ('Unknown', [row.ref for row in rows.filter(stage='unknown')[:LIST_MAX]]),
        ('Square drafts still to remove', [row.ref for row in rows.filter(stage='cleanup')[:LIST_MAX]]),
        ('Returned to the manager', _returned(since)),
        ('Made by hand and on no record', [str(rows.filter(
            Q(is_open=True) | Q(square_status='DRAFT'), source='square_manual', account__isnull=True,
            not_an_order=False).count())]),
        ('Events that could not be applied', [
            f'{event.event_type} {event.event_id}: {event.error_code}'
            for event in SquareEvent.objects.filter(environment=flags.environment(), state='dead')[:LIST_MAX]]),
        ('Zoho totals not written', [
            f'{account}: {account.zoho_state}' for account in OrderAccount.objects.filter(
                environment=flags.environment(), zoho_state__in=('blocked', 'stuck'))[:LIST_MAX]]),
        ('Typed lines', [_typed_share(sent)]),
        ('Two open invoices for one client within 10 minutes', _two_open(since)),
        ('New Leads with the email of a recipient', _new_leads(sent, since)),
    ]
    lines = ['Square invoices, last 24 hours']
    for title, items in sections:
        lines += ['', title] + [f'- {item}' for item in items or ['none']]
    return '\n'.join(lines)


def _name(row: Invoice) -> str:
    name = row.ref if row.source == 'dcmn' else 'made by hand'
    return f'{name} #{row.invoice_number} · {fmt(row.balance_due_cents)}'


def _overdue(row: Invoice) -> bool:
    today = business_today().isoformat()
    return any(item.get('due_date') and item['due_date'] < today
               and item.get('completed_cents', 0) < item.get('computed_cents', 0) for item in row.requests)


def _returned(since) -> list[str]:
    codes = InvoiceAction.objects.filter(kind='returned', created_at__gte=since).values_list('data', flat=True)
    counts: dict[str, int] = {}
    for data in codes:
        counts[data.get('code', '')] = counts.get(data.get('code', ''), 0) + 1
    return [f'{code}: {count}' for code, count in sorted(counts.items())]


def _typed_share(sent) -> str:
    total = typed = 0
    for kind, price_item, cents in InvoiceLine.objects.filter(invoice__in=sent).values_list(
            'kind', 'price_item', 'total_cents'):
        total += cents
        typed += cents if price_item is None else 0
    return f'{typed * 100 // total}% of {fmt(total)}' if total else 'none sent'


def _two_open(since) -> list[str]:
    rows = list(Invoice.objects.filter(
        environment=flags.environment(), mode='live', is_open=True, square_created_at__gte=since - TWO_OPEN)
        .order_by('square_created_at'))
    found = []
    for index, first in enumerate(rows):
        for second in rows[index + 1:]:
            if second.square_created_at - first.square_created_at > TWO_OPEN:
                break
            if any(getattr(first, name) and getattr(first, name) == getattr(second, name)
                   for name in ('email_hash', 'phone_hash', 'zoho_contact_id', 'square_customer_id')):
                found.append(f'{_name(first)} and {_name(second)}')
    return found[:LIST_MAX]


def _new_leads(sent, since) -> list[str]:
    """Reads only: an unknown integration fills Leads (§8.2 step K)."""
    emails = list(dict.fromkeys(sent.exclude(recipient_email='').values_list('recipient_email', flat=True)))[:LEADS_MAX]
    found = []
    for email in emails:
        try:
            rows = get_port().search('Leads', f'(Email:equals:{zoho.criteria_value(email)})',
                                     fields=['id', 'Email', 'Created_Time'])
        except (zoho.ZohoTransient, zoho.ZohoPermanent) as exc:
            return [*found, f'not checked: {exc.code}']
        found += [f'Lead {row.get("id")} created {row.get("Created_Time")}' for row in rows
                  if (moment := sync.moment_of(str(row.get('Created_Time') or ''))) and moment >= since]
    return found

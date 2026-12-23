"""The Square_Appointment* fields of a Zoho record: a copy of what Square has, written only when it changed."""

import hashlib
import json
import logging
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from billing import demo
from billing import flags as billing
from billing.models import OrderAccount
from billing.zoho_port import demo_mode, get_port
from crm import schema, zoho
from crm.alerts import alert_ops

from . import flags, words
from .models import ACTIVE, Appointment, RecordSync

logger = logging.getLogger(__name__)

STATUS, TIME = 'Square_Appointment_Status', 'Square_Appointment_Time'
LEASE_S = 60
RETRY_S = (30, 120, 600, 3600, 4 * 3600)
ALERT_AFTER = 3
LEDGER_LINES = 12
LEDGER_MAX = 1900


def mark_dirty(account: OrderAccount) -> None:
    """Write this record after the commit."""
    RecordSync.objects.update_or_create(account=account, defaults={'state': 'dirty', 'next_try_at': None})
    transaction.on_commit(lambda: _queue(account.pk), robust=True)


def _queue(account_id: int) -> None:
    from .tasks import write_record   # the task imports this module

    write_record.delay(account_id)


def due(limit: int = 20) -> list[int]:
    now = timezone.now()
    rows = RecordSync.objects.filter(state__in=('dirty', 'retry', 'blocked')).filter(
        Q(next_try_at__isnull=True) | Q(next_try_at__lte=now), Q(lease_until__isnull=True) | Q(lease_until__lte=now))
    return list(rows.order_by('pk').values_list('account_id', flat=True)[:limit])


def mark_passed() -> None:
    """When an appointment is over, the record has to show the next one, and nobody changed anything."""
    now = timezone.now()
    active = Appointment.objects.filter(stage='booked', square_status__in=ACTIVE, environment=billing.environment())
    over = active.filter(start_at__lt=now, start_at__gt=now - timedelta(days=2), account__booking_sync__state='clean')
    for row in over.select_related('account__booking_sync'):
        written = row.account.booking_sync.written_at
        if row.end_at < now and (written is None or written < row.end_at) \
                and active.filter(account=row.account, start_at__gte=row.start_at).exclude(pk=row.pk).exists():
            mark_dirty(row.account)


def current(rows: list[Appointment]) -> Appointment | None:
    """The next one that will happen, else the last one."""
    now = timezone.now()
    coming = [row for row in rows if row.square_status in ACTIVE and row.end_at >= now]
    if coming:
        return min(coming, key=lambda row: row.start_at)
    happened = [row for row in rows if row.square_status in (*ACTIVE, 'NO_SHOW')]
    return max(happened or rows, key=lambda row: row.start_at, default=None)


def desired(account: OrderAccount) -> dict:
    rows = list(Appointment.objects.filter(account=account, stage='booked').order_by('-start_at', '-pk'))
    row = current(rows)
    names = (STATUS, TIME, 'Square_Appointment_Type', 'Square_Appointment_With', 'Square_Appointment_Place',
             'Square_Appointments')
    if row is None:
        return dict.fromkeys(names)
    ledger = [ledger_line(item) for item in rows[:LEDGER_LINES]]
    while len('\n'.join(ledger)) > LEDGER_MAX:
        ledger.pop()
    place = row.link or 'Online' if row.kind == 'online' else row.place
    return dict(zip(names, (
        words.STATUSES.get(row.square_status), _zoho_time(words.local(row.start_at, row.timezone)),
        words.KINDS[row.kind], row.team_name or None, place[:250] or None, '\n'.join(ledger))))


def _zoho_time(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat()


def ledger_line(row: Appointment) -> str:
    parts = (words.when(row.start_at, row.timezone), row.service_name, words.KINDS[row.kind], row.team_name,
             words.STATUSES.get(row.square_status, row.square_status), row.ref)
    return ' · '.join(part for part in parts if part)


def write(account_id: int) -> str:
    """'written' · 'clean' · 'blocked' · 'off' · 'retry'"""
    now = timezone.now()
    lease = now + timedelta(seconds=LEASE_S)
    free = Q(lease_until__isnull=True) | Q(lease_until__lte=now)
    if not RecordSync.objects.filter(free, account_id=account_id).exclude(state='off').update(
            lease_until=lease, state='retry', next_try_at=lease):
        RecordSync.objects.filter(account_id=account_id).exclude(state='off').update(state='dirty', next_try_at=None)
        return 'retry'   # another run may have read before the last change
    row = RecordSync.objects.select_related('account').get(account_id=account_id)
    account = row.account
    if account.environment != billing.environment():
        return _end(row, lease, 'off')
    fields = desired(account)
    digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    if digest == row.written_hash:
        return _end(row, lease, 'clean', written_at=now)
    if not (flags.live() and billing.zoho_writeback()) or (flags.test_only() and not account.is_test):
        return _later(row, lease, 600, 'gate')
    guard = demo.guard if demo_mode() else schema.guard
    result = guard(account.module, fields, (STATUS, TIME))
    if result.blocked:
        alert_ops('booking_zoho_blocked', account.module, f'Appointments: Zoho fields are missing on {account.module}',
                  f'The guard refused {", ".join(result.blocked)} on {account.module}, so appointments are not copied '
                  'to Zoho. Run manage.py zoho_schema --verify. Square and the panel are not affected.')
        return _later(row, lease, schema.CACHE_TTL_S, 'guard', state='blocked')
    # An answer that is lost leaves no hash, so the next run writes again and never trusts an old one.
    RecordSync.objects.filter(pk=row.pk, lease_until=lease).update(written_hash='')
    try:
        get_port().update(account.module, account.record_id, result.payload)
    except (zoho.ZohoTransient, zoho.ZohoPermanent) as exc:
        if exc.http_status == 404 or (exc.code == 'INVALID_DATA' and exc.field == 'id'):   # the record was deleted
            return _end(row, lease, 'off', error_code='not_found')
        attempts = row.attempts + 1
        if attempts == ALERT_AFTER:
            alert_ops('booking_zoho_failed', str(account.pk), 'Appointments: Zoho could not be updated',
                      f'{account.module} {account.record_id}: {exc.code} {exc.field} after {attempts} attempts.')
        return _later(row, lease, RETRY_S[min(attempts, len(RETRY_S)) - 1], exc.code, attempts=attempts)
    return _end(row, lease, 'clean', done='written', written_hash=digest, written_at=timezone.now())


def _end(row: RecordSync, lease: datetime, state: str, *, done: str = '', error_code: str = '', **values) -> str:
    """`dirty` stays when something changed while we wrote."""
    mine = RecordSync.objects.filter(pk=row.pk, lease_until=lease)
    if not mine.filter(state='retry').update(lease_until=None, state=state, next_try_at=None, attempts=0,
                                             error_code=error_code, **values):
        mine.update(lease_until=None, attempts=0, **values)
    return done or state


def _later(row: RecordSync, lease: datetime, seconds: int, code: str, *, state: str = 'retry', **values) -> str:
    RecordSync.objects.filter(pk=row.pk, lease_until=lease).update(
        lease_until=None, state=state, next_try_at=timezone.now() + timedelta(seconds=seconds),
        error_code=str(code)[:60], **values)
    return state

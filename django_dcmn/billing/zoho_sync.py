"""The Square_* fields of a Zoho record (DESIGN §5.6): a copy of the rollup, written only when it changed.

`zoho_state`: clean · dirty (to write) · retry (being written, or failed) · blocked (Zoho has no such field or
value) · stuck (Zoho keeps another value) · off (the record is gone).
"""

import hashlib
import json
import logging
from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from crm import schema, zoho
from crm.alerts import alert_ops

from . import audit, demo, flags, money, sources, status
from .models import Invoice, OrderAccount, SquareCustomerLink
from .status import Rollup
from .zoho_port import CONTACTS_MODULE, ZohoPort, demo_mode, get_port

logger = logging.getLogger(__name__)

BLOCKING = ('Square_Invoice_Status', 'Square_Amount_Paid', 'Square_Balance_Due')
NUMBER_MAX = 40
LEASE_S = 60
BACKOFF_S = (30, 120, 600, 3600, 4 * 3600)
ALERT_AFTER_FAILURES = 3
CIRCUIT_WAIT_S = 60
GATE_WAIT_S = 10 * 60
NOT_TEST_WAIT_S = 3600
BLOCKED_WAIT_S = schema.CACHE_TTL_S      # the metadata refresh runs every 6 h
CLAIM_S = 5 * 60
ALERT_EVERY_S = 24 * 3600
DUE_STATES = ('dirty', 'retry', 'blocked')
SENDING = 'sending'                      # written_hash while a write has no answer
SYSTEM = {'caller': 'system', 'actor': audit.SYSTEM}


# --- Queue ------------------------------------------------------------------------------------------

def mark_dirty(accounts: Iterable[OrderAccount]) -> None:
    """Write these records (and their parent quotes, which sum them) to Zoho after the commit."""
    ids = set()
    for account in accounts:
        ids.add(account.pk)
        if account.parent_quote_id:
            ids.add(sources.parent_account(account).pk)
    OrderAccount.objects.filter(pk__in=ids).exclude(zoho_state__in=('off', 'stuck')).update(
        zoho_state='dirty', zoho_next_at=None)
    if not flags.enabled():
        return
    for account_id in OrderAccount.objects.filter(pk__in=ids).exclude(zoho_state='off').values_list('pk', flat=True):
        # robust: a broker that is down must not fail the caller; the tick finds the row.
        transaction.on_commit(lambda account_id=account_id: _queue(account_id), robust=True)


def _queue(account_id: int) -> None:
    from .tasks.zoho import sync_account   # the task imports this module

    sync_account.delay(account_id)


def claim_due(limit: int = 20) -> list[int]:
    """Accounts the tick sends to `sync_account`; each is claimed, so a backlog does not grow."""
    now = timezone.now()
    due = OrderAccount.objects.filter(environment=flags.environment(), zoho_state__in=DUE_STATES).filter(
        _past('zoho_next_at', now), _past('zoho_lease_until', now))
    ids = list(due.order_by(F('zoho_next_at').asc(nulls_first=True), 'pk').values_list('pk', flat=True)[:limit])
    OrderAccount.objects.filter(pk__in=ids).update(zoho_next_at=now + timedelta(seconds=CLAIM_S))
    return ids


def postpone(account_id: int, seconds: int) -> None:
    """A Note of this clean account is left to write: the tick comes back (it does for every other state)."""
    OrderAccount.objects.filter(pk=account_id, zoho_state='clean').update(
        zoho_state='retry', zoho_next_at=_in(seconds))


# --- Desired fields ---------------------------------------------------------------------------------

def desired_fields(account: OrderAccount, roll: Rollup) -> dict:
    """What Zoho should show. An empty value is always None: the guard drops '' of a picklist (N12)."""
    from . import link   # link reads Square through modules that import this one

    invoice = Invoice.objects.filter(pk=roll.link_invoice_id).first() if roll.link_invoice_id else None
    fields = {
        'Square_Invoice_Status': roll.status or None,
        'Square_Invoice_Link': link.stable_url(invoice) if invoice else None,
        'Square_Invoice_Number': roll.number[:NUMBER_MAX] or None,
        'Square_Invoiced_Total': money.zoho_number(roll.invoiced_cents),
        'Square_Amount_Paid': money.zoho_number(roll.paid_cents),
        'Square_Balance_Due': money.zoho_number(roll.balance_cents),
        'Square_Next_Due': roll.next_due.isoformat() if roll.next_due else None,
        'Square_Invoices': roll.ledger or None,
    }
    if roll.empty:
        fields = dict.fromkeys(fields)
    if account.module == CONTACTS_MODULE:
        fields['Square_Customer_ID'] = SquareCustomerLink.objects.filter(
            environment=account.environment, party_key=f'zc:{account.record_id}', is_primary=True, state='active',
        ).exclude(square_customer_id='').values_list('square_customer_id', flat=True).first()
    return fields


# --- Gates ------------------------------------------------------------------------------------------

def gate_open() -> bool:
    """Zoho may be written at all; `record_allowed` has the last word per record."""
    return flags.effective_mode() == 'live' and flags.zoho_writeback()


def record_allowed(port: ZohoPort, account: OrderAccount) -> bool | None:
    """In test only and in the sandbox: the name on the record as it is now. None: the record is gone."""
    if not flags.test_only() and flags.environment() != 'sandbox':
        return True
    record = port.get(account.module, account.record_id)
    return None if record is None else sources.is_test_record(account.module, record)


def _guard(account: OrderAccount, fields: dict) -> schema.GuardResult:
    guard = demo.guard if demo_mode() else schema.guard
    return guard(account.module, fields, BLOCKING)


# --- Write ------------------------------------------------------------------------------------------

def write_account(account_id: int) -> str:   # 'written' | 'clean' | 'blocked' | 'stuck' | 'off' | 'retry'
    """Bring the record in Zoho to the rollup of the account. Safe to run twice; no transaction around HTTP."""
    return _write(account_id, force=False)


def _write(account_id: int, *, force: bool) -> str:
    found = _account(account_id)
    if found is None:
        return 'off'
    lease = _take_lease(found)
    if lease is None:   # the other run may have read before the change of this one: the tick comes back
        OrderAccount.objects.filter(pk=account_id).exclude(zoho_state='off').update(
            zoho_state='dirty', zoho_next_at=None)
        return 'retry'
    account, fields = _load(account_id)   # under the lease: an older rollup can not be written after a newer one
    if account is None:
        return 'off'
    account.zoho_state = found.zoho_state   # as it was before the lease
    if not force and account.rollup_hash == account.written_hash:
        if account.zoho_state == 'stuck':
            _settle(account, lease, 'stuck')
            return 'stuck'
        _settle(account, lease, 'clean', zoho_attempts=0, zoho_error_code='')
        return 'clean'
    if not gate_open():
        _finish(account, lease, zoho_state='dirty', zoho_next_at=_in(GATE_WAIT_S))
        return 'retry'
    port = get_port()
    try:
        return _put(port, account, fields, lease, force=force)
    except zoho.CircuitOpen as exc:   # no call was made: not a failure of this record
        kept = {} if force else {'written_hash': account.written_hash}   # a forced write must still be made
        _finish(account, lease, zoho_state='retry', zoho_next_at=_in(CIRCUIT_WAIT_S), zoho_error_code=exc.code[:60],
                **kept)
        return 'retry'
    except (zoho.ZohoTransient, zoho.ZohoPermanent) as exc:
        return _off(account, lease) if record_gone(exc) else _failed(account, lease, exc)


def _account(account_id: int) -> OrderAccount | None:
    """None: another environment, or gone in Zoho."""
    return OrderAccount.objects.filter(pk=account_id, environment=flags.environment()).exclude(
        zoho_state='off').first()


def _load(account_id: int) -> tuple[OrderAccount | None, dict]:
    """The account with a fresh rollup, and the fields it asks for."""
    account = _account(account_id)
    if account is None:
        return None, {}
    status.refresh_account(account)
    account.refresh_from_db()   # the hash first: newer fields under an older hash are only written twice
    return account, desired_fields(account, status.rollup(status.counted_invoices(account)))


def _take_lease(account: OrderAccount) -> datetime | None:
    """State `retry` while writing: a change meanwhile sets `dirty` again and is not lost."""
    now = timezone.now()
    lease = now + timedelta(seconds=LEASE_S)
    taken = OrderAccount.objects.filter(_past('zoho_lease_until', now), pk=account.pk).exclude(zoho_state='off').update(
        zoho_lease_until=lease, zoho_state='retry', zoho_next_at=lease)
    return lease if taken else None


def _finish(account: OrderAccount, lease: datetime, **values) -> None:
    OrderAccount.objects.filter(pk=account.pk, zoho_lease_until=lease).update(zoho_lease_until=None, **values)


def _settle(account: OrderAccount, lease: datetime, state: str, **values) -> None:
    """The end of a run with nothing left to write; dirty when something changed meanwhile."""
    same = OrderAccount.objects.filter(pk=account.pk, zoho_lease_until=lease, zoho_state='retry',
                                       rollup_hash=account.rollup_hash)
    if not same.update(zoho_lease_until=None, zoho_state=state, zoho_next_at=None, **values):
        _finish(account, lease, zoho_state='dirty', zoho_next_at=None, **values)


def _put(port: ZohoPort, account: OrderAccount, fields: dict, lease: datetime, *, force: bool) -> str:
    allowed = record_allowed(port, account)
    if allowed is None:
        return _off(account, lease)
    if not allowed:
        _finish(account, lease, zoho_state='dirty', zoho_next_at=_in(NOT_TEST_WAIT_S), zoho_error_code='test_only')
        return 'retry'
    result = _guard(account, fields)
    if result.blocked:
        return _blocked(account, lease, result.blocked)
    assert all(name.startswith('Square_') for name in result.payload), 'billing writes Square_* fields only'
    OrderAccount.objects.filter(pk=account.pk).update(written_hash=SENDING)   # until the answer: what Zoho has is open
    port.update(account.module, account.record_id, result.payload)
    # A rollup that changed ends a story of nightly differences; a forced write is one of them.
    story = {} if force else {'zoho_diff_hash': '', 'zoho_diff_count': 0}
    _settle(account, lease, 'clean', written_hash=account.rollup_hash, zoho_written_at=timezone.now(),
            zoho_attempts=0, zoho_error_code='', **story)
    audit.record('zoho_written', account=account, data={
        'module': account.module, 'record_id': account.record_id, 'fields': sorted(result.payload),
        'invoiced_cents': account.invoiced_cents, 'paid_cents': account.paid_cents,
        'balance_cents': account.balance_cents}, **SYSTEM)
    logger.info('billing_zoho_written module=%s id=%s fields=%s', account.module, account.record_id,
                len(result.payload))
    return 'written'


def _blocked(account: OrderAccount, lease: datetime, names: list[str]) -> str:
    _finish(account, lease, zoho_state='blocked', zoho_next_at=_in(BLOCKED_WAIT_S), zoho_error_code='guard')
    if account.zoho_state != 'blocked':
        audit.record('zoho_blocked', account=account, data={'module': account.module, 'fields': names}, **SYSTEM)
    _alert_daily('billing_zoho_blocked', account.module, f'Square invoices: Zoho fields are missing on {account.module}',
                 f'The guard refused {", ".join(names)} on {account.module}, so totals are not copied to Zoho. '
                 'Run manage.py zoho_schema --verify. Square and the panel are not affected.')
    return 'blocked'


def _off(account: OrderAccount, lease: datetime | None) -> str:
    values = {'zoho_state': 'off', 'zoho_next_at': None, 'zoho_error_code': 'not_found'}
    if lease is None:
        OrderAccount.objects.filter(pk=account.pk).update(**values)
    else:
        _finish(account, lease, **values)
    alert_ops('billing_zoho_gone', str(account.pk), 'Square invoices: a Zoho record was deleted',
              f'{account.module} {account.record_id} was not found in Zoho. Its Square totals are kept in Django only.')
    return 'off'


def _failed(account: OrderAccount, lease: datetime, exc: zoho.ZohoTransient | zoho.ZohoPermanent) -> str:
    attempts = account.zoho_attempts + 1
    delay = BACKOFF_S[min(attempts, len(BACKOFF_S)) - 1]
    kept = {'written_hash': account.written_hash} if _refused(exc) else {}
    _finish(account, lease, zoho_state='retry', zoho_attempts=attempts, zoho_next_at=_in(delay),
            zoho_error_code=exc.code[:60], **kept)
    logger.warning('billing_zoho_failed module=%s id=%s code=%s attempt=%s', account.module, account.record_id,
                   exc.code, attempts)
    if attempts >= ALERT_AFTER_FAILURES:
        _alert_daily('billing_zoho_failed', str(account.pk), 'Square invoices: totals could not be written to Zoho',
                     f'{account.module} {account.record_id}: {exc.code} {exc.field} after {attempts} attempts. '
                     'It is tried again every 4 hours.')
    return 'retry'


def _refused(exc: zoho.ZohoTransient | zoho.ZohoPermanent) -> bool:
    """Zoho surely wrote nothing: it still has what it had before this write."""
    return isinstance(exc, zoho.ZohoPermanent) and 400 <= (exc.http_status or 0) < 500 and exc.http_status != 408


def record_gone(exc: zoho.ZohoTransient | zoho.ZohoPermanent) -> bool:
    return exc.http_status == 404 or (exc.code == 'INVALID_DATA' and exc.field == 'id')


# --- Nightly compare (§5.6 rule 6) --------------------------------------------------------------------

def compare_account(account_id: int) -> str:
    """Compare Zoho with the rollup. A difference is written once; the same one a night later is `stuck`."""
    account, fields = _load(account_id)
    if account is None:
        return 'off'
    if account.zoho_state != 'clean' or account.rollup_hash != account.written_hash:
        return write_account(account_id)
    if not account.written_hash:   # never had an invoice
        return 'clean'
    if not gate_open():
        return 'retry'
    try:
        record = get_port().get(account.module, account.record_id)
    except (zoho.ZohoTransient, zoho.ZohoPermanent) as exc:   # tomorrow again
        logger.warning('billing_zoho_compare_failed module=%s id=%s code=%s', account.module, account.record_id, exc.code)
        return 'retry'
    if record is None:
        return _off(account, None)
    result = _guard(account, fields)
    if result.blocked:
        return _write(account_id, force=True)
    differences = sorted((name, _normal(value), _normal(record.get(name))) for name, value in result.payload.items()
                         if _normal(value) != _normal(record.get(name)))
    if not differences:
        OrderAccount.objects.filter(pk=account.pk).update(zoho_diff_hash='', zoho_diff_count=0)
        return 'clean'
    diff_hash = hashlib.sha256(json.dumps(differences).encode()).hexdigest()
    count = account.zoho_diff_count + 1 if diff_hash == account.zoho_diff_hash else 1
    OrderAccount.objects.filter(pk=account.pk).update(zoho_diff_hash=diff_hash, zoho_diff_count=count)
    if count < 2:
        return _write(account_id, force=True)
    if not OrderAccount.objects.filter(pk=account.pk, zoho_state='clean', rollup_hash=account.rollup_hash).update(
            zoho_state='stuck', zoho_next_at=None):
        return 'retry'   # the totals changed meanwhile
    alert_ops('zoho_diff_stuck', str(account.pk), 'Square invoices: Zoho keeps another value',
              f'{account.module} {account.record_id}: {", ".join(name for name, _, _ in differences)} differ two nights '
              'in a row. Nothing more is written until the totals change.')
    return 'stuck'


def _normal(value) -> str:
    """Numbers in cents, text trimmed, None as ''."""
    if value is None or isinstance(value, bool):
        return ''
    if isinstance(value, (int, float, Decimal)):
        try:
            return str(int((Decimal(str(value)) * 100).to_integral_value()))
        except InvalidOperation:
            return ''
    return '\n'.join(line.strip() for line in str(value).splitlines()).strip()


# --- Helpers ----------------------------------------------------------------------------------------

def _in(seconds: int) -> datetime:
    return timezone.now() + timedelta(seconds=seconds)


def _past(name: str, now: datetime) -> Q:
    return Q(**{f'{name}__isnull': True}) | Q(**{f'{name}__lte': now})


def _alert_daily(kind: str, key: str, subject: str, body: str) -> None:
    if cache.add(f'billing:alert:{kind}:{key}', 1, ALERT_EVERY_S):
        alert_ops(kind, key, subject, body)

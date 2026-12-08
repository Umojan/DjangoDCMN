"""Confirm, send, clean up and cancel (DESIGN §2.4, §2.5).

Confirm freezes a draft under the locks. `process` then runs the steps: check again, customer, order, invoice,
publish. Each step saves its key before the call and is skipped when it is done, so a run that died goes on with
the same key and the same body. Anything that is different from what was reviewed gives the invoice back as a
draft, and a DRAFT of ours in Square is removed, never repaired.
"""

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from crm.alerts import alert_ops
from crm.api_views import Refusal

from . import audit, customers, flags, limits, locations, locks, pricing, scan, sources, states, sync
from .errors import CancelChanged, ConfirmRefused, Returned, WaitAgain
from .models import Invoice, InvoiceAction, InvoiceStep, OrderAccount
from .square.client import SquareClient, body_hash, client as square_client, key
from .square.types import (BodyChanged, SquareAuth, SquareConflict, SquareError, SquareInvoice, SquareOrder,
                           SquarePermanent, SquareTransient, SquareUnknown, WriteBlocked)
from .types import Actor, Role, ScanView
from .zoho_port import CONTACTS_MODULE

logger = logging.getLogger(__name__)

WINDOW = timedelta(minutes=30)
LEASE_S = 120
BACKOFF_S = (5, 15, 60, 300, 600)
CLEANUP_BACKOFF_S = (5, 15, 60, 600)
RECHECK = timedelta(seconds=60)
KEY_MAX_AGE = timedelta(hours=20)
SETTLE = timedelta(minutes=2)       # a read does not prove that a write did nothing before that
QUEUE_GRACE_S = 30                  # the task of the confirm runs first, then the tick
URL_WAIT_S = 10
AUTH_WAIT_S = 60
MODE_WAIT_S = 60
CLEANUP_ALERT = timedelta(hours=1)
LAST_DIGITS = 7
SYSTEM = {'caller': 'system', 'actor': audit.SYSTEM}
CANCELABLE = ('SCHEDULED', 'UNPAID', 'PARTIALLY_PAID')
DELIVERY = {'email': 'EMAIL', 'link': 'SHARE_MANUALLY'}
PAYMENT_METHODS = {'card': True, 'square_gift_card': False, 'bank_account': False, 'buy_now_pay_later': False,
                   'cash_app_pay': False}


def _usd(cents: int) -> dict:
    return {'amount': cents, 'currency': 'USD'}


# --- Bodies (§2.8) ----------------------------------------------------------------------------------

def _reference(invoice: Invoice) -> str:
    return f'{sources.SOURCE_MAPS[invoice.account.module].code}-{invoice.account.record_id}'


def _order_body(invoice: Invoice) -> dict:
    lines, discounts = [], []
    for number, line in enumerate(invoice.lines.all(), start=1):
        item = {'uid': line.square_uid, 'name': line.name, 'quantity': str(line.quantity),
                'base_price_money': _usd(line.unit_cents)}
        if line.note:
            item['note'] = line.note
        if line.discount_cents:
            uid = f'd{number}'
            name = invoice.discount_rule.name if invoice.discount_rule else 'Discount'
            discounts.append({'uid': uid, 'name': name, 'type': 'FIXED_AMOUNT', 'scope': 'LINE_ITEM',
                              'amount_money': _usd(line.discount_cents)})
            item['applied_discounts'] = [{'discount_uid': uid}]
        lines.append(item)
    order = {
        'location_id': invoice.location_id, 'customer_id': invoice.square_customer_id, 'state': 'OPEN',
        'reference_id': _reference(invoice), 'line_items': lines,
        'metadata': {'dcmn_invoice': str(invoice.public_id), 'dcmn_generation': str(invoice.generation),
                     'zoho_module': invoice.account.module, 'zoho_record_id': invoice.account.record_id,
                     'source': 'dcmn'}}
    return order | ({'discounts': discounts} if discounts else {})


def _requests(invoice: Invoice) -> list[tuple[str, str, int]]:
    """(type, due date, cents) as Square must show them."""
    if invoice.payment_plan == 'deposit':
        return [('DEPOSIT', invoice.due_deposit.isoformat(), invoice.deposit_cents),
                ('BALANCE', invoice.due_balance.isoformat(), invoice.balance_cents_planned)]
    return [('BALANCE', invoice.due_full.isoformat(), invoice.total_cents)]


def _invoice_body(invoice: Invoice) -> dict:
    requests = []
    for kind, due, cents in _requests(invoice):
        request = {'request_type': kind, 'due_date': due, 'automatic_payment_source': 'NONE'}
        if kind == 'DEPOSIT':
            request['fixed_amount_requested_money'] = _usd(cents)
        requests.append(request)
    requests[-1]['tipping_enabled'] = False   # allowed on the last request only (N11)
    code, record_id = _reference(invoice).split('-', 1)
    return {
        'location_id': invoice.location_id, 'order_id': invoice.square_order_id,
        'primary_recipient': {'customer_id': invoice.square_customer_id}, 'delivery_method': DELIVERY[invoice.delivery],
        'title': invoice.title,
        'description': f'DC Mobile Notary · Order {code}-…{record_id[-LAST_DIGITS:]} · {invoice.ref}',
        'accepted_payment_methods': dict(PAYMENT_METHODS), 'store_payment_method_enabled': False,
        'payment_requests': requests}


def preview_bodies(draft: Invoice) -> dict:
    """What a dry run would send, without client data."""
    order, invoice = _order_body(draft), _invoice_body(draft)
    order.pop('customer_id')
    invoice.pop('primary_recipient')
    invoice.pop('order_id')
    return {'order': order, 'invoice': invoice}


# --- Confirm (§2.5) ---------------------------------------------------------------------------------

def confirm(draft: Invoice, *, rev: int, role: Role, actor: Actor, nonce: str) -> Invoice:   # ConfirmRefused
    """Freeze the draft and queue the send (or end it as a dry run). A nonce that was used gives its invoice."""
    if not nonce:
        raise ConfirmRefused('stale_draft')
    first = Invoice.objects.filter(send_nonce=nonce).first()
    if first is not None:
        if first.pk != draft.pk:
            raise ConfirmRefused('nonce_used')
        return first
    mode = flags.effective_mode()
    _check_switches(draft, mode)
    account = draft.account
    place = _check_place(draft, mode)
    view = _check_scan(draft, mode)
    try:
        with transaction.atomic():
            locks.hold(_lock_keys(draft, account))
            row = Invoice.objects.select_for_update().get(pk=draft.pk)
            row.account = account
            _check_draft(row, rev=rev, role=role, today=_today(place.timezone if place else ''))
            live = _check_rules(row, account, view)
            values = _frozen(row, account, live, shown=view, actor=actor, role=role, place=place, mode=mode)
            if mode == 'live':
                states.move(row, 'queued', expected={'building'}, send_nonce=nonce, **values)
            else:
                states.move(row, 'dry_run', expected={'building'}, mode='dry_run', send_nonce=nonce, **values)
            _audit_confirm(row, live, actor)
            if mode == 'live':
                limits.count_send(account)
                # robust: a broker that is down must not fail the click; the tick finds the row.
                transaction.on_commit(lambda: _queue(row.pk), robust=True)
    except IntegrityError:   # the last guard under the locks: the nonce, or billing_one_in_flight
        raise ConfirmRefused('nonce_used' if Invoice.objects.filter(send_nonce=nonce).exists()
                             else 'in_flight') from None
    except states.StageConflict:
        raise ConfirmRefused('stale_draft') from None
    except ConfirmRefused as refused:
        if refused.code in ('over_limit', 'rate'):
            audit.record('step_failed', caller=audit.caller_of(actor), actor=actor, invoice=draft,
                         data={'step': 'confirm', 'code': refused.code, 'total_cents': draft.total_cents})
        raise
    draft.refresh_from_db()
    return draft


def _queue(invoice_id: int) -> None:
    from .tasks.send import process_invoice   # the task imports this module

    process_invoice.delay(invoice_id)


def _check_switches(draft: Invoice, mode: str) -> None:
    if mode == 'off':
        raise ConfirmRefused('off')
    paused, reason, by = flags.paused()
    if paused:
        raise ConfirmRefused('paused', {'reason': reason, 'by': by})
    if mode == 'live' and not flags.worker_hash_matches():
        sync.alert_daily('billing_config_split', 'flags', 'Square invoices: the two servers have different settings',
                         'The web service and the worker have different billing settings, or the worker did not run '
                         'for 5 minutes. Nothing is sent until they are equal.')
        raise ConfirmRefused('config_split')
    if draft.account.module not in flags.sources_allowed():
        raise ConfirmRefused('module_not_allowed')
    if flags.test_only():
        if not draft.account.is_test:
            raise ConfirmRefused('test_only')
        code = customers.test_code(draft.recipient_name, draft.recipient_email)
        if code and (mode == 'live' or draft.delivery == 'email'):   # a dry run makes no profile
            raise ConfirmRefused(code)


def _check_place(draft: Invoice, mode: str):
    """The office. In a dry run without a token it can not be read."""
    try:
        place = locations.get(draft.location_id) if draft.location_id else next(iter(locations.active()), None)
    except WriteBlocked:
        if mode == 'dry_run':
            return None
        raise ConfirmRefused('not_configured') from None
    except SquareAuth:
        raise ConfirmRefused('square_auth') from None
    except SquareError:
        raise ConfirmRefused('square_down') from None
    if place is None or not locations.usable(place):
        raise ConfirmRefused('location_bad')
    return place


def _check_scan(draft: Invoice, mode: str) -> ScanView:
    view = scan.load(str(draft.scan_id or ''), account=draft.account, user=draft.owner) if draft.owner else None
    if view is None or view.state == 'running' or view.age_s >= scan.MAX_AGE_S:
        raise ConfirmRefused('scan_changed')
    if view.state == 'failed':
        raise ConfirmRefused(view.code if view.code in ('square_auth', 'not_configured') else 'square_down')
    if view.state == 'not_configured' and mode == 'live':
        raise ConfirmRefused('not_configured')
    if not scan.is_for(view.scan_id, customers.recipient_of(draft)):   # somebody else was searched
        raise ConfirmRefused('scan_changed')
    return view


def _lock_keys(draft: Invoice, account: OrderAccount) -> list[str]:
    """The record, its parent quote and child orders, the Contact and the recipient: a Contact and its order always
    share a lock."""
    keys = locks.keys_for(sources.family_of(account), contact_id=account.zoho_contact_id, email_hash=draft.email_hash,
                          phone_hash=draft.phone_hash)
    if account.email_hash:
        keys.append(f'em:{account.email_hash}')
    if account.zoho_contact_id:
        keys.append(f'acc:{CONTACTS_MODULE}:{account.zoho_contact_id}')
    return keys


def _check_draft(row: Invoice, *, rev: int, role: Role, today) -> None:
    if row.stage != 'building' or row.source != 'dcmn' or row.revision != rev:
        raise ConfirmRefused('stale_draft')
    if 'no_recipient' in customers.recipient_of(row).problems:
        raise ConfirmRefused('no_recipient')
    if row.delivery not in DELIVERY or (row.delivery == 'email' and not row.recipient_email):
        raise ConfirmRefused('need_delivery')
    code = limits.check_amounts(row, role=role)
    if code:
        control = flags.control()
        raise ConfirmRefused(code, {'limit_cents': limits.total_cap(role, control=control,
                                                                    live_check=limits.live_check())})
    if pricing.price_changed(row):
        raise ConfirmRefused('price_changed')
    if not row.title or _due_problem(row, today):
        raise ConfirmRefused('due_past' if row.title else 'stale_draft')
    code = limits.check_rates(row.account)
    if code:
        raise ConfirmRefused(code)


def _check_rules(row: Invoice, account: OrderAccount, view: ScanView) -> ScanView:
    """The scan under the locks, with the invoices as they are now."""
    blocking = scan.in_flight(account, account.zoho_contact_id, customers.match_hash(customers.recipient_of(row)),
                              exclude=row)
    if blocking:
        raise ConfirmRefused('in_flight', {'ref': blocking[0].ref,
                                           'login': (blocking[0].confirmed_by or {}).get('login', '')})
    live = scan.stored_view(view, row, account)
    if live.fingerprint != (row.fingerprint or view.fingerprint):
        raise ConfirmRefused('scan_changed')
    if any(item.needs_decision for item in live.loose):
        raise ConfirmRefused('need_decision')
    other_open = Invoice.objects.filter(account=account, is_open=True, is_extra=False, source='dcmn', mode='live')
    if (live.needs_extra or other_open.exists()) and not (row.is_extra and row.extra_reason):
        raise ConfirmRefused('need_extra')
    _check_customer(row, live)
    return live


def _check_customer(row: Invoice, view: ScanView) -> None:
    choice = row.customer_choice or {}
    chosen = choice.get('customer_id') or ''
    if chosen in ('', customers.NEW):
        if view.profiles and not chosen:
            raise ConfirmRefused('need_customer')
        if view.profiles and not choice.get('checked'):
            raise ConfirmRefused('need_checked')
        return
    profile = next((profile for profile in view.profiles if profile.customer_id == chosen), None)
    if profile is None:
        raise ConfirmRefused('need_customer')
    will_have = profile.email.strip().lower() or (
        row.recipient_email if choice.get('add_email') and profile.proof else '')
    if row.delivery == 'email' and will_have != row.recipient_email:
        raise ConfirmRefused('need_mail')


def _frozen(row: Invoice, account: OrderAccount, view: ScanView, *, shown: ScanView, actor: Actor, role: Role, place,
            mode: str) -> dict:
    """`shown`: the scan as the page showed it. A link made since then is not a warning that was seen."""
    now = timezone.now()
    against = [item.public_id for item in view.this if item.money_class in scan.MATTERS] if row.is_extra else []
    chosen = (row.customer_choice or {}).get('customer_id') or ''
    warned = any(profile.customer_id == chosen and profile.also_other_contact for profile in shown.profiles)
    values = {
        'confirmed_at': now, 'confirmed_by': {**actor, 'role': role}, 'window_ends_at': now + WINDOW,
        'precheck_at': None, 'next_attempt_at': now + timedelta(seconds=QUEUE_GRACE_S) if mode == 'live' else None,
        'attempts': 0, 'error_code': '', 'error_field': '', 'fingerprint': view.fingerprint,
        'extra_confirmed_against': against, 'zoho_contact_id': account.zoho_contact_id,
        'party_key': customers.party_key(account.zoho_contact_id, account.module, account.record_id),
        'gates': {**flags.gates(account.is_test), 'paid_hint': scan.HINT_REASON in view.extra_reasons,
                  'profiles': sorted(profile.customer_id for profile in view.profiles),
                  # Other clients of the chosen profile the manager was told about (customers._bind).
                  'parties': customers.other_parties(chosen, account) if warned else []}}
    return values | ({'location_id': place.id, 'timezone': place.timezone} if place else {})


def _audit_confirm(row: Invoice, view: ScanView, actor: Actor) -> None:
    caller = audit.caller_of(actor)
    if row.is_extra:
        audit.record('extra_confirmed', caller=caller, actor=actor, invoice=row,
                     data={'against': row.extra_confirmed_against, 'reasons': list(view.extra_reasons)})
    audit.record('send_confirmed', caller=caller, actor=actor, invoice=row, data={
        'mode': row.mode, 'total_cents': row.total_cents, 'plan': row.payment_plan, 'delivery': row.delivery,
        'generation': row.generation, 'customer_id': (row.customer_choice or {}).get('customer_id', ''),
        'fingerprint': row.fingerprint})


def _today(zone: str):
    try:
        return timezone.localdate(timezone=ZoneInfo(zone)) if zone else pricing.business_today()
    except (ZoneInfoNotFoundError, ValueError):
        return pricing.business_today()


def _due_problem(invoice: Invoice, today) -> bool:
    dates = {'due_full': invoice.due_full, 'due_deposit': invoice.due_deposit, 'due_balance': invoice.due_balance}
    return bool(pricing.check_due_dates(invoice.payment_plan, dates, today=today))


# --- Precheck (§2.4) --------------------------------------------------------------------------------

def precheck(invoice: Invoice, client) -> str | None:
    """Reads only: the first return_code that fails. A Zoho or Square that does not answer is no verdict."""
    gates = invoice.gates or {}
    now = flags.gates(bool(gates.get('is_test')))
    if flags.effective_mode() != 'live' or any(gates.get(name) != value for name, value in now.items()):
        return 'mode_changed'
    if flags.paused()[0]:
        return 'paused'
    account = invoice.account
    try:
        source = sources.gate(account.module, account.record_id)
    except Refusal as exc:
        if exc.code == 'zoho_down':
            raise WaitAgain(BACKOFF_S[1]) from None
        return {'test_only': 'test_only', 'not_found': 'source_changed'}.get(exc.code, 'mode_changed')
    if customers.test_code(invoice.recipient_name, invoice.recipient_email):
        return 'test_only'
    if (source.contact_id or '') != invoice.zoho_contact_id:
        return 'source_changed'
    if source.has_payment and not gates.get('paid_hint'):
        return 'payment_seen'
    account = sources.account_for(source)
    if scan.fresh_view(invoice, account, source, client).fingerprint != invoice.fingerprint:
        return 'scan_changed'
    if _due_problem(invoice, _today(invoice.timezone)):
        return 'due_past'
    if pricing.price_changed(invoice):
        return 'price_changed'
    place = locations.get(invoice.location_id)
    if place is None or not locations.usable(place):
        return 'location_bad'
    if limits.check_amounts(invoice, role=(invoice.confirmed_by or {}).get('role') or 'agent'):
        return 'mode_changed'   # the caps were lowered
    invoice.precheck_at = timezone.now()
    Invoice.objects.filter(pk=invoice.pk).update(precheck_at=invoice.precheck_at)
    return None


# --- The job (§2.4) ---------------------------------------------------------------------------------

@dataclass
class Job:
    invoice: Invoice
    token: str
    client: SquareClient

    def check(self) -> None:
        """A precheck that is fresh enough for the next write."""
        checked = self.invoice.precheck_at
        if checked is None or timezone.now() - checked > RECHECK:
            code = precheck(self.invoice, self.client)
            if code:
                raise Returned(code)

    def hold(self) -> None:
        """Before each write: still our lease, inside the window, and not stopped since the last check."""
        now = timezone.now()
        if now >= self.invoice.window_ends_at:
            raise _WindowOver
        if flags.control().paused:
            raise Returned('paused')
        if not self.mine().update(lease_until=now + timedelta(seconds=LEASE_S)):
            raise states.StageConflict(f'{self.invoice.ref} is not ours any more')

    def mine(self):
        return Invoice.objects.filter(pk=self.invoice.pk, stage='sending', lease_token=self.token)


class _WindowOver(Exception):
    """30 minutes after the confirm: no create and no publish any more."""


def process(invoice_id: int) -> str:
    """One run of the send job. It never sleeps: what must wait is tried again at `next_attempt_at` (tick)."""
    invoice = Invoice.objects.select_related('account').filter(
        pk=invoice_id, environment=flags.environment(), source='dcmn', mode='live').first()
    if invoice is None:
        return 'skipped'
    if invoice.stage == 'published':
        return _read_link(invoice)
    token = _take_lease(invoice, ('queued', 'sending'))
    if not token:
        return 'busy'
    job = Job(invoice, token, square_client('write'))
    try:
        if invoice.stage == 'queued':
            states.move(invoice, 'sending', expected={'queued'})
        return _attempt(job)
    except states.StageConflict:   # a webhook or a person was faster; the row says what happened
        _release(job)
        return 'conflict'
    except WaitAgain as exc:
        return _later(job, exc.seconds, 'wait')
    except SquareAuth as exc:
        return _undecided(job, exc) or _later(job, AUTH_WAIT_S, exc.code)
    except (SquareTransient, WriteBlocked) as exc:   # WriteBlocked: the reads of a decision, in mode off
        return _undecided(job, exc) or _later(job, _backoff(invoice, BACKOFF_S), exc.code)
    except Exception:
        _later(job, BACKOFF_S[1], 'crash')
        raise


def _attempt(job: Job) -> str:
    try:
        return _send(job)
    except Returned as exc:
        code = exc.code
    except _WindowOver:
        code = 'gave_up'
    except WriteBlocked:
        code = 'mode_changed'
    except BodyChanged:
        code = 'square:BODY_CHANGED'
        _alert_key(job.invoice, code)
    except SquareAuth:
        raise
    except SquarePermanent as exc:
        code = f'square:{exc.code}'[:60]
        Invoice.objects.filter(pk=job.invoice.pk).update(error_code=exc.code[:60], error_field=exc.field[:80])
        if exc.code == 'IDEMPOTENCY_KEY_REUSED':
            _alert_key(job.invoice, code)
        if exc.http_status == 410:
            alert_ops('square_version_retired', exc.op, 'Square retired an endpoint that we use',
                      f'{exc.op} answered 410.')
    if code == 'total_mismatch':
        alert_ops('billing_total_mismatch', job.invoice.ref, f'Square invoices: {job.invoice.ref} has another total',
                  f'Square calculated another total than DCMN for {job.invoice.ref}. Nothing was sent.')
    return _give_back(job.invoice, code)


def _alert_key(invoice: Invoice, code: str) -> None:
    alert_ops('billing_key_reused', invoice.ref, f'Square invoices: {invoice.ref} was stopped',
              f'{invoice.ref}: {code}. A request to Square was not the one of the first try. Nothing was sent.')


def _send(job: Job) -> str:
    invoice = job.invoice
    if timezone.now() >= invoice.window_ends_at:
        raise _WindowOver
    if invoice.square_invoice_id:   # an earlier run: the publish may have worked
        raw = job.client.get_invoice(invoice.square_invoice_id)
        if raw is not None and raw.status != 'DRAFT':
            return _published(invoice)
    for step in _steps(invoice).values():   # refused in a run that could not give it back: never asked twice
        if step.name in ('order', 'invoice', 'publish') and step.state == 'failed':
            conflict = step.name == 'publish' and step.http_status == 409
            raise Returned('draft_changed' if conflict else f'square:{step.error_code}')
    code = precheck(invoice, job.client)
    if code:
        raise Returned(code)
    invoice.refresh_from_db()   # the scan of the precheck may have matched an answer that was lost
    if not invoice.square_customer_id:
        job.check()
        job.hold()
        customers.resolve(invoice, job.client, before_write=job.hold)
    step = _steps(invoice).get('invoice')
    if step is None or step.state != 'ok':
        _compare_order(invoice, _order_step(job))
        _compare_invoice(invoice, _invoice_step(job))
    return _publish(job)


def _order_step(job: Job) -> SquareOrder:
    invoice = job.invoice
    if _done(invoice, 'order'):
        order = job.client.get_order(invoice.square_order_id)
        if order is None:
            raise Returned('draft_changed')
        return order
    body = {'idempotency_key': key(invoice, 'order'), 'order': _order_body(invoice)}
    return _step(job, 'order', body, lambda: job.client.create_order(body),
                 lambda order: {'square_order_id': order.id})


def _invoice_step(job: Job) -> SquareInvoice:
    invoice = job.invoice
    body = {'idempotency_key': key(invoice, 'invoice'), 'invoice': _invoice_body(invoice)}
    return _step(job, 'invoice', body, lambda: job.client.create_invoice(body),
                 lambda raw: {'square_invoice_id': raw.id, 'square_version': raw.version})


def _publish(job: Job) -> str:
    """The point of no return: the version of CreateInvoice, and everything as it was compared then."""
    invoice, client = job.invoice, job.client
    job.check()
    raw = client.get_invoice(invoice.square_invoice_id)
    if raw is None:
        raise Returned('draft_changed')
    if raw.status != 'DRAFT':
        return _published(invoice)
    if raw.version != invoice.square_version:
        raise Returned('draft_changed')
    _compare_invoice(invoice, raw)
    body = {'invoice_id': raw.id, 'version': raw.version}
    try:
        _step(job, 'publish', body, lambda: client.publish_invoice(
            raw.id, version=raw.version, key=key(invoice, 'publish')), lambda answer: {})
    except (SquareAuth, WriteBlocked):
        raise
    except SquarePermanent as exc:   # never repeated with another version: what does Square have now?
        now = client.get_invoice(raw.id)
        if now is not None and now.status != 'DRAFT':
            return _published(invoice)
        if isinstance(exc, SquareConflict) or now is None:
            raise Returned('draft_changed') from None
        raise
    return _published(invoice)


def _published(invoice: Invoice) -> str:
    """Square asks for the money now."""
    try:
        with transaction.atomic():
            states.move(invoice, 'published', expected={'sending', 'unknown'}, return_code='', error_code='',
                        next_attempt_at=timezone.now() + timedelta(seconds=URL_WAIT_S))
            audit.record('published', invoice=invoice, data={
                'square_invoice_id': invoice.square_invoice_id, 'generation': invoice.generation,
                'total_cents': invoice.total_cents, 'delivery': invoice.delivery}, **SYSTEM)
            sync.announce(invoice)
    except states.StageConflict:
        invoice.refresh_from_db()
        if invoice.stage != 'published':   # a webhook was faster
            raise
    return _read_link(invoice)


def _read_link(invoice: Invoice) -> str:
    """The first full read after the publish; again while Square has no link yet."""
    if invoice.next_attempt_at is None and invoice.public_url:
        return 'published'
    try:
        sync.sync_invoice(invoice.square_invoice_id, reason='send')
    except SquareError as exc:
        logger.warning('billing_send_sync_failed ref=%s code=%s', invoice.ref, exc.code)
    invoice.refresh_from_db()
    old = invoice.published_at is not None and timezone.now() - invoice.published_at > WINDOW
    wait = not (invoice.public_url and invoice.square_status) and not old   # later the reconcile job reads it
    Invoice.objects.filter(pk=invoice.pk).update(
        next_attempt_at=timezone.now() + timedelta(seconds=URL_WAIT_S) if wait else None)
    return 'published'


# --- Steps ------------------------------------------------------------------------------------------

def _steps(invoice: Invoice) -> dict[str, InvoiceStep]:
    return {step.name: step for step in invoice.steps.filter(generation=invoice.generation)}


def _done(invoice: Invoice, name: str) -> bool:
    step = _steps(invoice).get(name)
    return step is not None and step.state == 'ok'


def _step(job: Job, name: str, body: dict, call: Callable, ids: Callable):
    """One write: its key and body hash are saved before the call, its ids in one commit after it."""
    invoice, digest = job.invoice, body_hash(body)
    step = InvoiceStep.objects.get_or_create(
        invoice=invoice, name=name, generation=invoice.generation,
        defaults={'idempotency_key': key(invoice, name), 'body_sha256': digest})[0]
    if step.body_sha256 != digest:
        raise BodyChanged(name)
    if step.first_sent_at and timezone.now() - step.first_sent_at > KEY_MAX_AGE:
        raise Returned('gave_up')
    job.hold()
    was = step.state
    _set(step, state='sent', attempts=step.attempts + 1, first_sent_at=step.first_sent_at or timezone.now())
    try:
        answer = call()
    except (SquareTransient, SquareAuth, WriteBlocked) as exc:
        done = _maybe_done(exc)
        _set(step, state='unknown' if done or was in ('sent', 'unknown') else 'new', error_code=exc.code[:60],
             **({'finished_at': timezone.now()} if done else {}))
        raise
    except SquareError as exc:
        _set(step, state='failed', error_code=exc.code[:60], http_status=exc.http_status, finished_at=timezone.now())
        audit.record('step_failed', invoice=invoice, data={
            'step': name, 'code': exc.code, 'field': exc.field, 'generation': invoice.generation}, **SYSTEM)
        raise
    with transaction.atomic():
        values = ids(answer)
        _set(step, state='ok', square_id=answer.id, error_code='', finished_at=timezone.now())
        if values and not job.mine().update(**values):
            raise states.StageConflict(f'{invoice.ref} is not ours any more')
    for field, value in values.items():
        setattr(invoice, field, value)
    audit.record('step_ok', invoice=invoice, data={
        'step': name, 'square_id': answer.id, 'generation': invoice.generation}, **SYSTEM)
    return answer


def _maybe_done(exc: SquareError) -> bool:
    """Square may have done the work of a call that failed like this."""
    return isinstance(exc, SquareUnknown) or (exc.http_status or 0) >= 500 or exc.http_status == 408


def _set(step: InvoiceStep, **values) -> None:
    InvoiceStep.objects.filter(pk=step.pk).update(**values)
    for name, value in values.items():
        setattr(step, name, value)


# --- Compare ----------------------------------------------------------------------------------------

def _compare_order(invoice: Invoice, order: SquareOrder) -> None:
    mine = [(line.square_uid, line.name, str(line.quantity), line.unit_cents, line.discount_cents, line.total_cents)
            for line in invoice.lines.all()]
    theirs = [(line.uid, line.name, line.quantity, line.unit_cents, line.discount_cents, line.total_cents)
              for line in order.lines]
    if (sorted(mine) != sorted(theirs) or order.total_cents != invoice.total_cents
            or order.customer_id != invoice.square_customer_id or order.location_id != invoice.location_id):
        raise Returned('total_mismatch')


def _compare_invoice(invoice: Invoice, raw: SquareInvoice) -> None:
    if raw.customer_id != invoice.square_customer_id:
        raise Returned('recipient_changed')
    if invoice.delivery == 'email' and raw.recipient_email.strip().lower() != invoice.recipient_email:
        raise Returned('recipient_changed')
    theirs = [(item.type, item.due_date, item.computed_cents) for item in raw.requests]
    if [item[2] for item in theirs] != [item[2] for item in _requests(invoice)]:
        raise Returned('total_mismatch')
    methods = {name: bool(raw.methods.get(name)) for name in PAYMENT_METHODS}
    if (theirs != _requests(invoice) or raw.title != invoice.title or methods != PAYMENT_METHODS
            or raw.delivery_method != DELIVERY[invoice.delivery] or raw.order_id != invoice.square_order_id
            or raw.location_id != invoice.location_id):
        raise Returned('draft_changed')


# --- Giving back ------------------------------------------------------------------------------------

def _give_back(invoice: Invoice, code: str) -> str:
    """To a draft again, after reads have said what Square has: 'building', 'cleanup' or 'published'. A read that
    can not decide raises (SquareError, WaitAgain)."""
    invoice.refresh_from_db()
    if invoice.stage not in ('queued', 'sending', 'unknown'):
        raise states.StageConflict(f'{invoice.ref} is {invoice.stage}')
    reader = square_client('read')
    if not invoice.square_invoice_id:
        _locate(invoice, reader)
    if invoice.square_invoice_id:
        raw = reader.get_invoice(invoice.square_invoice_id)
        if raw is not None and raw.status != 'DRAFT':
            return _published(invoice)
        if raw is None:
            Invoice.objects.filter(pk=invoice.pk, stage=invoice.stage).update(square_invoice_id='')
    order_id = invoice.square_order_id
    states.return_to_draft(invoice, code)
    if invoice.stage == 'cleanup':
        _queue_cleanup(invoice)
        return 'cleanup'
    sync.announce_return(invoice)
    if order_id:
        _cancel_order(invoice, order_id)
    return 'building'


def _queue_cleanup(invoice: Invoice) -> None:
    from .tasks.send import cleanup_invoice   # the task imports this module

    transaction.on_commit(lambda: cleanup_invoice.delay(invoice.pk), robust=True)


def _locate(invoice: Invoice, reader) -> None:
    """Finds what a write without an answer has made; WaitAgain while a search can not prove that it made nothing."""
    steps = _steps(invoice)
    step, order_step = steps.get('invoice'), steps.get('order')
    if _open_question(step):
        found = next((raw for raw in reader.search_invoices(
            location_id=invoice.location_id, customer_id=invoice.square_customer_id)[0]
            if raw.order_id == invoice.square_order_id), None)
        if found is None:
            return _wait_for(step)
        Invoice.objects.filter(pk=invoice.pk, stage=invoice.stage).update(square_invoice_id=found.id)
    elif _open_question(order_step) and not invoice.square_order_id:
        found = next((order for order in reader.search_orders(
            customer_id=invoice.square_customer_id, location_id=invoice.location_id)
            if order.metadata.get('dcmn_invoice') == str(invoice.public_id)
            and order.metadata.get('dcmn_generation') == str(invoice.generation)), None)
        if found is None:
            return _wait_for(order_step)
        Invoice.objects.filter(pk=invoice.pk, stage=invoice.stage).update(square_order_id=found.id)
    elif not invoice.square_customer_id:
        _settle_customer(invoice, reader)
    invoice.refresh_from_db()


def _open_question(step: InvoiceStep | None) -> bool:
    """Square may have made the object of this step."""
    return step is not None and (step.state in ('sent', 'unknown') or step.error_code == 'IDEMPOTENCY_KEY_REUSED')


def _wait_for(step: InvoiceStep) -> None:
    """The search shows a new object late."""
    last = step.finished_at or step.first_sent_at
    if last is not None and timezone.now() - last < SETTLE:
        raise WaitAgain(BACKOFF_S[2])


def _settle_customer(invoice: Invoice, reader) -> None:
    for link in customers.reserved_by(invoice):
        customers.settle(link, reader)
        if link.state == 'creating':
            raise WaitAgain(BACKOFF_S[2])


def _cancel_order(invoice: Invoice, order_id: str) -> None:
    """Best effort: an OPEN order without an invoice asks nobody for money."""
    try:
        client = square_client('write')
        order = client.get_order(order_id)
        if order is not None and order.state == 'OPEN':
            client.cancel_order(order_id, version=order.version, location_id=order.location_id,
                                key=key(invoice, 'order_cancel'))
    except SquareError as exc:
        logger.warning('billing_order_not_canceled ref=%s code=%s', invoice.ref, exc.code)


def resolve_unknown(invoice: Invoice) -> str:
    """Reads at any age: published, cleanup or building, or still unknown."""
    if invoice.stage != 'unknown':
        return invoice.stage
    try:
        result = _give_back(invoice, 'gave_up')
    except (WaitAgain, SquareError, states.StageConflict) as exc:
        sync.alert_daily('billing_unknown', invoice.ref, f'Square invoices: {invoice.ref} is not decided',
                         f'It is not known if Square has {invoice.ref}. It is read again every 10 minutes and nothing '
                         'else can be sent on its record.')
        logger.warning('billing_unknown_undecided ref=%s why=%s', invoice.ref, type(exc).__name__)
        return 'unknown'
    logger.info('billing_unknown_resolved ref=%s result=%s', invoice.ref, result)
    return result


# --- Cleanup ----------------------------------------------------------------------------------------

def cleanup(invoice_id: int) -> str:
    """Remove our DRAFT from Square. It also runs while paused: it only stops something that could ask for money."""
    invoice = Invoice.objects.select_related('account').filter(
        pk=invoice_id, environment=flags.environment(), source='dcmn', stage='cleanup').first()
    if invoice is None:
        return 'skipped'
    token = _take_lease(invoice, ('cleanup',))
    if not token:
        return 'busy'
    if flags.effective_mode() != 'live':
        return _cleanup_later(invoice, token, MODE_WAIT_S, 'mode')
    try:
        raw = _remove_draft(invoice, square_client('write'))
        if raw is not None:   # somebody published it in Square
            states.promote(invoice, reason='cleanup')
            sync.announce(invoice)
            return _read_link(invoice)
        states.return_to_draft(invoice, invoice.return_code)
    except states.StageConflict:
        return 'conflict'
    except SquareError as exc:
        _alert_slow_cleanup(invoice)
        return _cleanup_later(invoice, token, _backoff(invoice, CLEANUP_BACKOFF_S), exc.code)
    sync.announce_return(invoice)
    return 'building'


def _remove_draft(invoice: Invoice, client: SquareClient) -> SquareInvoice | None:
    """None: there is no DRAFT any more. Else the invoice, which is not a DRAFT."""
    for _ in range(2):
        raw = client.get_invoice(invoice.square_invoice_id)
        if raw is None:
            return None
        if raw.status != 'DRAFT':
            return raw
        step = InvoiceStep.objects.get_or_create(
            invoice=invoice, name='delete', generation=invoice.generation,
            defaults={'idempotency_key': key(invoice, 'delete'), 'first_sent_at': timezone.now()})[0]
        _set(step, state='sent', attempts=step.attempts + 1)
        try:
            client.delete_invoice(raw.id, version=raw.version)
        except SquareConflict:   # changed meanwhile: read again
            _set(step, state='failed', error_code='VERSION_MISMATCH')
            continue
        except SquareError as exc:
            _set(step, state='unknown' if isinstance(exc, SquareUnknown) else 'failed', error_code=exc.code[:60])
            if exc.http_status == 404:
                return None
            raise
        _set(step, state='ok', square_id=raw.id, error_code='', finished_at=timezone.now())
        return None
    raise SquareTransient('VERSION_MISMATCH', op='delete_invoice')


def _cleanup_later(invoice: Invoice, token: str, seconds: int, code: str) -> str:
    Invoice.objects.filter(pk=invoice.pk, stage='cleanup', lease_token=token).update(
        lease_until=None, lease_token='', next_attempt_at=timezone.now() + timedelta(seconds=seconds),
        attempts=invoice.attempts + 1, error_code=code[:60])
    return 'cleanup'


def _alert_slow_cleanup(invoice: Invoice) -> None:
    returned = InvoiceAction.objects.filter(invoice=invoice, kind='returned').order_by('-pk').first()
    if returned is not None and timezone.now() - returned.created_at > CLEANUP_ALERT:
        sync.alert_daily('billing_cleanup', invoice.ref, f'Square invoices: a draft of {invoice.ref} is in Square',
                         f'The Square draft of {invoice.ref} could not be removed for an hour. It asks nobody for '
                         'money. Delete it in the Square dashboard if this goes on.')


# --- Cancel (§1.8) ----------------------------------------------------------------------------------

def cancel(invoice: Invoice, *, seen_version: int, seen_status: str, seen_paid_cents: int, reason: str,
           actor: Actor) -> Invoice:   # CancelChanged
    """Cancel an unpaid invoice of ours, only if it still is what the manager saw. Never repeated by itself."""
    if invoice.source != 'dcmn' or invoice.mode != 'live' or not invoice.square_invoice_id:
        raise ConfirmRefused('cancel_refused')
    client = _cancel_client()
    try:
        raw = client.get_invoice(invoice.square_invoice_id)
    except SquareAuth:
        raise ConfirmRefused('square_auth') from None
    except SquareError:
        raise ConfirmRefused('square_down') from None
    if raw is not None and raw.status == 'CANCELED' and lost_cancel(invoice):   # an earlier try did it
        return _canceled(invoice, actor, reason=reason, seen_status=seen_status, seen_paid_cents=seen_paid_cents,
                         version=seen_version)
    paid = sum(item.completed_cents for item in raw.requests) if raw is not None else 0
    if raw is None or (raw.version, raw.status, paid) != (seen_version, seen_status, seen_paid_cents):
        raise _cancel_changed(invoice, actor, 'changed')
    if raw.status not in CANCELABLE:
        raise ConfirmRefused('cancel_refused')
    step = InvoiceStep.objects.get_or_create(
        invoice=invoice, name='cancel', generation=invoice.generation,
        defaults={'idempotency_key': key(invoice, 'cancel'), 'first_sent_at': timezone.now()})[0]
    _set(step, state='sent', attempts=step.attempts + 1)
    try:
        client.cancel_invoice(raw.id, version=raw.version)
    except WriteBlocked:
        _set(step, state='failed', error_code='mode')
        raise ConfirmRefused('off') from None
    except SquareError as exc:
        maybe = _maybe_done(exc)
        _set(step, state='unknown' if maybe else 'failed', error_code=exc.code[:60])
        _try_sync(invoice)
        if invoice.square_status != 'CANCELED' or not maybe:
            raise _cancel_changed(invoice, actor, exc.code, cause='unknown' if maybe else _cause(exc)) from None
    return _canceled(invoice, actor, reason=reason, seen_status=seen_status, seen_paid_cents=seen_paid_cents,
                     version=seen_version)


def lost_cancel(invoice: Invoice) -> bool:
    """A cancel of ours was sent and its answer is not known."""
    return invoice.steps.filter(name='cancel', generation=invoice.generation, state__in=('sent', 'unknown')).exists()


def _canceled(invoice: Invoice, actor: Actor, *, reason: str, seen_status: str, seen_paid_cents: int,
              version: int) -> Invoice:
    invoice.steps.filter(name='cancel', generation=invoice.generation).update(
        state='ok', square_id=invoice.square_invoice_id, error_code='', finished_at=timezone.now())
    Invoice.objects.filter(pk=invoice.pk).update(cancel_reason=reason[:200])
    audit.record('canceled', caller=audit.caller_of(actor), actor=actor, invoice=invoice, data={
        'square_status': seen_status, 'paid_cents': seen_paid_cents, 'version': version})
    _try_sync(invoice)
    return invoice


def _cause(exc: SquareError) -> str:
    """Why a cancel surely did nothing (CancelChanged)."""
    if isinstance(exc, SquareConflict):
        return 'changed'
    if isinstance(exc, SquareAuth):
        return 'auth'
    return 'down' if isinstance(exc, SquareTransient) else 'refused'


def _cancel_client() -> SquareClient:
    if flags.effective_mode() != 'live':
        raise ConfirmRefused('off')
    return square_client('write', tries=1)


def _cancel_changed(invoice: Invoice, actor: Actor, code: str, *, cause: str = 'changed') -> CancelChanged:
    audit.record('cancel_refused', caller=audit.caller_of(actor), actor=actor, invoice=invoice, data={'code': code})
    _try_sync(invoice)
    return CancelChanged(invoice, cause)


def _try_sync(invoice: Invoice) -> None:
    try:
        sync.sync_invoice(invoice.square_invoice_id, reason='cancel', client=square_client('write', tries=1))
    except SquareError as exc:   # the webhook or the reconcile job brings it
        logger.warning('billing_cancel_sync_failed ref=%s code=%s', invoice.ref, exc.code)
    invoice.refresh_from_db()


# --- Leases -----------------------------------------------------------------------------------------

def _take_lease(invoice: Invoice, stages: tuple[str, ...]) -> str:
    """The token, or '' when another worker has the row."""
    now, token = timezone.now(), uuid.uuid4().hex
    free = Q(lease_until__isnull=True) | Q(lease_until__lte=now)
    taken = Invoice.objects.filter(free, pk=invoice.pk, stage__in=stages).update(
        lease_until=now + timedelta(seconds=LEASE_S), lease_token=token)
    if not taken:
        return ''
    invoice.refresh_from_db()
    return token


def _release(job: Job) -> None:
    Invoice.objects.filter(pk=job.invoice.pk, lease_token=job.token).update(lease_until=None, lease_token='')


def _backoff(invoice: Invoice, delays: tuple[int, ...]) -> int:
    return delays[min(invoice.attempts, len(delays) - 1)]


def _later(job: Job, seconds: int, code: str) -> str:
    job.mine().update(lease_until=None, lease_token='', next_attempt_at=_in(seconds), error_code=code[:60],
                      attempts=job.invoice.attempts + 1)
    return 'later'


def _undecided(job: Job, exc: SquareError) -> str:
    """After the window the reads could not decide: 'unknown', and the resolver goes on. Else ''."""
    invoice = job.invoice
    if invoice.window_ends_at is None or timezone.now() < invoice.window_ends_at:
        return ''
    try:
        states.move(invoice, 'unknown', expected={'sending'}, lease_until=None, lease_token='', next_attempt_at=None,
                    error_code=exc.code[:60])
    except states.StageConflict:
        return 'conflict'
    alert_ops('billing_unknown', invoice.ref, f'Square invoices: {invoice.ref} is not decided',
              f'Square did not answer for 30 minutes ({exc.code}). It is not known if {invoice.ref} was sent. It is '
              'read again every 10 minutes.')
    return 'unknown'


def _in(seconds: int) -> datetime:
    return timezone.now() + timedelta(seconds=seconds)


__all__ = ['cancel', 'cleanup', 'confirm', 'lost_cancel', 'precheck', 'preview_bodies', 'process', 'resolve_unknown']

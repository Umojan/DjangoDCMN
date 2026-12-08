"""What Square has for a client (DESIGN §2.9).

The scan reads Square once and keeps what it found in the cache for 30 minutes, the only place with the names and
emails of profiles. `load` shows that snapshot under the decisions of now, so a choice of the manager changes the
relation but not what was seen. A scan that fails is never "no invoices".
"""

import copy
import logging
import time
import uuid
from dataclasses import asdict
from datetime import timedelta
from typing import Any

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from crm.api_views import Refusal
from quotes.render import ET

from . import audit, customers, drafts, flags, link, locations, rules, sources, sync
from .models import Invoice, OrderAccount, SquareCustomerLink
from .pricing import business_today
from .square import transport
from .square.client import client as square_client
from .square.types import SquareAuth, SquareCustomer, SquareError, SquareInvoice, WriteBlocked
from .status import money_class
from .types import InvoiceRow, ProfileView, Recipient, RecipientInput, ScanView

logger = logging.getLogger(__name__)

CACHE_KEY = 'billing:scan:{scan_id}'
CACHE_S = 30 * 60
MAX_AGE_S = 10 * 60
CLOSED_DAYS = 365
MATTERS = ('open', 'paid')
OPEN_REASON, PAID_REASON, HINT_REASON = 'open', 'paid', 'payment_hint'   # ScanView.extra_reasons


# --- The panel --------------------------------------------------------------------------------------

def start(account: OrderAccount, *, recipient: Recipient, user) -> str:   # scan id; queues scan_client
    from .tasks.scan import scan_client   # the task imports this module

    scan_id = str(uuid.uuid4())
    _store(scan_id, {'state': 'running', 'code': '', 'started_at': time.time(), 'account_id': account.pk,
                     'user_id': user.pk, 'recipient': asdict(recipient)})
    try:
        scan_client.delay(scan_id)
    except Exception:   # the broker is down
        logger.exception('billing_scan_not_queued')
        fail(scan_id, 'square_down')
    return scan_id


def run(scan_id: str) -> None:
    entry = cache.get(CACHE_KEY.format(scan_id=scan_id))
    if entry is None or entry['state'] != 'running':
        return
    account = OrderAccount.objects.get(pk=entry['account_id'])
    try:
        source = sources.gate(account.module, account.record_id)
        found = collect(sources.account_for(source), Recipient(**entry['recipient']), source, _client(), exclude=None)
    except Refusal as exc:
        fail(scan_id, exc.code)
    except WriteBlocked as exc:
        fail(scan_id, 'off' if exc.code == 'mode' else 'not_configured')
    except SquareAuth:
        fail(scan_id, 'square_auth')
    except SquareError as exc:
        logger.warning('billing_scan_failed code=%s op=%s', exc.code, exc.op)
        fail(scan_id, 'square_down')
    except Exception:
        fail(scan_id, 'square_down')
        raise
    else:
        state = 'done' if transport.configured() else 'not_configured'
        _store(scan_id, {**entry, **found, 'state': state})
        audit.record('scan_done', caller='system', actor=audit.SYSTEM, account=account, data={
            'state': state, 'profiles': len(found['profiles']), 'rows': len(found['rows'])})


def _client():
    """None when there is no token: a dry run goes on with what the mirror knows."""
    return square_client('read') if transport.configured() else None


def fail(scan_id: str, code: str) -> None:
    entry = cache.get(CACHE_KEY.format(scan_id=scan_id))
    if entry is not None and entry['state'] == 'running':
        _store(scan_id, {**entry, 'state': 'failed', 'code': code})


def _store(scan_id: str, entry: dict) -> None:
    cache.set(CACHE_KEY.format(scan_id=scan_id), entry, CACHE_S)


def load(scan_id: str, *, account: OrderAccount, user) -> ScanView | None:   # scoped
    """The scan this login started for this record."""
    entry = cache.get(CACHE_KEY.format(scan_id=scan_id)) if scan_id else None
    if entry is None or (entry['account_id'], entry['user_id']) != (account.pk, user.pk):
        return None
    return _view(str(scan_id), entry, account, exclude=None)


def is_for(scan_id: str, recipient: Recipient) -> bool:
    """The scan looked for this email and phone."""
    entry = cache.get(CACHE_KEY.format(scan_id=scan_id)) or {}
    scanned = entry.get('recipient') or {}
    return (scanned.get('email_hash'), scanned.get('phone_hash')) == (recipient.email_hash, recipient.phone_hash)


def view_for(invoice: Invoice, client) -> ScanView:   # fresh, used by precheck
    """Raises crm.api_views.Refusal when the Zoho record can not be read."""
    source = sources.gate(invoice.account.module, invoice.account.record_id)
    return fresh_view(invoice, sources.account_for(source), source, client)


def fresh_view(invoice: Invoice, account: OrderAccount, source, client) -> ScanView:
    started = time.time()
    found = collect(account, customers.recipient_of(invoice), source, client, exclude=invoice)
    return _view('', {'state': 'done', 'code': '', 'started_at': started, **found}, account, exclude=invoice)


def stored_view(view: ScanView, invoice: Invoice, account: OrderAccount) -> ScanView:
    """The same scan with the invoices as the mirror has them now: an event since then is a difference."""
    entry = cache.get(CACHE_KEY.format(scan_id=view.scan_id))
    if entry is None or 'rows' not in entry:
        return view
    square_ids = {row['square_invoice_id'] for row in entry['rows']}
    rows = _rows(account, customers.recipient_of(invoice), square_ids, {}, exclude=invoice)
    profiles = [{**profile, 'also_other_contact': bool(customers.other_parties(profile['customer_id'], account))}
                for profile in entry['profiles']]
    return _view(view.scan_id, {**entry, 'rows': rows, 'profiles': profiles}, account, exclude=invoice)


def is_stale(view: ScanView, invoice: Invoice, account: OrderAccount) -> bool:
    """The mirror has other invoices, status words or amounts than this scan (a cancel, a webhook, an attach)."""
    if view.state not in ('done', 'not_configured'):
        return False
    live = stored_view(view, invoice, account)
    return live.fingerprint != view.fingerprint or _facts(live) != _facts(view)


def _facts(view: ScanView) -> set[tuple]:
    return {(row.public_id, row.status, row.square_status, row.paid_cents, row.balance_cents)
            for row in (*view.this, *view.loose, *view.other)}


# --- Reading ----------------------------------------------------------------------------------------

def collect(account: OrderAccount, recipient: Recipient, source, client, *, exclude: Invoice | None) -> dict[str, Any]:
    """JSON-able facts: the profiles and invoices of the client. `client` None: the local mirror only."""
    contact_id = source.contact_id
    profiles: list[SquareCustomer] = []
    overflow, hits = False, []
    if client is not None:
        party = customers.party_key(contact_id, account.module, account.record_id)
        profiles, overflow = customers.find_profiles(party, recipient, contact_id=contact_id, client=client)
        by_profile = {profile.id: _invoices_of(profile, client) for profile in profiles}
        hits = [raw for raws in by_profile.values() for raw in raws]
        sync.absorb(hits, client)
    else:
        by_profile = {}
    pending = customers.being_created(profiles, customers.match_hash(recipient))
    zoho = drafts.normalise(RecipientInput(source.name, source.email, source.phone))
    recipients = {raw.id: ', '.join(filter(None, (raw.recipient_name, raw.recipient_email))) for raw in hits}
    return {
        'profiles': [_profile(profile, by_profile[profile.id], recipient, zoho, account, contact_id)
                     for profile in profiles],
        'pending': sorted(pending), 'phone_overflow': overflow, 'paid_hint': source.has_payment,
        'contact_id': contact_id or '', 'rows': _rows(account, recipient, set(recipients), recipients, exclude=exclude),
        'contact_hash': customers.match_hash(recipient)}


def _invoices_of(profile: SquareCustomer, client) -> list[SquareInvoice]:
    return [raw for location in locations.every()
            for raw in client.search_invoices(location_id=location.id, customer_id=profile.id)[0]]


def _profile(profile: SquareCustomer, raws: list[SquareInvoice], recipient: Recipient, zoho: Recipient,
             account: OrderAccount, contact_id: str | None) -> dict[str, Any]:
    links = SquareCustomerLink.objects.filter(environment=flags.environment(), square_customer_id=profile.id)
    match = [word for word, true in (
        ('known', links.filter(state='active').exists()),
        ('reference', contact_id and profile.reference_id == contact_id),
        ('email', recipient.email and customers.email_of(profile) == recipient.email),
        ('phone', recipient.phone_e164 and customers.phone_of(profile) == recipient.phone_e164)) if true]
    name = ' '.join(part for part in (profile.given_name, profile.family_name) if part) or profile.company_name
    return {'customer_id': profile.id, 'name': name, 'email': profile.email, 'phone': profile.phone,
            'created': profile.created_at, 'match': match,
            'open_count': sum(raw.status in ('DRAFT', 'SCHEDULED', 'UNPAID', 'PARTIALLY_PAID', 'PAYMENT_PENDING')
                              for raw in raws),
            'also_other_contact': bool(customers.other_parties(profile.id, account)),
            'proof': customers.is_proof(profile, zoho, contact_id)}


def _rows(account: OrderAccount, recipient: Recipient, square_ids: set[str], recipients: dict[str, str], *,
          exclude: Invoice | None) -> list[dict[str, Any]]:
    """Every invoice of the client the mirror has, as it is now. Our own unsent rows are no invoices."""
    wanted = Q(square_invoice_id__in=square_ids) | Q(account__in=_family(account)) \
        | Q(decisions__account=account, decisions__decision='same')
    for name, value in (('email_hash', recipient.email_hash), ('email_hash', account.email_hash),
                        ('phone_hash', recipient.phone_hash), ('zoho_contact_id', account.zoho_contact_id),
                        ('account__zoho_contact_id', account.zoho_contact_id)):
        if value:   # an empty value never matches
            wanted |= Q(**{name: value})
    found = Invoice.objects.filter(wanted, environment=account.environment, mode='live').exclude(
        square_invoice_id='').exclude(square_status='DELETED').exclude(source='dcmn', square_status='DRAFT').exclude(
        ~Q(stage='published'), square_status='')
    if exclude is not None:
        found = found.exclude(pk=exclude.pk)
    today = business_today()
    rows = [_row(invoice, recipients.get(invoice.square_invoice_id, ''), today)
            for invoice in found.select_related('account').prefetch_related('lines').distinct()]
    return [row for row in rows if row['money_class'] in MATTERS
            or row['date'] >= (today - timedelta(days=CLOSED_DAYS)).isoformat()]


def _row(invoice: Invoice, recipient: str, today) -> dict[str, Any]:
    mine = invoice.source == 'dcmn'
    made = invoice.published_at or invoice.square_created_at or invoice.created_at
    unpaid = [str(item['due_date']) for item in invoice.requests if item.get('due_date')
              and item.get('completed_cents', 0) < item.get('computed_cents', 0)] if invoice.is_open else []
    names = [line.name for line in invoice.lines.all()][:3] if mine else invoice.line_names
    return {
        'pk': invoice.pk, 'square_invoice_id': invoice.square_invoice_id, 'public_id': str(invoice.public_id),
        'ref': invoice.ref, 'number': invoice.invoice_number, 'title': invoice.title,
        'date': timezone.localdate(made, ET).isoformat(),
        'total_cents': invoice.total_cents, 'paid_cents': invoice.paid_net_cents,
        'balance_cents': invoice.balance_due_cents, 'due': min(unpaid, default=''), 'status': invoice.status,
        'square_status': invoice.square_status, 'hand_made': not mine, 'line_names': tuple(names),
        'recipient': '' if mine else recipient, 'url': link.stable_url(invoice) if mine else invoice.public_url,
        # Just published and not read yet: it asks for money.
        'money_class': money_class(invoice, today=today) if invoice.square_status else 'open'}


def _family(account: OrderAccount) -> list[int]:
    return [member.pk for member in sources.family_of(account)]


# --- The view ---------------------------------------------------------------------------------------

def _view(scan_id: str, entry: dict, account: OrderAccount, *, exclude: Invoice | None) -> ScanView:
    rows = _related(entry.get('rows') or [], account, entry.get('contact_hash') or '')
    newest = sorted(rows, key=lambda row: row.date, reverse=True)
    grouped = {name: tuple(row for row in newest if row.relation == name)
               for name in ('this', 'loose', 'other')}
    due = [row for row in grouped['this'] if row.money_class in MATTERS]
    hint = bool(entry.get('paid_hint'))
    reasons = [reason for reason, true in (
        (OPEN_REASON, any(row.money_class == 'open' for row in due)),
        (PAID_REASON, any(row.money_class == 'paid' for row in due)), (HINT_REASON, hint)) if true]
    square_id = {row['public_id']: row['square_invoice_id'] for row in entry.get('rows') or []}
    profiles = tuple(ProfileView(**{**profile, 'match': tuple(profile['match'])})
                     for profile in entry.get('profiles') or [])
    ids = {profile.customer_id for profile in profiles}
    news = ids - customers.ours(ids) - set(entry.get('pending') or ())
    shared = {f'{profile.customer_id} shared' for profile in profiles
              if profile.also_other_contact and profile.customer_id in news}
    print_ = rules.fingerprint(
        rows=[(square_id[row.public_id], row.money_class) for row in due],
        undecided=[square_id[row.public_id] for row in grouped['loose'] if row.needs_decision],
        inflight=[invoice.public_id for invoice in in_flight(
            account, entry.get('contact_id') or '', entry.get('contact_hash') or '', exclude=exclude)],
        customers=news | shared, paid_hint=hint)
    return ScanView(
        scan_id=scan_id, state=entry['state'], code=entry['code'], age_s=int(time.time() - entry['started_at']),
        profiles=profiles, phone_overflow=bool(entry.get('phone_overflow')), **grouped, needs_extra=bool(reasons),
        extra_reasons=tuple(reasons), fingerprint=print_)


def in_flight(account: OrderAccount, contact_id: str, match_hash: str, *, exclude: Invoice | None) -> list[Invoice]:
    return rules.blocking_in_flight(account, family=_family(account), contact_id=contact_id, email_hash=match_hash,
                                    exclude=exclude)


def _related(rows: list[dict], account: OrderAccount, match_hash: str) -> list[InvoiceRow]:
    """The relation of now. The typed recipient counts beside the email of the record: the closer one wins."""
    invoices = Invoice.objects.select_related('account').in_bulk([row['pk'] for row in rows])
    family, decisions = _family(account), rules.decisions_of(account)
    client = copy.copy(account)
    client.email_hash = match_hash or account.email_hash
    related = []
    for row in rows:
        invoice = invoices.get(row['pk'])
        if invoice is None:
            continue
        seen = {rules.relation(invoice, who, family, decisions) for who in (account, client)}
        relation = next(word for word in ('this', 'loose', 'other') if word in seen)
        needs = relation == 'loose' and row['money_class'] in MATTERS
        shown = {name: value for name, value in row.items() if name not in ('pk', 'square_invoice_id')}
        related.append(InvoiceRow(**shown, relation=relation, needs_decision=needs))
    return related

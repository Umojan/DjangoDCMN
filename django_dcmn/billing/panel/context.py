"""The record a panel request works on (DESIGN §1.4) and what the templates show."""

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlencode

from django.conf import settings
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from crm import zoho
from quotes.models import GAQL_MODULE
from quotes.render import ET

from .. import customers, drafts, flags, link, locations, pricing, scan, sources, zoho_sync
from ..messages import panel as messages
from ..models import IN_FLIGHT_STAGES, Invoice, InvoiceDecision, OrderAccount
from ..money import fmt
from ..sources import SourceRecord
from ..square.types import SquareError
from ..titles import TITLES
from ..types import InvoiceRow, ProfileView, Recipient, RecipientInput, Role, ScanView
from . import forms
from .forms import phone_text
from .roles import is_manager, role_of

SCAN_KEY = 'billing:panel:scan:{}'
SCAN_TTL_S = 30 * 60          # as long as the scan itself (§2.1)
SCAN_FRESH_S = 10 * 60
CLOSED_ROW_DAYS = 365
CANCELABLE = frozenset({'SCHEDULED', 'UNPAID', 'PARTIALLY_PAID'})
CHIPS = {
    'Unpaid': 'unpaid', 'Deposit Paid': 'deposit', 'Partially Paid': 'deposit', 'Paid in Full': 'paid',
    'Canceled': 'canceled', 'Failed': 'failed', 'Refunded': 'refunded', 'Partially Refunded': 'refunded',
}
CLOSED_WORDS = {'Canceled': 'is canceled', 'Failed': 'failed', 'Refunded': 'is refunded',
                'Partially Refunded': 'is partially refunded', 'Paid in Full': 'is paid in full',
                'Deleted': 'was deleted in Square'}
TAB_NAMES = {'Deals': 'FBI Background Checks', 'I_9_Verification': 'I-9 Verification'}
SERVICES = {
    'federal': 'Federal apostille', 'apostille': 'Apostille', 'embassy': 'Embassy legalization',
    'notary': 'Mobile notary', 'ron': 'Online notary', 'i9': 'I-9', 'fingerprinting': 'Fingerprinting',
    'translation': 'Translation', 'triple-seal': 'Triple seal', '': 'Other',
}


@dataclass(frozen=True)
class PanelState:
    source: SourceRecord
    account: OrderAccount
    family: tuple[OrderAccount, ...]
    user: object
    role: Role
    origin: str
    cancel_only: bool = False   # the flags are closed for this record; one of our invoices may still be canceled


def panel_url(module: str, record_id: str, *, origin: str = '', name: str = 'billing_panel') -> str:
    """The absolute URL the Gmail sidebar opens; `name` is the panel."""
    base = str(getattr(settings, 'BASE_URL', '') or '').rstrip('/')
    return base + _url(name, module, record_id, origin)


def page_url(state: PanelState, **extra) -> str:
    return _url('billing_panel', state.source.module, state.source.record_id, state.origin, **extra)


def record_url(account: OrderAccount, origin: str, **extra) -> str:
    """The page of another record of the family."""
    return _url('billing_panel', account.module, account.record_id, origin, **extra)


def state_url(state: PanelState, **extra) -> str:
    return _url('billing_panel_state', state.source.module, state.source.record_id, state.origin, **extra)


def _url(name: str, module: str, record_id: str, origin: str, **extra) -> str:
    query = {'module': module, 'id': record_id} | ({'from': origin} if origin else {}) | extra
    return f'{reverse(name)}?{urlencode(query)}'


def screen_of(state: PanelState) -> tuple[Literal['invoice', 'review', 'result'], Invoice | None]:
    """What opens: the send in flight on the family, else the own draft, else a new page. Review has its own link."""
    sending = Invoice.objects.filter(account__in=state.family, source='dcmn', mode='live',
                                     stage__in=IN_FLIGHT_STAGES).order_by('pk').first()
    if sending is not None:
        return 'result', sending
    return 'invoice', Invoice.objects.filter(account=state.account, owner=state.user, source='dcmn',
                                             stage='building').first()


def find_invoice(state: PanelState, public_id: str, *, view: ScanView | None = None) -> Invoice | None:
    """An invoice of ours on this record's family, or a row of the scan this login made for this record."""
    try:
        key = uuid.UUID(str(public_id))
    except ValueError:
        return None
    invoice = Invoice.objects.select_related('account', 'owner', 'origin_account', 'discount_rule').filter(
        public_id=key, environment=state.account.environment).first()
    if invoice is None:
        return None
    if in_family(state, invoice) or (view is not None and str(key) in {row.public_id for row in all_rows(view)}):
        return invoice
    return None


def in_family(state: PanelState, invoice: Invoice) -> bool:
    return invoice.account_id in {account.pk for account in state.family}


def all_rows(view: ScanView) -> tuple[InvoiceRow, ...]:
    return (*view.this, *view.loose, *view.other)


# --- Scans ------------------------------------------------------------------------------------------

def start_scan(state: PanelState, recipient: Recipient, *, before: str = '') -> str:
    """`before`: the scan the manager reviewed, to say what is new."""
    scan_id = str(scan.start(state.account, recipient=recipient, user=state.user))
    cache.set(SCAN_KEY.format(scan_id), {'recipient': [recipient.email_hash, recipient.phone_hash], 'before': before},
              SCAN_TTL_S)
    return scan_id


def load_scan(state: PanelState, scan_id: str) -> ScanView | None:
    try:
        key = str(uuid.UUID(str(scan_id)))
    except ValueError:
        return None
    return scan.load(key, account=state.account, user=state.user)


def scanned_for(scan_id: str, recipient: Recipient) -> bool:
    facts = cache.get(SCAN_KEY.format(scan_id)) or {}
    return facts.get('recipient') == [recipient.email_hash, recipient.phone_hash]


def scan_before(scan_id: str) -> str:
    return (cache.get(SCAN_KEY.format(scan_id)) or {}).get('before', '')


def changes(old: ScanView | None, new: ScanView, source: SourceRecord) -> list[str]:
    """What is different from the reviewed scan, as far as the old one is still in the cache."""
    if old is None:
        return []
    before = {row.public_id: row for row in all_rows(old)}
    after = {row.public_id: row for row in all_rows(new)}
    texts = [messages.CHANGED['new'].format(invoice=row_name(row)) for key, row in after.items() if key not in before]
    texts += [messages.CHANGED['class'].format(invoice=row_name(row), status=chip(row)['word'])
              for key, row in after.items() if key in before and before[key].money_class != row.money_class]
    texts += [messages.CHANGED['gone'].format(invoice=row_name(row)) for key, row in before.items()
              if key not in after]
    if len({frozenset((item.customer_id, item.also_other_contact) for item in view.profiles)
            for view in (old, new)}) > 1:
        texts.append(messages.CHANGED['customers'])
    if not texts and source.has_payment:
        texts.append(messages.CHANGED['payment'])
    return texts


# --- Words ------------------------------------------------------------------------------------------

def day(value: date | str | None) -> str:
    """'Dec 7, 2026'; text that is no date stays as it is."""
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value[:10])
        except ValueError:
            return value
    return f'{value:%b} {value.day}, {value.year}' if value else ''


def clock(value: datetime) -> str:
    """'17:00 ET' of today, else 'Dec 3, 17:00 ET'."""
    local = timezone.localtime(value, ET)
    return f'{"" if local.date() == pricing.business_today() else f"{local:%b} {local.day}, "}{local:%H:%M} ET'


def percent(paid_cents: int, total_cents: int) -> int:
    return min(100, paid_cents * 100 // total_cents) if total_cents else 0


def number_of(number: str) -> str:
    return f'#{number}' if number else ''


def row_name(row: InvoiceRow) -> str:
    return ', '.join([number_of(row.number) or row.ref or 'a draft', fmt(row.total_cents)])


def chip(item: InvoiceRow | Invoice) -> dict[str, str]:
    """The word of a row or an invoice and its color."""
    if item.square_status == 'DRAFT':
        return {'word': messages.DRAFT_CHIP, 'css': 'draft'}
    if item.square_status == 'PAYMENT_PENDING':
        return {'word': messages.PENDING_CHIP, 'css': 'deposit'}
    return {'word': item.status or item.square_status.replace('_', ' ').capitalize() or 'unknown',
            'css': CHIPS.get(item.status, 'canceled')}


def module_name(module: str) -> str:
    """The name of the tab in Zoho: FINGERPRINT_SERVICES -> Fingerprint Services"""
    words = TAB_NAMES.get(module) or module.replace('_', ' ')
    return words.title() if words.isupper() else words


def record_name(account: OrderAccount) -> str:
    """'Apostille Services …717001'"""
    name = {'contact': 'Contact', 'quote': 'Quote'}.get(account.kind) or module_name(account.module)
    return f'{name} …{account.record_id[-6:]}'


def login_of(user) -> str:
    return user.get_username() if user is not None else 'Somebody'


def who_sends(invoice: Invoice) -> str:
    return (invoice.confirmed_by or {}).get('login') or login_of(invoice.owner)


def paused_text() -> str:
    paused, reason, _by = flags.paused()
    if not paused:
        return ''
    changed_by = flags.control().changed_by
    role = role_of(changed_by) if changed_by is not None else None
    return messages.CODES['paused'][1].format(role=f'the {role or "owner"}', reason=reason or '-')


# --- Every page -------------------------------------------------------------------------------------

def shell(state: PanelState, step: int) -> dict[str, Any]:
    source = state.source
    environment = flags.environment()
    badges = [('DRY RUN', flags.effective_mode() == 'dry_run'), ('SANDBOX', environment == 'sandbox'),
              ('DEMO', environment == 'fake'), ('TEST ONLY', flags.test_only()), ('PAUSED', flags.paused()[0])]
    return {
        'state': state, 'source': source, 'step': step, 'role': state.role, 'manager': is_manager(state.role),
        'badges': [word for word, on in badges if on], 'page_url': page_url(state), 'login': login_of(state.user),
        'details': [(label, text) for label, text in source.details if label != sources.CLOSED_LABEL],
        'closed_stage': next((text for label, text in source.details if label == sources.CLOSED_LABEL), ''),
        'dry_run': flags.effective_mode() == 'dry_run', 'paused': paused_text(), 'offline': messages.OFFLINE,
    }


# --- Screen 1 ---------------------------------------------------------------------------------------

def scan_context(state: PanelState, view: ScanView | None, values: forms.FormValues) -> dict[str, Any]:
    """The cards `Existing invoices` and `Square customer`."""
    scan_state = view.state if view is not None else 'running'
    context = {'scan': {'state': scan_state, 'id': view.scan_id if view else '', 'text': '', 'blocks': True},
               'payment_hint': state.source.payment_hint, 'msg': messages, 'values': values,
               'words': messages.RECORD_WORDS[state.account.kind]}
    if view is None or scan_state == 'running':
        return context
    if scan_state == 'failed':
        context['scan']['text'] = messages.CODES.get(view.code, messages.CODES['square_down'])[1]
        return context
    if scan_state == 'not_configured':
        context['scan'] |= {'text': messages.CODES['not_configured'][1], 'blocks': flags.effective_mode() != 'dry_run'}
    else:
        context['scan']['blocks'] = False
    today = pricing.business_today()
    sections = {name: [row_view(state, row, values, view) for row in getattr(view, name) if not _too_old(row, today)]
                for name in ('this', 'loose', 'other')}
    _mark_detachable(state, sections['this'])
    _mark_homes(state, [row for rows in sections.values() for row in rows])
    decide = [row for row in sections['loose'] if row['decide']]
    extra_texts = extra_sentences(state, view)
    context |= {
        'this': sections['this'], 'decide': decide,
        'other': [row for row in sections['loose'] if not row['decide']] + sections['other'],
        'other_summary': _open_summary([*view.loose, *view.other]),
        'nothing': not any(sections.values()), 'nothing_here': messages.NO_INVOICES_HERE[state.account.kind],
        'extra': {'needed': view.needs_extra, 'texts': extra_texts, 'ticked': values.extra,
                  'reason': values.extra_reason},
        'customer': customer_context(state, view, values),
    }
    return context


def _open_summary(rows: list[InvoiceRow]) -> str:
    """'2 open, $780.00 due' of the collapsed list."""
    due = [row.balance_cents for row in rows if row.money_class == 'open' and not row.needs_decision]
    return f'{len(due)} open, {fmt(sum(due))} due' if due else 'none open'


def _too_old(row: InvoiceRow, today: date) -> bool:
    try:
        made = date.fromisoformat(row.date[:10])
    except ValueError:
        return False
    return row.money_class == 'closed' and made < today - timedelta(days=CLOSED_ROW_DAYS)


def row_view(state: PanelState, row: InvoiceRow, values: forms.FormValues | None, view: ScanView) -> dict[str, Any]:
    return {
        'public_id': row.public_id, 'name': number_of(row.number) or row.ref or 'Draft', 'title': row.title,
        'date': day(row.date), 'due': day(row.due), 'total': fmt(row.total_cents), 'total_cents': row.total_cents,
        'paid': fmt(row.paid_cents) if row.paid_cents else '', 'balance': fmt(row.balance_cents),
        'chip': chip(row), 'open': row.money_class == 'open', 'hand_made': row.hand_made,
        'overdue': _overdue(row.due), 'percent': percent(row.paid_cents, row.total_cents),
        'ref': 'Made by hand' if row.hand_made else row.ref,
        'lines': ', '.join(row.line_names) if row.hand_made else '',
        'recipient': row.recipient if row.hand_made else '',
        'url': row.url if row.url.startswith(('https://', 'http://localhost', '/')) else '',
        'details': '' if row.hand_made else page_url(state, invoice=row.public_id, scan=view.scan_id),
        'decide': row.needs_decision, 'choice': values.decisions.get(row.public_id, '') if values else '',
        'detach': False, 'home': '',
    }


def _overdue(due: str) -> bool:
    return bool(due) and due[:10] < pricing.business_today().isoformat()


def _mark_detachable(state: PanelState, rows: list[dict]) -> None:
    found = {str(invoice.public_id): invoice for invoice in Invoice.objects.filter(
        public_id__in=[row['public_id'] for row in rows], account=state.account)}
    for row in rows:
        invoice = found.get(row['public_id'])
        row['detach'] = invoice is not None and may_detach(state, invoice)


def _mark_homes(state: PanelState, rows: list[dict]) -> None:
    """The record an invoice counts on, when it is not this one."""
    found = {str(invoice.public_id): invoice.account for invoice in Invoice.objects.filter(
        public_id__in=[row['public_id'] for row in rows], account__isnull=False).exclude(
        account=state.account).select_related('account')}
    for row in rows:
        if row['public_id'] in found:
            row['home'] = f'on {record_name(found[row["public_id"]])}'


def may_detach(state: PanelState, invoice: Invoice) -> bool:
    """An attached invoice: the own choice of today, else a manager."""
    if invoice.account_id != state.account.pk:
        return False
    if invoice.source == 'dcmn' and (invoice.origin_account_id in (None, invoice.account_id)
                                     or invoice.stage != 'published'):
        return False
    if is_manager(state.role):
        return True
    decision = InvoiceDecision.objects.filter(account=state.account, invoice=invoice, decision='same',
                                              by=state.user).first()
    return decision is not None and timezone.localdate(decision.at, ET) == pricing.business_today()


def may_cancel(state: PanelState, invoice: Invoice) -> bool:
    """The kind of invoice that can be canceled from this record; the role is checked apart."""
    return (invoice.source == 'dcmn' and invoice.mode == 'live' and invoice.stage == 'published'
            and in_family(state, invoice) and invoice.square_status in CANCELABLE)


def extra_sentences(state: PanelState, view: ScanView) -> list[str]:
    texts = [messages.EXTRA_OPEN.format(invoice=f'{row_name(row)}, {chip(row)["word"]}')
             for row in view.this if row.money_class == 'open']
    if state.source.has_payment or any(row.money_class == 'paid' for row in view.this):
        texts.append(messages.EXTRA_PAID)
    return texts


def customer_context(state: PanelState, view: ScanView, values: forms.FormValues) -> dict[str, Any]:
    chosen, one = values.customer, ''
    if len(view.profiles) == 1:
        profile = view.profiles[0]
        if not customers.may_be_another(profile):
            chosen = one = profile.customer_id
        elif not chosen and 'reference' in profile.match and not profile.also_other_contact \
                and customers.usable(profile.customer_id, profile.name):
            chosen = profile.customer_id   # made for this Contact, its email is another one now
    zoho_value = drafts.normalise(RecipientInput('', state.source.email, state.source.phone))
    return {
        'profiles': [profile_view(profile, chosen) for profile in view.profiles],
        'one': one,
        'new': chosen == 'new', 'overflow': view.phone_overflow,
        'zoho_email': zoho_value.email, 'zoho_phone': _digits(zoho_value.phone_e164),
    }


def profile_view(profile: ProfileView, chosen: str) -> dict[str, Any]:
    return {'id': profile.customer_id, 'name': profile.name or 'No name', 'email': profile.email,
            'email_key': profile.email.strip().lower(), 'phone': phone_text(profile.phone),
            'phone_key': _digits(profile.phone),
            'created': day(profile.created), 'open_count': profile.open_count, 'other': profile.also_other_contact,
            'proof': profile.proof, 'chosen': profile.customer_id == chosen}


def _digits(phone: str) -> str:
    return ''.join(char for char in phone if char.isdigit())[-10:]


def offices() -> list[tuple[str, str]]:
    """(id, name) of the active Square locations; empty when Square can not be read."""
    try:
        return [(location.id, location.name) for location in locations.active()]
    except SquareError:
        return []


def items_context(state: PanelState, values: forms.FormValues) -> dict[str, Any]:
    today = pricing.business_today()
    offered = pricing.offered_items(on=today)
    fixed = forms.fixed_fees()
    own = pricing.MODULE_SERVICES.get(state.source.module, ())
    groups: dict[str, list] = {}
    for item in sorted((item for item in offered if item.kind not in forms.FEES),
                       key=lambda item: item.service_key not in own):
        label = SERVICES.get(item.service_key, item.service_key.replace('-', ' ').capitalize())
        groups.setdefault(label, []).append((item.code, item.name, f'{fmt(item.amount_cents)}'
                                             + (f' / {item.unit_label}' if item.unit_label else '')))
    discounts = pricing.offered_discounts(role=state.role, service_keys=own, on=today)
    control = flags.control()
    return {
        'groups': list(groups.items()), 'titles': TITLES,
        'fees': [{'kind': kind, 'place': f'fee-{kind}', 'label': label, 'fee': values.fees[kind],
                  'fixed': [(item.code, item.name, fmt(item.amount_cents)) for item in fixed.get(kind, ())]}
                 for kind, label in forms.FEES.items()],
        'other_allowed': state.role != 'agent' or not control.other_charge_managers_only,
        'discounts': [(rule.code, _effect(rule), rule.kind) for rule in discounts],
        'prices_json': {
            'items': {item.code: {'name': item.name, 'cents': item.amount_cents, 'unit': item.unit_label,
                                  'off': item.kind == 'service' and item.discountable, 'key': item.service_key}
                      for item in offered},
            'discounts': {rule.code: {'kind': rule.kind, 'bp': rule.percent_bp, 'cap': rule.cap_cents,
                                      'keys': rule.service_keys} for rule in discounts},
        },
        'today': today.isoformat(), 'last_day': (today + timedelta(days=pricing.MAX_DUE_DAYS)).isoformat(),
    }


def _effect(rule) -> str:
    """'Follow-up 10% (max $50.00)'."""
    if rule.kind == 'manual':
        return f'{rule.name} (up to {fmt(rule.cap_cents)})'
    percent = f'{rule.percent_bp / 100:g}%'
    return f'{rule.name if percent in rule.name else f"{rule.name} {percent}"} (max {fmt(rule.cap_cents)})'


def quote_row(state: PanelState) -> dict[str, str] | None:
    """`From quote Q-482913`."""
    quote_id = state.source.quote_id
    if not quote_id:
        return None
    submission = state.account.quote
    tab = sources.SOURCE_MAPS[GAQL_MODULE].tab
    return {'ref': submission.reference if submission is not None else 'request', 'url': zoho.record_url(tab, quote_id)}


def zoho_changes(state: PanelState, seen: str, recipient: Recipient) -> list[dict[str, str]]:
    """The email and phone that were corrected in Zoho since `seen` and are not the ones of this invoice. The draft
    stays as it was saved: an email may be typed for this invoice only."""
    old_email, _, old_phone = seen.partition(' ')
    now = drafts.normalise(RecipientInput('', state.source.email, state.source.phone))
    found = (('email', old_email, now.email_hash, recipient.email_hash, now.email),
             ('phone', old_phone, now.phone_hash, recipient.phone_hash, phone_text(now.phone_e164)))
    return [{'field': field, 'value': value, 'text': messages.ZOHO_NOW.format(value=value or f'no {field}')}
            for field, old, new, mine, value in found if seen and new not in (old, mine)]


def invoice_context(state: PanelState, values: forms.FormValues, *, draft: Invoice | None, view: ScanView | None,
                    scan_id: str) -> dict[str, Any]:
    others = Invoice.objects.filter(account=state.account, source='dcmn', stage='building', owner__isnull=False) \
        .exclude(owner=state.user).select_related('owner').order_by('pk')
    office_list = offices()
    recipient = drafts.normalise(forms.recipient_input(values))
    seen = draft.zoho_seen if draft is not None else drafts.zoho_stamp(state.source)
    return {
        **shell(state, 1), **scan_context(state, view, values), **items_context(state, values),
        'values': values, 'draft': draft, 'scan_id': scan_id, 'poll_url': state_url(state, scan=scan_id),
        'started': messages.STARTED_AT.format(time=clock(draft.created_at)) if draft is not None else '',
        'other_drafts': [messages.OTHER_DRAFT.format(who=login_of(row.owner), time=clock(row.created_at))
                         for row in others],
        'offices': office_list if len(office_list) > 1 else [],
        'bad_phone': 'bad_phone' in recipient.problems, 'quote': quote_row(state),
        'zoho_seen': seen, 'zoho_changes': zoho_changes(state, seen, recipient),
        'is_contact': state.account.kind == 'contact', 'orders_url': state_url(state, orders=1),
        'item_rows': [(f'row-{index}', row) for index, row in enumerate(values.rows)], 'blank': forms.Row(),
    }


# --- Review -----------------------------------------------------------------------------------------

def chosen_profile(draft: Invoice, view: ScanView | None) -> ProfileView | None:
    customer_id = (draft.customer_choice or {}).get('customer_id', '')
    return next((item for item in (view.profiles if view else ()) if item.customer_id == customer_id), None)


def email_block(draft: Invoice, view: ScanView | None) -> str:
    """Why Square can not email this invoice: a code of messages.EMAIL_BLOCKS, or ''."""
    if not draft.recipient_email:
        return 'no_email'
    if flags.test_only() and draft.recipient_email not in flags.test_emails():
        return 'test_email'
    profile = chosen_profile(draft, view)
    if profile is None:
        return ''
    if not profile.email:
        return '' if (draft.customer_choice or {}).get('add_email') else 'not_in_square'
    return 'differs' if profile.email.strip().lower() != draft.recipient_email else ''


def schedule(invoice: Invoice) -> list[dict[str, str]]:
    """The payments the client is asked for."""
    if invoice.payment_plan == 'deposit':
        return [{'label': 'Deposit now', 'amount': fmt(invoice.deposit_cents), 'due': day(invoice.due_deposit)},
                {'label': 'Balance', 'amount': fmt(invoice.balance_cents_planned), 'due': day(invoice.due_balance)}]
    return [{'label': 'Full payment', 'amount': fmt(invoice.total_cents), 'due': day(invoice.due_full)}]


def payments(invoice: Invoice) -> list[dict[str, str]]:
    """The schedule with what Square says about each payment."""
    if not invoice.requests:
        return schedule(invoice)
    found = []
    for item in invoice.requests:
        done, asked = item.get('completed_cents', 0), item.get('computed_cents', 0)
        due = str(item.get('due_date') or '')
        word, css = ('', '')
        if asked and done >= asked:
            word, css = 'paid', 'paid'
        elif invoice.is_open and _overdue(due):
            word, css = 'overdue', 'overdue'
        label = 'Full payment' if len(invoice.requests) == 1 else str(item.get('type', '')).capitalize()
        found.append({'label': label, 'amount': fmt(asked), 'due': day(due), 'word': word, 'css': css})
    return found


def line_views(invoice: Invoice) -> list[dict[str, Any]]:
    typed_by = login_of(invoice.owner)
    return [{'name': line.name, 'note': line.note, 'quantity': line.quantity, 'unit': fmt(line.unit_cents),
             'gross': fmt(line.quantity * line.unit_cents), 'typed_by': '' if line.price_item_id else typed_by}
            for line in invoice.lines.all()]


def review_context(state: PanelState, draft: Invoice, view: ScanView | None, *, nonce: str) -> dict[str, Any]:
    profile, blocked = chosen_profile(draft, view), email_block(draft, view)
    delivery = draft.delivery or ('link' if blocked or state.origin == 'gmail' else 'email')
    if blocked:
        delivery = 'link'
    if draft.payment_plan == 'deposit':
        email_button = f'Send {fmt(draft.deposit_cents)} deposit invoice'
    else:
        email_button = f'Send {fmt(draft.total_cents)} invoice'
    choice = (draft.customer_choice or {}).get('customer_id', '')
    ready = view is not None and (view.state == 'done' or (
        view.state == 'not_configured' and flags.effective_mode() == 'dry_run'))
    shown = scan_context(state, view, forms.FormValues())
    rows = shown.get('this', []) + shown.get('decide', []) + shown.get('other', [])
    decided = {str(row.invoice.public_id): row.decision for row in
               InvoiceDecision.objects.filter(account=state.account).select_related('invoice')}
    office_names = dict(offices())
    return {
        **shell(state, 2), **shown, 'draft': draft, 'lines': line_views(draft), 'nonce': nonce,
        'amounts': amounts(draft), 'schedule': schedule(draft), 'delivery': delivery,
        'email_blocked': messages.EMAIL_BLOCKS[blocked].format(email=profile.email if profile else '')
        if blocked else '',
        'email_button': email_button, 'link_button': 'Create link',
        'profile': profile and profile_view(profile, choice),
        'profile_id': f'…{choice[-6:]}' if profile else messages.NEW_PROFILE,
        'prints': (f'{profile.name}, {profile.email or "no email"}' if profile and profile.name
                   else (profile.email if profile else '')) or (profile and 'No name and no email'),
        'same_total': [row for row in rows if row['total_cents'] == draft.total_cents],
        'decisions': [(row, decided[row['public_id']]) for row in rows if row['public_id'] in decided],
        'office': office_names.get(draft.location_id, ''), 'ready': ready, 'phone': phone_text(draft.recipient_phone),
        'checking': view is None or view.state == 'running',
        'poll_url': state_url(state, scan=str(draft.scan_id)), 'review_url': page_url(state, review=draft.public_id),
        'warn_email': messages.WARN_EMAIL, 'warn_link': messages.WARN_LINK, 'dry_run_note': messages.DRY_RUN_NOTE,
        'cancel_note': messages.CANCEL_MANAGER if is_manager(state.role) else messages.CANCEL_AGENT,
        'extra_reason': draft.extra_reason if draft.is_extra else '',
        'zoho_changes': zoho_changes(state, draft.zoho_seen, customers.recipient_of(draft)),
        'zoho_now': drafts.zoho_stamp(state.source),
    }


def amounts(invoice: Invoice) -> dict[str, str]:
    return {'subtotal': fmt(invoice.subtotal_cents), 'discount': fmt(invoice.discount_cents),
            'has_discount': invoice.discount_cents, 'total': fmt(invoice.total_cents),
            'discount_name': invoice.discount_rule.name if invoice.discount_rule else ''}


# --- Result -----------------------------------------------------------------------------------------

def progress(invoice: Invoice) -> int:
    """The step of messages.STEPS the job is at."""
    names = set(invoice.steps.filter(generation=invoice.generation).values_list('name', flat=True))
    if 'publish' in names:
        return 3
    if 'order' in names:
        return 2
    return 1 if invoice.precheck_at else 0


def progress_text(state: PanelState, invoice: Invoice) -> str:
    """The sentence of an invoice in flight; '' for the sender, who sees the steps."""
    if invoice.stage == 'cleanup':
        return messages.IN_CLEANUP
    if invoice.stage == 'unknown':
        return messages.IN_UNKNOWN
    if (invoice.confirmed_by or {}).get('staff_user_id') == state.user.pk:
        return ''
    return messages.SENDING_NOW.format(who=who_sends(invoice), ref=invoice.ref)


def zoho_line(invoice: Invoice) -> str:
    if not zoho_sync.gate_open():
        return messages.ZOHO_CLOSED
    return messages.ZOHO_LINES[invoice.account.zoho_state]


def result_context(state: PanelState, invoice: Invoice) -> dict[str, Any]:
    number = number_of(invoice.invoice_number) or invoice.ref
    if invoice.delivery == 'email':
        headline = messages.SENT_EMAIL.format(email=invoice.recipient_email or 'the client', number=number)
    else:
        headline = messages.SENT_LINK.format(number=number)
    cancelable = may_cancel(state, invoice) and flags.effective_mode() == 'live'
    closed_now = CLOSED_WORDS.get(chip(invoice)['word'], '')
    dead = invoice.square_status in ('CANCELED', 'FAILED', 'DELETED')
    return {
        **shell(state, 0 if closed_now else 3), 'invoice': invoice, 'number': number, 'headline': headline,
        'chip': chip(invoice), 'closed_now': closed_now, 'amounts': amounts(invoice), 'schedule': schedule(invoice),
        'payments': [] if dead else payments(invoice), 'dead': dead,
        'percent': percent(invoice.paid_net_cents, invoice.total_cents),
        'lines': line_views(invoice), 'in_flight': invoice.stage in IN_FLIGHT_STAGES, 'steps': messages.STEPS,
        'progress': progress(invoice) if invoice.stage in IN_FLIGHT_STAGES else 0,
        'progress_text': progress_text(state, invoice) if invoice.stage in IN_FLIGHT_STAGES else '',
        'still_working': messages.STILL_WORKING, 'poll_url': state_url(state, invoice=invoice.public_id),
        'self_url': page_url(state, invoice=invoice.public_id),
        'paid': fmt(invoice.paid_net_cents), 'balance': fmt(invoice.balance_due_cents),
        'refunded': fmt(invoice.refunded_cents) if invoice.refunded_cents else '',
        'refund_pending': fmt(invoice.refund_pending_cents) if invoice.refund_pending_cents else '',
        'sent_by': who_sends(invoice),
        'sent_on': day(timezone.localdate(invoice.published_at, ET)) if invoice.published_at else '',
        'link': link.stable_url(invoice) if invoice.stage == 'published' else '',
        'copied': messages.COPIED, 'copy_by_hand': messages.COPY_BY_HAND,
        'zoho_state': invoice.account.zoho_state if invoice.account and zoho_sync.gate_open() else '',
        'zoho_line': zoho_line(invoice) if invoice.stage == 'published' and invoice.account else '',
        'may_cancel': cancelable, 'may_detach': may_detach(state, invoice),
        'cancel_role': messages.CODES['cancel_role'][1],
    }


def flat(body: Any, path: str = '') -> list[tuple[str, str]]:
    """The dry-run bodies as rows of a table; money as dollars."""
    if isinstance(body, dict) and set(body) == {'amount', 'currency'}:
        return [(path, f'{fmt(body["amount"])} {body["currency"]}')]
    if isinstance(body, dict):
        return [row for key, value in body.items()
                for row in flat(value, f'{path} · {_words(key)}' if path else _words(key).capitalize())]
    if isinstance(body, (list, tuple)):
        return [row for index, value in enumerate(body, start=1) for row in flat(value, f'{path} {index}')]
    return [(path, 'yes' if body is True else 'no' if body is False else str(body))]


def _words(key: str) -> str:
    return key.replace('_', ' ')


def family_note(state: PanelState, invoice: Invoice) -> str:
    """Where an invoice is, when it is not on this record."""
    if invoice.account_id == state.account.pk:
        return ''
    if not in_family(state, invoice):
        return 'This invoice is on another order of this client.'
    return {'quote': 'This invoice is on the quote.', 'order': 'This invoice is on another order of this quote.',
            'contact': 'This invoice is on the Contact.'}[invoice.account.kind]


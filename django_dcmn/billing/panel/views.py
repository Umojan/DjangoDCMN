"""The invoice panel (DESIGN §1): Django templates, no SPA.

`GET /billing/panel/?module=&id=` opens a Zoho record; the record is in the URL of each tab. Every POST carries `op`.
Invoices, drafts and scans are found by public id inside this record and this login only.
"""

import logging
import re
import time
import uuid
from functools import wraps
from typing import Any
from urllib.parse import urlencode

from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods
from rest_framework.throttling import SimpleRateThrottle

from crm.api_views import Refusal
from crm.limits import Budget
from quotes.antispam import client_ip
from quotes.validation import short_text

from .. import audit, customers, drafts, flags, limits, rules, scan, send, sources, states, sync
from ..errors import CancelChanged, ConfirmRefused
from ..messages import panel as messages
from ..models import IN_FLIGHT_STAGES, Invoice, OrderAccount
from ..money import fmt
from ..security import login_is_fresh
from ..square.types import SquareAuth, SquareError
from ..types import Actor, CustomerChoice, Recipient, ScanView
from . import forms
from .context import CANCELABLE, SCAN_FRESH_S, PanelState, amounts, changes, chip, family_note, find_invoice, flat, \
    in_family, invoice_context, load_scan, login_of, may_cancel, may_detach, module_name, number_of, offices, \
    page_url, paused_text, progress, record_name, record_url, result_context, review_context, scan_before, \
    scan_context, scanned_for, screen_of, shell, start_scan, who_sends, zoho_changes
from .roles import is_manager, role_of

logger = logging.getLogger(__name__)

OPS = ('rescan', 'review', 'edit', 'send', 'start_over', 'detach', 'cancel', 'copied')
ORDERS_BUDGET_S = 8
NONCE_LENGTH = 32
ZOHO_STAMP = re.compile(r'[0-9a-f]{0,64} [0-9a-f]{0,64}')   # drafts.zoho_stamp
# Not `no-referrer`: with it a browser posts our own forms with `Origin: null`, which the CSRF check refuses. Other
# sites (Zoho, Square) get nothing either way.
REFERRER_POLICY = 'same-origin'
CANCEL_REASON_MIN, CANCEL_REASON_MAX = 3, 200
CANCEL_CODES = {'changed': 'cancel_changed', 'unknown': 'cancel_failed', 'auth': 'square_auth', 'down': 'cancel_down',
                'refused': 'cancel_denied'}   # CancelChanged.cause
TO_SCREEN_1 = frozenset({'need_decision', 'need_extra', 'need_customer', 'need_checked', 'need_mail', 'due_past',
                         'no_recipient', 'price_changed', 'scan_changed', 'location_bad', 'test_name', 'test_email',
                         'test_profile'})


class Stop(Exception):
    """The request ends with this answer."""

    def __init__(self, response: HttpResponse):
        super().__init__(response.status_code)
        self.response = response


class PanelThrottle(SimpleRateThrottle):
    """`billing_panel`: 60/min per login; the polls of open pages are counted apart."""

    scope = 'billing_panel'

    def __init__(self, ident: str):
        super().__init__()
        self.ident = ident

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': self.ident}


# --- Every answer -----------------------------------------------------------------------------------

def guarded(view):
    """Safe headers on every answer, and one sentence for a crash."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        try:
            response = view(request, *args, **kwargs)
        except Stop as stop:
            response = stop.response
        except Exception:
            logger.exception('billing_panel_failed')
            response = closed(request, 'crash')
        response['Cache-Control'] = 'no-store'
        response['Referrer-Policy'] = REFERRER_POLICY
        response['X-Frame-Options'] = 'DENY'
        response['X-Robots-Tag'] = 'noindex'
        return response
    return wrapper


def closed(request, code: str, *, message: str = '', status: int = 0, login: str = '', back: str = '',
           back_text: str = 'Reload', result: str = '', invoices=()) -> HttpResponse:
    """A page with one sentence. `login`: where to come back after a sign-in. `invoices`: what can be canceled."""
    default_status, text = messages.CODES[code]
    context = {'code': code, 'message': message or text, 'back': back, 'back_text': back_text, 'result': result,
               'invoices': invoices,
               'login_url': f'{reverse("admin:login")}?{urlencode({"next": login})}' if login else '',
               'signed_in': request.user.is_authenticated}
    return render(request, 'billing/panel/closed.html', context, status=status or default_status)


def enter(request) -> Any:
    """The role of the person, or Stop: flags, login, group."""
    if flags.effective_mode() == 'off':
        raise Stop(closed(request, 'off'))
    if not request.user.is_authenticated:
        raise Stop(closed(request, 'sign_in', login=request.get_full_path()))
    role = role_of(request.user)
    if role is None:
        raise Stop(closed(request, 'not_in_group'))
    return role


def throttle(request, kind: str) -> None:
    if not PanelThrottle(f'{kind}:{request.user.pk}').allow_request(request, None):
        raise Stop(closed(request, 'clicks'))


def actor_of(user) -> Actor:
    return {'kind': 'staff', 'staff_user_id': user.pk, 'login': login_of(user)}


def redirect(url: str) -> HttpResponseRedirect:
    return HttpResponseRedirect(url)


def need_fresh_login(request, *, back: str, message: str = '') -> None:
    if not login_is_fresh(request):
        raise Stop(closed(request, 'reauth', message=message, login=back))


# --- Entry ------------------------------------------------------------------------------------------

@guarded
@require_http_methods(['GET', 'POST'])
def panel(request):
    """GET, POST /billing/panel/?module=&id=[&from=gmail][&contact=][&review=|&invoice=&scan=]"""
    role = enter(request)
    throttle(request, 'panel')
    op = 'detach' if request.POST.get('detach') else request.POST.get('op', '')
    state = _open(request, role, sent=_sent_invoice(request, op))
    if request.method == 'POST':
        if op not in OPS or (state.cancel_only and op != 'cancel'):
            return closed(request, 'bad_request', back=page_url(state))
        return HANDLERS[op](request, state)
    if state.cancel_only:
        return _result_page(request, state)
    if request.GET.get('link'):
        return _pasted(request, state)
    if 'review' in request.GET:
        return _review_get(request, state)
    if 'invoice' in request.GET:
        return _result_page(request, state)
    screen, invoice = screen_of(state)
    if screen == 'result':
        return _show_result(request, state, invoice)
    return _invoice_page(request, state, invoice)


def _open(request, role, *, sent: Invoice | None = None) -> PanelState:
    """`sent`: an invoice of ours to show or cancel also when the flags are closed for its record (§6.2)."""
    module, record_id = request.GET.get('module', ''), request.GET.get('id', '')
    closed_flag = ''
    try:
        try:
            source = sources.gate(module, record_id)
        except Refusal as refusal:
            if sent is None or refusal.code not in ('test_only', 'module_not_allowed'):
                raise
            closed_flag, source = refusal.code, sources.gate_to_cancel(module, record_id)
    except Refusal as refusal:
        raise Stop(closed(request, refusal.code, message=refusal.message, status=refusal.http_status,
                          invoices=_to_cancel(refusal.code, module, record_id))) from None
    account = sources.account_for(source)
    if not _same_client(source, account, request.GET.get('contact', '')):
        raise Stop(closed(request, 'other_client'))
    origin = 'gmail' if request.GET.get('from') == 'gmail' else ''
    state = PanelState(source=source, account=account, family=tuple(sources.family_of(account)), user=request.user,
                       role=role, origin=origin, cancel_only=bool(closed_flag))
    if closed_flag and not in_family(state, sent):
        raise Stop(closed(request, closed_flag))
    return state


def _to_cancel(code: str, module: str, record_id: str) -> list[tuple[str, str]]:
    """(name, page) of the unpaid invoices of a record the flags are closed for."""
    if code not in ('test_only', 'module_not_allowed'):
        return []
    found = Invoice.objects.filter(
        environment=flags.environment(), account__module=module, account__record_id=record_id, source='dcmn',
        mode='live', stage='published', square_status__in=CANCELABLE).order_by('-pk')
    return [(f'{number_of(invoice.invoice_number) or invoice.ref}, {fmt(invoice.total_cents)}',
             f'{reverse("billing_panel")}?' + urlencode({'module': module, 'id': record_id,
                                                         'invoice': invoice.public_id})) for invoice in found]


def _sent_invoice(request, op: str) -> Invoice | None:
    """The published invoice that this request cancels or shows."""
    data = request.GET if request.method == 'GET' else request.POST
    if request.method == 'POST' and op != 'cancel':
        return None
    try:
        key = uuid.UUID(data.get('invoice', ''))
    except ValueError:
        return None
    return Invoice.objects.filter(public_id=key, environment=flags.environment(), source='dcmn', mode='live',
                                  stage='published').first()


def _same_client(source, account: OrderAccount, contact_id: str) -> bool:
    """The record was picked on the page of a Contact: the same Contact or the same email."""
    if not contact_id or source.contact_id == contact_id:
        return True
    contact = OrderAccount.objects.filter(environment=account.environment, module='Contacts',
                                          record_id=contact_id).first()
    return bool(contact and contact.email_hash and contact.email_hash == account.email_hash)


def _pasted(request, state: PanelState):
    """A pasted Zoho link on the page of a Contact opens that record."""
    target = sources.parse_zoho_url(request.GET['link'])
    if target is None or target[0] not in flags.sources_allowed():
        return _invoice_page(request, state, screen_of(state)[1], code='bad_link')
    query = {'module': target[0], 'id': target[1]} | ({'from': state.origin} if state.origin else {})
    if state.account.kind == 'contact':
        query['contact'] = state.source.record_id
    return redirect(f'{reverse("billing_panel")}?{urlencode(query)}')


# --- Polls ------------------------------------------------------------------------------------------

@guarded
@require_GET
def panel_state(request):
    """GET /billing/panel/state/?module=&id=&scan=|&invoice=|&orders=1. Zoho is read only when a page part is made."""
    role = enter(request)
    throttle(request, 'poll')
    if 'orders' in request.GET:
        return _orders_part(request, _open(request, role))
    account = OrderAccount.objects.filter(
        environment=flags.environment(), module=request.GET.get('module', ''),
        record_id=request.GET.get('id', '')).first()
    if account is None or account.module not in flags.sources_allowed():
        return closed(request, 'not_found')
    if 'invoice' in request.GET:
        return _invoice_state(request, account)
    try:
        scan_id = str(uuid.UUID(request.GET.get('scan', '')))
    except ValueError:
        return closed(request, 'not_found')
    view = scan.load(scan_id, account=account, user=request.user)
    if view is None:
        return closed(request, 'not_found')
    if view.state == 'running':
        response = HttpResponse('')
    else:
        state = _open(request, role)
        draft = screen_of(state)[1]
        values = forms.from_draft(draft) if draft is not None and draft.stage == 'building' \
            else forms.from_source(state.source)
        response = render(request, 'billing/panel/_scan.html', scan_context(state, view, values))
    response['X-Scan-State'] = view.state
    return response


def _invoice_state(request, account: OrderAccount):
    family = [member.pk for member in sources.family_of(account)]
    try:
        public_id = uuid.UUID(request.GET.get('invoice', ''))
    except ValueError:
        return closed(request, 'invoice_gone')
    invoice = Invoice.objects.filter(public_id=public_id, account__in=family, source='dcmn').first()
    if invoice is None:
        return closed(request, 'invoice_gone')
    return JsonResponse({'stage': invoice.stage, 'step': progress(invoice),
                         'done': invoice.stage not in IN_FLIGHT_STAGES})


def _orders_part(request, state: PanelState):
    """The orders of a Contact (§1.10)."""
    found, partial = sources.find_orders(state.source.email, state.source.contact_id or state.source.record_id,
                                         budget=Budget(time.monotonic() + ORDERS_BUDGET_S))
    contact = state.source.record_id
    rows = [{'title': order.title or order.record_id, 'module': module_name(order.module),
             'closed': sources.is_closed(order), 'order': sources.SOURCE_MAPS[order.module].kind == 'order',
             'details': ', '.join(f'{label}: {text}' if text.isdigit() else text for label, text in order.details[:2]),
             'url': f'{reverse("billing_panel")}?' + urlencode(
                 {'module': order.module, 'id': order.record_id} | ({'from': state.origin} if state.origin else {})
                 | {'contact': contact})} for order in found]
    open_rows = [row for row in rows if not row['closed']]
    count = sum(row['order'] for row in open_rows)   # a quote is listed, and is no order
    note = messages.NO_ORDER_PICKED.format(count=count, orders='order' if count == 1 else 'orders') if count else ''
    return render(request, 'billing/panel/_orders.html', {
        'open_rows': open_rows, 'closed_rows': [row for row in rows if row['closed']], 'note': note,
        'partial': messages.ORDERS_PARTIAL if partial else ''})


# --- Screen 1 ---------------------------------------------------------------------------------------

def _invoice_page(request, state: PanelState, draft: Invoice | None, *, code: str = '', text: str = '',
                  values: forms.FormValues | None = None, scan_id: str = '', problems=(), status: int = 0):
    """`scan_id`: the scan the values belong to; without one that is usable, and still true, a new scan starts."""
    if values is None:
        values = forms.from_draft(draft) if draft is not None else forms.from_source(state.source)
    recipient = drafts.normalise(forms.recipient_input(values))
    scan_id = scan_id or (str(draft.scan_id) if draft is not None and draft.scan_id else '')
    view = _usable(load_scan(state, scan_id)) if scan_id else None
    if view is None or (draft is not None and scan.is_stale(view, draft, state.account)):
        scan_id = start_scan(state, recipient)
        view = load_scan(state, scan_id)
        audit.record('panel_opened', caller='panel', actor=actor_of(state.user), account=state.account,
                     ip=client_ip(request), data={'from': state.origin})
    context = invoice_context(state, values, draft=draft, view=view, scan_id=scan_id)
    if code:
        default_status, default_text = messages.CODES[code]
        error = {'code': code, 'text': text or default_text, 'place': PLACES.get(code, '')}
        status = status or default_status
        if problems:
            problems = [*problems, error]
        else:
            context['error'] = error
    if problems:
        context['problems'] = problems
        context['bad'] = {problem['place'] for problem in problems}
        status = status or 400
    if 'corrected' in request.GET and draft is not None:
        context['notice'] = messages.CANCELED_CORRECT
    if draft is not None and draft.return_code and not (code or problems):
        context['returned'] = messages.RETURNED.format(reason=messages.return_reason(draft.return_code))
    return render(request, 'billing/panel/invoice.html', context, status=status or 200)


PLACES = {'need_decision': 'decide', 'need_extra': 'extra', 'need_customer': 'customer', 'need_checked': 'customer',
          'need_mail': 'customer', 'bad_link': 'link', 'no_recipient': 'email', 'location_bad': 'location',
          'test_name': 'name', 'test_email': 'email', 'test_profile': 'customer'}


def _usable(view: ScanView | None) -> ScanView | None:
    """A scan to open a page with: not failed and under 10 minutes."""
    return view if view is not None and view.state != 'failed' and view.age_s < SCAN_FRESH_S else None


def _draft_of(request, state: PanelState) -> tuple[Invoice, int]:
    """(draft, rev) of a POST; the first POST makes the draft."""
    public_id, rev = request.POST.get('draft', ''), request.POST.get('rev', '')
    if public_id:
        draft = drafts.find_draft(public_id, account=state.account, user=state.user)
        if draft is None:
            raise Stop(closed(request, 'draft_gone', back=page_url(state), back_text='Open the panel'))
        return draft, int(rev) if rev.isascii() and rev.isdigit() else -1
    draft = drafts.open_draft(state.account, state.user, source=state.source)
    if draft.revision:   # another window made it
        raise ConfirmRefused('stale_draft')
    seen = request.POST.get('zoho', '')   # Zoho as it was when this page was made, not as it is now
    if ZOHO_STAMP.fullmatch(seen) and seen != draft.zoho_seen:
        draft.zoho_seen = seen
        draft.save(update_fields=['zoho_seen'])
    return draft, 0


def _refusable(handler):
    """A ConfirmRefused that no screen handled."""
    @wraps(handler)
    def wrapper(request, state: PanelState):
        try:
            return handler(request, state)
        except ConfirmRefused as refused:
            return closed(request, refused.code, message=refused_text(state, refused), back=page_url(state),
                          result=_in_flight_url(state) if refused.code == 'in_flight' else '')
    return wrapper


def _in_flight_url(state: PanelState) -> str:
    screen, invoice = screen_of(state)
    return page_url(state, invoice=invoice.public_id) if screen == 'result' else ''


def refused_text(state: PanelState, refused: ConfirmRefused) -> str:
    text, control = messages.CODES[refused.code][1], flags.control()
    if refused.code == 'paused':
        return paused_text()
    if refused.code == 'over_limit':
        cap = refused.data.get('limit_cents') or limits.total_cap(state.role, control=control,
                                                                  live_check=limits.live_check())
        return text.format(limit=fmt(cap),
                           whom='the owner' if is_manager(state.role) else 'a manager')
    if refused.code == 'in_flight':
        screen, invoice = screen_of(state)
        sending = invoice if screen == 'result' else Invoice.objects.filter(
            ref=refused.data.get('ref', ''), source='dcmn').first()
        return text.format(who=refused.data.get('login') or (who_sends(sending) if sending else 'Somebody'),
                           ref=refused.data.get('ref') or (sending.ref if sending else ''))
    return text


def _save(state: PanelState, draft: Invoice, rev: int, values: forms.FormValues, *, scan_id: str,
          choice: CustomerChoice | None = None):
    """drafts.save with the form; (quote, places of the lines)."""
    lines, places = forms.line_inputs(values)
    quote = drafts.save(
        draft, rev=rev, recipient=forms.recipient_input(values), choice=choice, lines=lines,
        payment=forms.payment_input(values), scan_id=scan_id, extra=forms.extra_confirm(values), delivery=None,
        role=state.role, actor=actor_of(state.user))
    return quote, places


def problem_views(state: PanelState, codes, places: list[str]) -> list[dict[str, str]]:
    """Problem codes as sentences with the element they belong to."""
    control, found = flags.control(), []
    for problem in codes:
        code, _, where = problem.partition(':')
        place = places[int(where) - 1] if where.isdigit() and 0 < int(where) <= len(places) else where
        if code == 'over_limit':
            cap = limits.typed_cap(state.role, control=control) if place else \
                limits.total_cap(state.role, control=control, live_check=limits.live_check())
            text = messages.CODES['over_limit'][1].format(
                limit=fmt(cap), whom='the owner' if is_manager(state.role) else 'a manager')
        else:
            text = messages.PROBLEMS.get(code) or messages.CODES[code][1]
        found.append({'code': code, 'text': text, 'place': place or PROBLEM_PLACES.get(code, 'items')})
    return found


PROBLEM_PLACES = {
    'no_recipient': 'email', 'bad_email': 'email', 'bad_title': 'title', 'bad_plan': 'plan', 'bad_discount': 'discount',
    'discount_unused': 'discount', 'discount_reason': 'discount_note', 'extra_reason': 'extra',
}


def _values_of(request, state: PanelState) -> forms.FormValues:
    values = forms.from_post(request.POST)
    office_ids = _office_ids()
    if not values.location and office_ids:
        values.location = office_ids[0]
    return values


def _office_ids() -> list[str]:
    return [location_id for location_id, _ in offices()] or flags.location_ids()


@_refusable
def _rescan(request, state: PanelState):
    """`Look again`: the form is kept, the scan is made for what is typed now."""
    draft, rev = _draft_of(request, state)
    values = _values_of(request, state)
    scan_id = start_scan(state, drafts.normalise(forms.recipient_input(values)))
    _save(state, draft, rev, values, scan_id=scan_id, choice=forms.customer_choice(
        values, add_email=values.add_email, add_phone=values.add_phone))
    return _invoice_page(request, state, draft, values=values, scan_id=scan_id)


@_refusable
def _review(request, state: PanelState):
    draft, rev = _draft_of(request, state)
    values = _values_of(request, state)
    scan_id = request.POST.get('scan', '')
    view = load_scan(state, scan_id)
    recipient = drafts.normalise(forms.recipient_input(values))
    if values.mail == 'profile':   # "Send to <the email of the profile>"
        profile = next((item for item in (view.profiles if view else ()) if item.customer_id == values.customer), None)
        if profile is not None and profile.email:
            values.email, values.mail = profile.email, ''
            recipient = drafts.normalise(forms.recipient_input(values))

    if view is None or not scanned_for(scan_id, recipient):
        scan_id = start_scan(state, recipient)
        quote, places = _save(state, draft, rev, values, scan_id=scan_id,
                              choice=CustomerChoice(customer_id=values.customer) if values.customer else None)
        return _invoice_page(request, state, draft, values=values, scan_id=scan_id, code='new_scan',
                             problems=problem_views(state, quote.problems, places))

    choice, choice_code = _choice(state, values, view, recipient)
    quote, places = _save(state, draft, rev, values, scan_id=scan_id, choice=choice)
    found = problem_views(state, quote.problems, places)
    if any(problem['code'] == 'over_limit' for problem in found):
        audit.record('reviewed', caller='panel', actor=actor_of(state.user), invoice=draft, ip=client_ip(request),
                     data={'refused': 'over_limit', 'total_cents': quote.total_cents})
    live = flags.effective_mode() == 'live'   # a dry run makes no profile
    test_code = customers.test_code(recipient.name, recipient.email) if live else ''
    code = _scan_code(view) or test_code or choice_code or _decision_code(values, view)
    if found or code:
        status = 403 if any(problem['code'] == 'over_limit' for problem in found) else 0
        return _invoice_page(request, state, draft, values=values, scan_id=scan_id, problems=found, code=code,
                             status=status)
    if values.location and _office_ids() and values.location not in _office_ids():
        return _invoice_page(request, state, draft, values=values, scan_id=scan_id, code='location_bad')

    wanted = {row.public_id: values.decisions[row.public_id] for row in view.loose if row.needs_decision}
    if wanted:
        rules.decide(state.account, wanted, actor=actor_of(state.user))
        view = load_scan(state, scan_id) or view
    if view.needs_extra and not values.extra:   # also after "For this order" on an open or paid invoice
        return _invoice_page(request, state, draft, values=values, scan_id=scan_id, code='need_extra')
    if len(view.profiles) > 1 or (view.profiles and choice.customer_id == customers.NEW):
        audit.record('customer_picked', caller='panel', actor=actor_of(state.user), invoice=draft,
                     data={'customer_id': choice.customer_id, 'of': len(view.profiles)})
    audit.record('reviewed', caller='panel', actor=actor_of(state.user), invoice=draft, ip=client_ip(request),
                 data={'rev': draft.revision, 'total_cents': draft.total_cents})
    _stamp(draft, view.fingerprint)
    return redirect(page_url(state, review=draft.public_id))


def _stamp(draft: Invoice, fingerprint: str) -> None:
    """The scan result the manager has seen, until the draft is saved again."""
    Invoice.objects.filter(pk=draft.pk, stage='building', revision=draft.revision).update(fingerprint=fingerprint)


def _scan_code(view: ScanView) -> str:
    if view.state == 'running':
        return 'scan_running'
    if view.state == 'failed':
        return view.code if view.code in messages.CODES else 'square_down'
    if view.state == 'not_configured' and flags.effective_mode() != 'dry_run':
        return 'not_configured'
    return ''


def _decision_code(values: forms.FormValues, view: ScanView) -> str:
    if any(values.decisions.get(row.public_id) not in ('same', 'not') for row in view.loose if row.needs_decision):
        return 'need_decision'
    return ''


def _choice(state: PanelState, values: forms.FormValues, view: ScanView, recipient: Recipient
            ) -> tuple[CustomerChoice | None, str]:
    """The Square customer of the form, checked against the scan: (choice, code)."""
    if view.state not in ('done', 'not_configured'):
        return None, ''
    profiles = {profile.customer_id: profile for profile in view.profiles}
    if not profiles:
        return CustomerChoice(customer_id='new'), ''
    if values.customer == 'new' and (len(profiles) > 1 or customers.may_be_another(view.profiles[0])):
        choice = CustomerChoice(customer_id='new', checked=values.checked)
        return choice, '' if values.checked else 'need_checked'
    profile = profiles.get(values.customer)
    if profile is None:
        return None, 'need_customer'
    if flags.effective_mode() == 'live' and not customers.usable(profile.customer_id, profile.name):
        return None, 'test_profile'
    in_zoho = drafts.normalise(forms.RecipientInput('', state.source.email, state.source.phone))
    choice = CustomerChoice(
        customer_id=profile.customer_id,
        add_email=bool(values.add_email and profile.proof and not profile.email and recipient.email
                       and recipient.email == in_zoho.email),
        add_phone=bool(values.add_phone and profile.proof and not profile.phone and recipient.phone_e164
                       and recipient.phone_e164 == in_zoho.phone_e164))
    differs = profile.email and recipient.email and profile.email.strip().lower() != recipient.email
    return choice, 'need_mail' if differs and values.mail != 'link' else ''


@_refusable
def _edit(request, state: PanelState):
    """Back from Review."""
    return redirect(page_url(state))


@_refusable
def _start_over(request, state: PanelState):
    draft = drafts.find_draft(request.POST.get('draft', ''), account=state.account, user=state.user)
    if draft is None:
        return closed(request, 'draft_gone', back=page_url(state), back_text='Open the panel')
    drafts.start_over(draft, actor=actor_of(state.user))
    return redirect(page_url(state))


@_refusable
def _detach(request, state: PanelState):
    """`Not for this order` on an attached invoice of this record. A form of screen 1 is kept as the draft."""
    back = page_url(state)
    need_fresh_login(request, back=back, message=messages.REAUTH_ACTION)
    invoice = find_invoice(state, request.POST.get('detach') or request.POST.get('invoice', ''))
    if invoice is None or invoice.account_id != state.account.pk:
        return closed(request, 'invoice_gone', back=back)
    if not may_detach(state, invoice):
        return closed(request, 'detach_refused', back=back)
    if 'line_item' in request.POST or 'draft' in request.POST:
        draft, rev = _draft_of(request, state)
        values = _values_of(request, state)
        _save(state, draft, rev, values, scan_id=request.POST.get('scan', ''), choice=forms.customer_choice(
            values, add_email=values.add_email, add_phone=values.add_phone))
    rules.detach(invoice, actor=actor_of(state.user))
    return redirect(back)


# --- Review -----------------------------------------------------------------------------------------

def _review_page(request, state: PanelState, *, refused: ConfirmRefused | None = None):
    draft = drafts.find_draft(request.GET.get('review', ''), account=state.account, user=state.user)
    if draft is None:
        screen, invoice = screen_of(state)   # it was sent meanwhile, or started over
        return _show_result(request, state, invoice) if screen == 'result' else redirect(page_url(state))
    if not draft.total_cents or not draft.fingerprint:   # saved again since the review, or never reviewed
        return _invoice_page(request, state, draft)
    view = load_scan(state, str(draft.scan_id))
    seen = draft.fingerprint
    if view is None or view.age_s >= SCAN_FRESH_S or (view.state == 'failed' and 'again' in request.GET):
        view = _scan_again(state, draft)
    if view is not None and view.state in ('done', 'not_configured') and view.fingerprint != seen:
        if refused_now := _blocking(state, draft):
            raise refused_now
        before = load_scan(state, scan_before(str(draft.scan_id)))
        texts = changes(before, view, state.source)
        return _invoice_page(request, state, draft, code='scan_changed',
                             text=' '.join([*texts, messages.CODES['scan_changed'][1]]))
    context = review_context(state, draft, view, nonce=uuid.uuid4().hex)
    context['checking_text'] = messages.CHECKING
    status = 200
    if refused is not None and refused.code != 'paused':   # every page says so already
        status = messages.CODES[refused.code][0]
        context['error'] = {'text': refused_text(state, refused)}
    return render(request, 'billing/panel/review.html', context, status=status)


@_refusable
def _review_get(request, state: PanelState):
    return _review_page(request, state)


def _scan_again(state: PanelState, draft: Invoice) -> ScanView | None:
    """A new scan for a reviewed draft; the fingerprint the manager saw stays, to compare with."""
    seen, stored = draft.fingerprint, forms.stored_inputs(draft)
    scan_id = start_scan(state, drafts.normalise(stored['recipient']), before=str(draft.scan_id or ''))
    drafts.save(draft, rev=draft.revision, scan_id=scan_id, role=state.role, actor=actor_of(state.user), **stored)
    _stamp(draft, seen)
    draft.fingerprint = seen
    return load_scan(state, scan_id)


@_refusable
def _send(request, state: PanelState):
    nonce = request.POST.get('nonce', '')
    if len(nonce) != NONCE_LENGTH or not nonce.isalnum():
        return closed(request, 'bad_request', back=page_url(state))
    first = Invoice.objects.filter(send_nonce=nonce, account=state.account, owner=state.user).first()
    if first is not None:   # a double click, or a resend by the browser
        return redirect(page_url(state, invoice=first.public_id))
    draft, rev = _draft_of(request, state) if request.POST.get('draft') else (None, 0)
    if draft is None:
        return closed(request, 'bad_request', back=page_url(state))
    review_url = page_url(state, review=draft.public_id)
    need_fresh_login(request, back=review_url)
    delivery = request.POST.get('delivery', '')
    if delivery not in drafts.DELIVERIES:
        return _send_refused(request, state, draft, ConfirmRefused('need_delivery'))
    if request.POST.get('zoho') != drafts.zoho_stamp(state.source) \
            and zoho_changes(state, draft.zoho_seen, customers.recipient_of(draft)):   # corrected since this Review
        return redirect(review_url)
    try:
        draft = drafts.set_delivery(draft, rev=rev, delivery=delivery)
        if not draft.fingerprint:   # not the result of a Review
            raise ConfirmRefused('scan_changed')
        view = load_scan(state, str(draft.scan_id))
        if view is None or view.age_s >= SCAN_FRESH_S:   # Review looks again by itself
            return redirect(review_url)
        invoice = send.confirm(draft, rev=rev, role=state.role, actor=actor_of(state.user), nonce=nonce)
    except ConfirmRefused as refused:
        if refused.code == 'nonce_used':
            first = Invoice.objects.filter(send_nonce=nonce, account=state.account).first()
            return redirect(page_url(state, invoice=first.public_id) if first else page_url(state))
        return _send_refused(request, state, draft, refused)
    return redirect(page_url(state, invoice=invoice.public_id))


def _blocking(state: PanelState, draft: Invoice) -> ConfirmRefused | None:
    """Somebody else is sending to this client now."""
    sending = scan.in_flight(state.account, state.source.contact_id or '', draft.email_hash or draft.phone_hash,
                             exclude=draft)
    return ConfirmRefused('in_flight', {'ref': sending[0].ref, 'login': who_sends(sending[0])}) if sending else None


def _send_refused(request, state: PanelState, draft: Invoice, refused: ConfirmRefused):
    if refused.code in ('stale_draft', 'in_flight', 'off', 'module_not_allowed', 'test_only'):
        raise refused
    draft.refresh_from_db()
    if refused.code == 'scan_changed':
        _look_again(state, draft)
    if refused.code in TO_SCREEN_1:
        return _invoice_page(request, state, draft, code=refused.code, text=refused_text(state, refused))
    request.GET = request.GET.copy()
    request.GET['review'] = str(draft.public_id)
    return _review_page(request, state, refused=refused)


def _look_again(state: PanelState, draft: Invoice) -> None:
    """The review is over: the list is read again and the customer is chosen again."""
    scan_id = start_scan(state, customers.recipient_of(draft), before=str(draft.scan_id or ''))
    Invoice.objects.filter(pk=draft.pk, stage='building', revision=draft.revision).update(
        scan_id=scan_id, fingerprint='', customer_choice=states.choose_again(draft.customer_choice))
    draft.refresh_from_db()


# --- Result -----------------------------------------------------------------------------------------

def _result_page(request, state: PanelState):
    view = load_scan(state, request.GET.get('scan', '')) if request.GET.get('scan') else None
    invoice = find_invoice(state, request.GET.get('invoice', ''), view=view)
    if invoice is None or invoice.source != 'dcmn':
        return closed(request, 'invoice_gone', back=page_url(state), back_text='Open the panel')
    return _show_result(request, state, invoice)


def _show_result(request, state: PanelState, invoice: Invoice, *, code: str = ''):
    if invoice.stage in ('building', 'discarded'):   # returned to its owner, or started over
        return redirect(page_url(state))
    context = result_context(state, invoice)
    context['family_note'] = family_note(state, invoice)
    if code:
        context['error'] = {'text': messages.CODES[code][1]}
    if invoice.stage == 'dry_run':
        bodies = send.preview_bodies(invoice)
        context['bodies'] = [(name.replace('_', ' ').capitalize(), flat(body)) for name, body in bodies.items()]
        context['dry_run_text'] = messages.DRY_RUN
    return render(request, 'billing/panel/result.html', context,
                  status=messages.CODES[code][0] if code else 200)


@_refusable
def _copied(request, state: PanelState):
    """The link was copied (audit only; sent by the page itself)."""
    invoice = find_invoice(state, request.POST.get('invoice', ''))
    if invoice is None or invoice.source != 'dcmn' or invoice.stage != 'published':
        return closed(request, 'invoice_gone')
    audit.record('link_copied', caller='panel', actor=actor_of(state.user), invoice=invoice, ip=client_ip(request))
    return HttpResponse(status=204)


# --- Cancel -----------------------------------------------------------------------------------------

@_refusable
def _cancel(request, state: PanelState):
    """First the page with what Square has now; with `seen_version` the cancel itself. Never repeated by itself."""
    invoice = find_invoice(state, request.POST.get('invoice', ''))
    if invoice is None or not in_family(state, invoice):
        return closed(request, 'invoice_gone', back=page_url(state), back_text='Open the panel')
    back = page_url(state, invoice=invoice.public_id)
    if not is_manager(state.role):
        audit.record('cancel_refused', caller='panel', actor=actor_of(state.user), invoice=invoice,
                     ip=client_ip(request), data={'code': 'role'})
        return closed(request, 'cancel_role', back=back, back_text='Back to the invoice')
    need_fresh_login(request, back=back, message=messages.REAUTH_CANCEL)
    if flags.effective_mode() != 'live':
        return _show_result(request, state, invoice, code='writes_off')
    again = 'seen_version' in request.POST and invoice.square_status == 'CANCELED' and send.lost_cancel(invoice)
    if not may_cancel(state, invoice) and not again:   # again: a cancel of ours that Square did, without an answer
        return closed(request, 'cancel_refused', back=back, back_text='Back to the invoice')
    if 'seen_version' not in request.POST:
        return _cancel_page(request, state, invoice, read=True)

    reason = short_text(request.POST.get('reason', ''), CANCEL_REASON_MAX)
    if len(reason) < CANCEL_REASON_MIN:
        return _cancel_page(request, state, invoice, code='cancel_reason')
    try:
        invoice = send.cancel(
            invoice, seen_version=_int(request.POST.get('seen_version')),
            seen_status=request.POST.get('seen_status', ''), seen_paid_cents=_int(request.POST.get('seen_paid')),
            reason=reason, actor=actor_of(state.user))
    except CancelChanged as changed:
        invoice.refresh_from_db()
        if not may_cancel(state, invoice):   # canceled after all, paid, or changed by somebody else
            return _show_result(request, state, invoice, code='' if invoice.square_status == 'CANCELED'
                                else 'cancel_changed')
        return _cancel_page(request, state, invoice, code=CANCEL_CODES[changed.cause])
    except ConfirmRefused as refused:
        if refused.code == 'off':
            return _show_result(request, state, invoice, code='writes_off')
        if refused.code in ('square_down', 'square_auth'):
            return _cancel_page(request, state, invoice, code='square_auth' if refused.code == 'square_auth'
                                else 'cancel_down')
        raise
    if request.POST.get('then') == 'corrected' and _may_correct(state, invoice):
        draft = drafts.copy_lines(invoice, state.user)   # on the record of the invoice, which may be another one
        return redirect(record_url(draft.account, state.origin, corrected=1))
    return redirect(back)


def _may_correct(state: PanelState, invoice: Invoice) -> bool:
    """A corrected draft is made on the record of the invoice, so that record must be open too."""
    if state.cancel_only:
        return False
    if invoice.account_id == state.account.pk:
        return True
    try:
        sources.gate(invoice.account.module, invoice.account.record_id)
    except Refusal:
        return False
    return True


def _draft_note(state: PanelState, invoice: Invoice) -> str:
    """A corrected invoice takes the place of the own draft on the record of the invoice."""
    draft = Invoice.objects.filter(account=invoice.account, owner=state.user, source='dcmn', stage='building').first()
    if draft is None:
        return ''
    return messages.CANCEL_DRAFT.format(
        record='this record' if invoice.account_id == state.account.pk else record_name(invoice.account),
        total=f' ({fmt(draft.total_cents)})' if draft.total_cents else '')


def _int(text: str | None) -> int:
    return int(text) if text and text.isascii() and text.isdigit() else -1


def _cancel_page(request, state: PanelState, invoice: Invoice, *, code: str = '', read: bool = False):
    if read:
        try:
            sync.sync_invoice(invoice.square_invoice_id, reason='cancel_page')
        except SquareError as exc:
            if not code:
                code = 'square_auth' if isinstance(exc, SquareAuth) else 'cancel_down'
        invoice.refresh_from_db()
        if not may_cancel(state, invoice):
            return _show_result(request, state, invoice, code='cancel_changed')
    correct = _may_correct(state, invoice)
    context: dict[str, Any] = {
        **shell(state, 0), 'invoice': invoice, 'number': number_of(invoice.invoice_number) or invoice.ref,
        'chip': chip(invoice), 'amounts': amounts(invoice), 'paid': fmt(invoice.paid_gross_cents),
        'balance': fmt(invoice.balance_due_cents), 'back': page_url(state, invoice=invoice.public_id),
        'email_note': messages.CANCEL_EMAIL if invoice.delivery == 'email' else '',
        'deposit_note': messages.CANCEL_DEPOSIT.format(paid=fmt(invoice.paid_gross_cents))
        if invoice.paid_gross_cents else '', 'reason': request.POST.get('reason', ''),
        'may_correct': correct, 'draft_note': _draft_note(state, invoice) if correct else '',
    }
    if code:
        context['error'] = {'text': messages.CODES[code][1]}
    return render(request, 'billing/panel/cancel.html', context, status=messages.CODES[code][0] if code else 200)


HANDLERS = {'rescan': _rescan, 'review': _review, 'edit': _edit, 'send': _send, 'start_over': _start_over,
            'detach': _detach, 'cancel': _cancel, 'copied': _copied}

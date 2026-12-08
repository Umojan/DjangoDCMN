"""Page "Unlinked Square invoices" (DESIGN §1.13): hand-made invoices that belong to no record yet."""

import uuid
from typing import Any

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from crm.api_views import Refusal
from quotes.antispam import client_ip
from quotes.render import ET

from .. import audit, flags, pricing, rules, sources, status
from ..errors import ConfirmRefused
from ..messages import panel as messages
from ..models import Invoice, OrderAccount
from ..money import fmt
from ..square.client import client
from ..square.types import SquareError
from .context import chip, day, login_of, number_of, record_name
from .roles import is_manager
from .views import Stop, actor_of, closed, enter, guarded, need_fresh_login, throttle

PAGE_SIZE = 25
UNDO_ROWS = 10
OPS = ('show', 'attach', 'not_order', 'undo')


@guarded
@require_http_methods(['GET', 'POST'])
def unlinked(request):
    role = enter(request)
    if not is_manager(role):
        raise Stop(closed(request, 'managers_only'))
    throttle(request, 'panel')
    if request.method == 'GET':
        return _page(request)
    op, invoice = request.POST.get('op', ''), _find(request.POST.get('invoice', ''))
    if op not in OPS or invoice is None:
        return closed(request, 'bad_request', back=request.path)
    if op == 'show':
        return _page(request, shown=_client_of(invoice))
    need_fresh_login(request, back=request.path, message=messages.REAUTH_ACTION)
    try:
        if op == 'attach':
            refused = _attach(request, invoice)
            if refused:
                return _page(request, error=refused)
        elif op == 'undo' and invoice.account is not None:
            rules.detach(invoice, actor=actor_of(request.user))
        else:
            _set_not_an_order(request, invoice, op == 'not_order')
    except ConfirmRefused as exc:
        return _page(request, error=exc.code)
    return HttpResponseRedirect(request.get_full_path())


def _find(public_id: str) -> Invoice | None:
    try:
        key = uuid.UUID(public_id)
    except ValueError:
        return None
    return Invoice.objects.select_related('account').filter(
        public_id=key, environment=flags.environment(), source='square_manual').first()


def _client_of(invoice: Invoice) -> dict[str, str]:
    """One live read; nothing is stored."""
    found = {'public_id': str(invoice.public_id), 'text': ''}
    try:
        raw = client('read').get_invoice(invoice.square_invoice_id)
    except SquareError:
        found['text'] = 'Square is not answering. Try again.'
        return found
    if raw is None:
        found['text'] = 'This invoice was deleted in Square.'
    else:
        found['text'] = ' · '.join(part for part in (raw.recipient_name, raw.recipient_email, raw.recipient_phone)
                                   if part) or 'Square shows no client.'
    return found


def _attach(request, invoice: Invoice) -> str:
    """Attach to the candidate `<module>:<record id>` or to the pasted Zoho link; a code when refused."""
    module, _, record_id = request.POST.get('record', '').partition(':')
    if not record_id:
        target = sources.parse_zoho_url(request.POST.get('link', ''))
        if target is None:
            return 'bad_link'
        module, record_id = target
    try:
        source = sources.gate(module, record_id)
    except Refusal as refusal:
        return refusal.code
    rules.attach(invoice, sources.account_for(source), actor=actor_of(request.user))
    return ''


def _set_not_an_order(request, invoice: Invoice, value: bool) -> None:
    with transaction.atomic():
        if Invoice.objects.filter(pk=invoice.pk, account=None, not_an_order=not value).update(
                not_an_order=value, updated_at=timezone.now()):
            audit.record('decided', caller='panel', actor=actor_of(request.user), invoice=invoice,
                         ip=client_ip(request), data={'decision': 'not_an_order' if value else 'undone'})


# --- The page ---------------------------------------------------------------------------------------

def _page(request, *, shown: dict | None = None, error: str = ''):
    today = pricing.business_today()
    rows = Invoice.objects.filter(environment=flags.environment(), source='square_manual')
    waiting = [row for row in rows.filter(account=None, not_an_order=False).order_by('-is_open', '-square_created_at')
               if status.money_class(row, today=today) in ('open', 'paid')]
    page = Paginator(waiting, PAGE_SIZE).get_page(request.GET.get('page'))
    done = list(rows.filter(Q(account__isnull=False) | Q(not_an_order=True)).select_related('account')
                .order_by('-updated_at')[:UNDO_ROWS])
    context: dict[str, Any] = {
        'rows': [_row(invoice, shown) for invoice in page], 'pager': page, 'count': len(waiting),
        'done': [{**_row(invoice, None), 'where': _where(invoice)} for invoice in done],
        'login': login_of(request.user), 'page_url': request.get_full_path(),
    }
    http_status = 200
    if error:
        http_status, text = messages.CODES[error]
        context['error'] = {'text': text}
    return render(request, 'billing/panel/unlinked.html', context, status=http_status)


def _where(invoice: Invoice) -> str:
    if invoice.account is None:
        return 'Not an order'
    return f'On {record_name(invoice.account)}'


def _row(invoice: Invoice, shown: dict | None) -> dict[str, Any]:
    made = invoice.square_created_at
    return {
        'public_id': str(invoice.public_id), 'name': number_of(invoice.invoice_number) or 'Draft',
        'title': invoice.title, 'date': day(timezone.localdate(made, ET)) if made else '',
        'total': fmt(invoice.total_cents), 'chip': chip(invoice), 'lines': ', '.join(invoice.line_names),
        'candidates': _candidates(invoice) if invoice.account is None and not invoice.not_an_order else [],
        'client': shown['text'] if shown and shown['public_id'] == str(invoice.public_id) else '',
    }


def _candidates(invoice: Invoice) -> list[dict[str, str]]:
    """Records of the same contact or the same email."""
    same = Q()
    if invoice.zoho_contact_id:
        same |= Q(zoho_contact_id=invoice.zoho_contact_id)
    if invoice.email_hash:
        same |= Q(email_hash=invoice.email_hash)
    if not same:
        return []
    found = OrderAccount.objects.filter(same, environment=invoice.environment, module__in=flags.sources_allowed())
    return [{'value': f'{account.module}:{account.record_id}', 'text': record_name(account)}
            for account in found.order_by('-pk')[:8]]

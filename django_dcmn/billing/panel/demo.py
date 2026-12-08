"""The demo page of the fake staging (DESIGN §9.6): play the client and the office in FakeSquare.

It exists only with both fake constants (`zoho_port.demo_mode`). Square's webhooks are replaced by one sync.
"""

import uuid
from typing import Any

from django.http import Http404, HttpResponseRedirect
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from .. import demo as demo_data
from .. import sources, sync, zoho_port
from ..models import Invoice, OrderAccount
from ..money import fmt
from ..square import fake
from .context import chip, login_of, module_name, number_of
from .views import closed, enter, guarded, throttle

BUTTONS = {
    'UNPAID': (('pay', 'Pay deposit or total'),), 'SCHEDULED': (('pay', 'Pay deposit or total'),),
    'PARTIALLY_PAID': (('pay', 'Pay balance'),), 'PAID': (('refund', 'Refund'),),
    'CANCELED': (('refund', 'Refund'),),
}


def demo(request):
    if not zoho_port.demo_mode():
        raise Http404
    return _demo(request)


@guarded
@require_http_methods(['GET', 'POST'])
def _demo(request):
    enter(request)
    throttle(request, 'panel')
    if request.method == 'GET':
        return _page(request)
    square = fake.current()
    try:
        if request.POST.get('op') == 'manual':
            _hand_made(square, request.POST.get('record', ''))
        else:
            invoice = _find(request.POST.get('invoice', ''))
            if invoice is None:
                return closed(request, 'invoice_gone', back=request.path)
            if request.POST.get('op') == 'pay':
                square.pay(invoice.square_invoice_id)
            else:
                _refund(square, invoice)
            sync.sync_invoice(invoice.square_invoice_id, reason='demo')
    except fake.Refused as refused:
        return _page(request, error=f'Square refused: {refused.code}')
    return HttpResponseRedirect(request.path)


def _find(public_id: str) -> Invoice | None:
    try:
        return Invoice.objects.filter(public_id=uuid.UUID(public_id), environment='fake').first()
    except ValueError:
        return None


def _hand_made(square, record: str) -> None:
    """An invoice somebody makes in Square for the client of a record."""
    module, _, record_id = record.partition(':')
    data = demo_data.DemoCrm().get(module, record_id)
    if data is None:
        return
    source = sources.from_record(module, data)
    recipient = {'email_address': source.email} if source.email else {}
    state = square.store.load()
    known = next((item['id'] for item in state['customers'].values()
                  if item.get('email_address', '').lower() == source.email.lower()), None) if source.email else None
    first, _, last = source.name.partition(' ')
    square.make_manual(known or square.make_customer(given_name=first, family_name=last, **recipient),
                       lines=(('Consultation by phone', 1, 9500),))


def _refund(square, invoice: Invoice) -> None:
    """All that is left of the newest payment."""
    state = square.store.load()
    payments = [item for item in state['payments'].values() if item['order_id'] == invoice.square_order_id]
    for payment in reversed(payments):
        taken = sum(state['refunds'][refund_id]['amount_money']['amount']
                    for refund_id in payment.get('refund_ids', ()))
        left = payment['total_money']['amount'] - taken
        if left > 0:
            square.refund(payment['id'], left)
            return


def _page(request, *, error: str = ''):
    crm = demo_data.DemoCrm()
    rows = []
    for module, record in crm.all_records():
        account = OrderAccount.objects.filter(environment='fake', module=module, record_id=record['id']).first()
        source = sources.from_record(module, record)
        invoices = Invoice.objects.filter(account=account).exclude(square_invoice_id='') if account else []
        rows.append({
            'module': module_name(module), 'record': f'{module}:{record["id"]}', 'id': record['id'],
            'title': source.title or source.name, 'module_name': module,
            'fields': [(name.replace('_', ' '), f'${value:,.2f}' if isinstance(value, float) else value)
                       for name, value in record.items()
                       if name.startswith('Square_') and value not in (None, '')],
            'notes': [note['Note_Title'] for note in crm.list_notes(module, record['id'])],
            'invoices': [_invoice(invoice) for invoice in invoices],
        })
    context: dict[str, Any] = {'rows': rows, 'login': login_of(request.user), 'page_url': request.path}
    if error:
        context['error'] = {'text': error}
    return render(request, 'billing/panel/demo.html', context)


def _invoice(invoice: Invoice) -> dict[str, Any]:
    return {'public_id': str(invoice.public_id), 'name': number_of(invoice.invoice_number) or invoice.ref,
            'total': fmt(invoice.total_cents), 'chip': chip(invoice),
            'buttons': BUTTONS.get(invoice.square_status, ())}


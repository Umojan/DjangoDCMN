"""Screen 1 as form values (DESIGN §1.4, §1.5): from the Zoho record, from a draft or from a POST.

Values stay text until `line_inputs` and `payment_input`, so a bad one can be shown again. Prices and discounts are
named by their code, invoices by their public id: no row id is in the page.
"""

from dataclasses import dataclass, field
from datetime import date

from django.utils.dateparse import parse_date

from .. import drafts, money, pricing
from ..models import Invoice, PriceItem
from ..sources import SourceRecord
from ..titles import default_title
from ..types import CustomerChoice, ExtraConfirm, PaymentInput, RecipientInput

FEES = {'gov_fee': 'Government fee', 'embassy_fee': 'Embassy fee', 'shipping': 'Shipping'}
ROWS_MAX = 60     # rows read from a POST; pricing allows 25 lines
VALUE_MAX = 500
DUE_FIELDS = ('due_full', 'due_deposit', 'due_balance')


@dataclass
class Row:
    """One line of the list: a price item (`item` is its code) or an other charge."""

    item: str = ''
    name: str = ''
    quantity: str = '1'
    unit: str = ''
    note: str = ''
    suggested: bool = False


@dataclass
class Fee:
    amount: str = ''
    label: str = ''
    item: str = ''   # code of a fixed fee of the price list


@dataclass
class FormValues:
    name: str = ''
    email: str = ''
    phone: str = ''
    title: str = ''
    location: str = ''
    plan: str = ''
    due_full: str = ''
    due_deposit: str = ''
    due_balance: str = ''
    discount: str = ''
    discount_amount: str = ''
    discount_note: str = ''
    customer: str = ''
    mail: str = ''           # 'profile' or 'link', when the profile has another email
    add_email: bool = True
    add_phone: bool = True
    checked: bool = False
    extra: bool = False
    extra_reason: str = ''
    rows: list[Row] = field(default_factory=list)
    fees: dict[str, Fee] = field(default_factory=lambda: {kind: Fee() for kind in FEES})
    decisions: dict[str, str] = field(default_factory=dict)   # public id → same|not


# --- Where the values come from ---------------------------------------------------------------------

def _default_dates() -> dict[str, str]:
    today = pricing.business_today()
    return {name: value.isoformat() for plan in ('full', 'deposit')
            for name, value in pricing.due_dates(plan, today=today).items()}


def from_source(source: SourceRecord) -> FormValues:
    values = FormValues(name=source.name, email=source.email, phone=source.phone, title=default_title(source.module),
                        **_default_dates())
    lines = pricing.suggested_lines(source.module, source.quantity, on=pricing.business_today())
    codes = PriceItem.objects.in_bulk([line.price_item_id for line in lines])
    values.rows = [Row(item=codes[line.price_item_id].code, name=line.name, quantity=str(line.quantity),
                       unit=_amount(line.unit_cents), suggested=True) for line in lines]
    return values


def from_draft(draft: Invoice) -> FormValues:
    choice = draft.customer_choice or {}
    dates = _default_dates() | {name: getattr(draft, name).isoformat() for name in DUE_FIELDS if getattr(draft, name)}
    values = FormValues(
        name=draft.recipient_name, email=draft.recipient_email, phone=phone_text(draft.recipient_phone), title=draft.title,
        location=draft.location_id, plan=draft.payment_plan, discount_note=draft.discount_note,
        discount=draft.discount_rule.code if draft.discount_rule else '',
        customer=choice.get('customer_id', ''), add_email=choice.get('add_email', True),
        add_phone=choice.get('add_phone', True), checked=choice.get('checked', False), extra=draft.is_extra,
        extra_reason=draft.extra_reason, mail='link' if draft.delivery == 'link' else '', **dates)
    for line in draft.lines.select_related('price_item'):
        item = line.price_item
        if line.kind in FEES and not (values.fees[line.kind].amount or values.fees[line.kind].item):
            values.fees[line.kind] = Fee(
                amount='' if item else _amount(line.unit_cents), item=item.code if item else '',
                label='' if line.name == FEES[line.kind] else line.name)
        else:
            values.rows.append(Row(item=item.code if item else '', name=line.name, quantity=str(line.quantity),
                                   unit=_amount(line.unit_cents), note=line.note))
    if draft.discount_rule and draft.discount_rule.kind == 'manual':
        values.discount_amount = _amount(sum(line.discount_cents for line in draft.lines.all()))
    return values


def from_post(post) -> FormValues:
    def text(name: str) -> str:
        return post.get(name, '').replace('\x00', '')[:VALUE_MAX].strip()

    values = FormValues(
        **{name: text(name) for name in (
            'name', 'email', 'phone', 'title', 'location', 'plan', *DUE_FIELDS, 'discount', 'discount_amount',
            'discount_note', 'customer', 'mail', 'extra_reason')},
        **{name: post.get(name) == 'on' for name in ('add_email', 'add_phone', 'checked', 'extra')})
    columns = [post.getlist(f'line_{name}')[:ROWS_MAX] for name in ('item', 'name', 'quantity', 'unit', 'note')]
    values.rows = [Row(*(cell.replace('\x00', '')[:VALUE_MAX].strip() for cell in cells))
                   for cells in zip(*columns, strict=False)]
    for kind in FEES:
        values.fees[kind] = Fee(amount=text(f'{kind}_amount'), label=text(f'{kind}_label'), item=text(f'{kind}_item'))
    values.decisions = {name.removeprefix('decide:'): post.get(name) for name in post if name.startswith('decide:')}
    return values


def phone_text(phone: str) -> str:
    """'(202) 555-0100' for a US number; another one stays as it is."""
    digits = phone.removeprefix('+1') if phone.startswith('+1') and len(phone) == 12 else ''
    return f'({digits[:3]}) {digits[3:6]}-{digits[6:]}' if digits.isdigit() else phone


def _amount(cents: int) -> str:
    return money.fmt(cents).removeprefix('$')


# --- What the values mean ---------------------------------------------------------------------------

def recipient_input(values: FormValues) -> RecipientInput:
    return RecipientInput(name=values.name, email=values.email, phone=values.phone)


def payment_input(values: FormValues) -> PaymentInput:
    return PaymentInput(
        plan=values.plan, **{name: _date(getattr(values, name)) for name in DUE_FIELDS}, title=values.title,
        location_id=values.location, discount_code=values.discount,
        discount_cents=_cents(values.discount_amount) or None, discount_note=values.discount_note)


def extra_confirm(values: FormValues) -> ExtraConfirm | None:
    return ExtraConfirm(ticked=True, reason=values.extra_reason) if values.extra else None


def customer_choice(values: FormValues, *, add_email: bool, add_phone: bool) -> CustomerChoice | None:
    if not values.customer:
        return None
    return CustomerChoice(customer_id=values.customer, add_email=add_email, add_phone=add_phone,
                          checked=values.checked)


def fixed_fees() -> dict[str, list[PriceItem]]:
    """Approved fees of the price list by kind: their amount is not typed."""
    fixed: dict[str, list[PriceItem]] = {}
    for item in pricing.offered_items(on=pricing.business_today()):
        if item.kind in FEES:
            fixed.setdefault(item.kind, []).append(item)
    return fixed


def line_inputs(values: FormValues) -> tuple[list[pricing.LineInput], list[str]]:
    """(lines, the id of the page element of each line). A bad number becomes 0, which pricing.py refuses."""
    ids = dict(PriceItem.objects.filter(
        code__in=[row.item for row in (*values.rows, *values.fees.values()) if row.item]).values_list('code', 'pk'))
    fixed = fixed_fees()
    lines, places = [], []
    for index, row in enumerate(values.rows):
        if not row.item and not (row.name or row.unit or row.note):   # an other charge nobody filled in
            continue
        lines.append(pricing.LineInput(
            kind='other', quantity=_quantity(row.quantity), name=row.name, unit_cents=_cents(row.unit), note=row.note,
            price_item_id=ids.get(row.item, 0) if row.item else None))
        places.append(f'row-{index}')
    for kind, fee in values.fees.items():
        if kind in fixed:
            if not fee.item:
                continue
            item_id = next((item.pk for item in fixed[kind] if item.code == fee.item), 0)
            lines.append(pricing.LineInput(kind=kind, quantity=1, price_item_id=item_id))
        elif fee.amount:
            lines.append(pricing.LineInput(kind=kind, quantity=1, name=fee.label or FEES[kind],
                                           unit_cents=_cents(fee.amount)))
        else:
            continue
        places.append(f'fee-{kind}')
    return lines, places


def stored_inputs(draft: Invoice) -> dict:
    """The arguments of drafts.save that keep a draft as it is."""
    values = from_draft(draft)
    choice = draft.customer_choice or {}
    return {
        'recipient': recipient_input(values), 'lines': drafts.line_inputs(draft),
        'payment': PaymentInput(
            plan=draft.payment_plan, **{name: getattr(draft, name) for name in DUE_FIELDS}, title=draft.title,
            location_id=draft.location_id, discount_code=values.discount,
            discount_cents=_cents(values.discount_amount) or None, discount_note=draft.discount_note),
        'choice': CustomerChoice(**choice) if choice else None, 'extra': extra_confirm(values),
        'delivery': draft.delivery or None,
    }


def _quantity(text: str) -> int:
    return int(text) if text.isascii() and text.isdigit() and len(text) < 4 else 0


def _cents(text: str) -> int:
    try:
        return money.parse_dollars(text.removeprefix('$').strip())
    except ValueError:
        return 0


def _date(text: str) -> date | None:
    try:
        return parse_date(text)
    except ValueError:
        return None

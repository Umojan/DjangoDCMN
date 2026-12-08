"""Price list, discounts, totals and due dates (DESIGN §2.2).

Problems are codes, with `:<line number>` or `:<field>` when they belong to one place: no_items, too_many_lines,
bad_kind, bad_quantity, bad_amount, no_name, price_gone, kind_closed, other_not_allowed, over_limit, bad_discount,
discount_unused, total_low, deposit_low.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Literal

from django.utils import timezone

from quotes.render import ET
from quotes.validation import short_text

from . import flags, limits
from .models import DiscountRule, Invoice, PriceItem
from .money import half_even
from .types import Role

TYPED_KINDS = ('gov_fee', 'embassy_fee', 'shipping', 'other')
MAX_LINES = limits.MAX_LINES
MAX_QUANTITY = 99
MAX_DUE_DAYS = 90
MIN_TOTAL_CENTS = limits.MIN_TOTAL_CENTS

# service_key values of the price list that belong to a Zoho module; none = all (a quote, a Contact).
MODULE_SERVICES: dict[str, tuple[str, ...]] = {
    'Deals': ('federal',),
    'Apostille_Services': ('apostille',),
    'Embassy_Legalization': ('embassy',),
    'Translation_Services': ('translation',),
    'FINGERPRINT_SERVICES': ('fingerprinting',),
    'Notary_Services': ('notary', 'ron'),
    'I_9_Verification': ('i9',),
    'Triple_Seal_Apostilles': ('triple-seal',),
}


@dataclass(frozen=True)
class LineInput:
    kind: str
    quantity: int
    name: str = ''
    unit_cents: int = 0
    note: str = ''
    price_item_id: int | None = None   # set: name, unit and kind are ignored


@dataclass(frozen=True)
class PricedLine(LineInput):
    discount_cents: int = 0
    total_cents: int = 0
    price_version: int = 0
    square_uid: str = ''


@dataclass(frozen=True)
class Quote:
    lines: tuple[PricedLine, ...]
    subtotal_cents: int
    discount_cents: int
    total_cents: int
    deposit_cents: int
    balance_cents: int
    problems: tuple[str, ...]


def business_today() -> date:
    """The date in the offices (all three are in the Eastern time zone)."""
    return timezone.localdate(timezone=ET)


# --- Price list -------------------------------------------------------------------------------------

def offered_items(*, service_keys: Sequence[str] = (), on: date) -> list[PriceItem]:
    """Approved prices; with `service_keys` only those services and the items of no service."""
    items = PriceItem.objects.filter(approved=True, active=True, amount_cents__gt=0)
    if service_keys:
        items = items.filter(service_key__in=(*service_keys, ''))
    return [item for item in items if item.offered(on)]


def suggested_lines(module: str, quantity: int, *, on: date) -> list[LineInput]:
    if not 1 <= quantity <= MAX_QUANTITY:
        quantity = 1
    return [LineInput(kind=item.kind, quantity=quantity, name=item.name, unit_cents=item.amount_cents,
                      price_item_id=item.pk)
            for item in offered_items(on=on) if module and item.suggest_for == module]


def offered_discounts(*, role: Role, service_keys: Sequence[str], on: date) -> list[DiscountRule]:
    """With no `service_keys` (a quote, a Contact) the lines alone decide where a rule works."""
    return [rule for rule in DiscountRule.objects.filter(approved=True, active=True)
            if rule.offered(on) and limits.may_discount(rule, role)
            and (not service_keys or not rule.service_keys or set(rule.service_keys) & set(service_keys))]


# --- Totals -----------------------------------------------------------------------------------------

def price(lines: Sequence[LineInput], *, discount: DiscountRule | None, discount_amount_cents: int | None,
          plan: Literal['full', 'deposit'], role: Role, live_check: bool) -> Quote:
    """The server's numbers of a draft. A line with a problem is left out of the lines and of the totals."""
    today, control = business_today(), flags.control()
    if len(lines) > MAX_LINES:
        return Quote((), 0, 0, 0, 0, 0, ('too_many_lines',))
    items = PriceItem.objects.in_bulk([line.price_item_id for line in lines if line.price_item_id is not None])
    typed_rows = list(PriceItem.objects.filter(amount_cents=None, kind__in=TYPED_KINDS))
    problems: list[str] = [] if lines else ['no_items']
    good: list[tuple[PricedLine, PriceItem | None]] = []
    for number, line in enumerate(lines, start=1):
        item = items.get(line.price_item_id) if line.price_item_id is not None else None
        code = _line_problem(line, item, typed_rows, role=role, control=control, today=today)
        if code:
            problems.append(f'{code}:{number}')
            continue
        priced = PricedLine(
            kind=item.kind if item else line.kind, quantity=line.quantity,
            name=item.name if item else short_text(line.name, 255),
            unit_cents=item.amount_cents if item else line.unit_cents, note=short_text(line.note, 200),
            price_item_id=item.pk if item else None, price_version=item.version if item else 0,
            square_uid=f'l{len(good) + 1}')
        good.append((priced, item))

    gross = [line.quantity * line.unit_cents for line, _item in good]
    shares = [0] * len(good)
    if discount is not None:
        shares, code = _discount_shares(discount, gross, good, amount=discount_amount_cents)
        if not discount.offered(today) or not limits.may_discount(discount, role):
            shares, code = [0] * len(good), 'bad_discount'
        if code:
            problems.append(code)
    priced_lines = tuple(
        replace(line, discount_cents=share, total_cents=amount - share)
        for (line, _item), amount, share in zip(good, gross, shares, strict=True))

    total = sum(line.total_cents for line in priced_lines)
    deposit = (total + 1) // 2 if plan == 'deposit' else 0
    if lines and len(good) == len(lines):   # else the total is not the one the manager asked for
        if total < MIN_TOTAL_CENTS:
            problems.append('total_low')
        elif plan == 'deposit' and deposit < limits.min_deposit(live_check):
            problems.append('deposit_low')
    if total > limits.total_cap(role, control=control, live_check=live_check):
        problems.append('over_limit')
    return Quote(
        lines=priced_lines, subtotal_cents=sum(gross), discount_cents=sum(shares), total_cents=total,
        deposit_cents=deposit, balance_cents=total - deposit if plan == 'deposit' else 0, problems=tuple(problems))


def _line_problem(line: LineInput, item: PriceItem | None, typed_rows: list[PriceItem], *, role: Role, control,
                  today: date) -> str:
    if type(line.quantity) is not int or not 1 <= line.quantity <= MAX_QUANTITY:
        return 'bad_quantity'
    if line.price_item_id is not None:
        return '' if item is not None and item.offered(today) and (item.amount_cents or 0) > 0 else 'price_gone'
    if line.kind not in TYPED_KINDS:
        return 'bad_kind'
    if not short_text(line.name, 255):
        return 'no_name'
    if type(line.unit_cents) is not int or line.unit_cents < 1:
        return 'bad_amount'
    if line.kind == 'other' and role == 'agent' and control.other_charge_managers_only:
        return 'other_not_allowed'
    if line.quantity * line.unit_cents > limits.typed_cap(role, control=control):
        return 'over_limit'
    rows = [row for row in typed_rows if row.kind == line.kind]
    if rows:   # the owner may close a typed kind or narrow its amounts in the price list
        rows = [row for row in rows if row.active and (row.valid_from is None or row.valid_from <= today)
                and (row.valid_to is None or today <= row.valid_to)]
        if not rows:
            return 'kind_closed'
        if not any((row.min_cents is None or row.min_cents <= line.unit_cents)
                   and (row.max_cents is None or line.unit_cents <= row.max_cents) for row in rows):
            return 'bad_amount'
    return ''


def _discount_shares(rule: DiscountRule, gross: Sequence[int], lines: Sequence[tuple], *,
                     amount: int | None) -> tuple[list[int], str]:
    """Cents off each line and a problem code. Only discountable service lines of the rule's services."""
    fits = [item is not None and line.kind == 'service' and item.discountable
            and (not rule.service_keys or item.service_key in rule.service_keys) for line, item in lines]
    base = [cents if fit else 0 for cents, fit in zip(gross, fits, strict=True)]
    if not any(base):
        return [0] * len(base), 'discount_unused'
    if rule.kind == 'percent':
        return _percent_shares(base, rule.percent_bp, rule.cap_cents), ''
    if type(amount) is not int or not 1 <= amount <= min(rule.cap_cents, sum(base)):
        return [0] * len(base), 'bad_discount'
    return _spread(amount, base), ''


def _percent_shares(base: Sequence[int], percent_bp: int, cap_cents: int) -> list[int]:
    """Half even per line; what is over the cap is cut from the last line backward."""
    shares = [half_even(cents * percent_bp, 10000) for cents in base]
    over = sum(shares) - cap_cents
    for index in reversed(range(len(shares))):
        if over <= 0:
            break
        cut = min(over, shares[index])
        shares[index] -= cut
        over -= cut
    return shares


def _spread(amount: int, base: Sequence[int]) -> list[int]:
    """`amount` over the lines by largest remainder, the first line on a tie; never more than a line has."""
    total = sum(base)
    shares = [amount * cents // total for cents in base]
    by_remainder = sorted(range(len(base)), key=lambda index: (-(amount * base[index] % total), index))
    for index in by_remainder[:amount - sum(shares)]:
        shares[index] += 1
    return shares


def price_changed(invoice: Invoice) -> bool:
    """A price, its approval or the discount rule is not what the frozen lines were made from."""
    today = business_today()
    lines = [(line, line.price_item) for line in invoice.lines.select_related('price_item')]
    for line, item in lines:
        if item is not None and (not item.offered(today) or item.version != line.price_version
                                 or item.amount_cents != line.unit_cents or item.kind != line.kind):
            return True
    stored = [line.discount_cents for line, _item in lines]
    rule = invoice.discount_rule
    if rule is None:
        return any(stored)
    shares, code = _discount_shares(rule, [line.quantity * line.unit_cents for line, _item in lines], lines,
                                    amount=sum(stored))
    return not rule.offered(today) or bool(code) or shares != stored


# --- Due dates --------------------------------------------------------------------------------------

def due_dates(plan: str, *, today: date) -> dict[str, date]:
    """Defaults of the plan: {due_full} or {due_deposit, due_balance}."""
    control = flags.control()
    if plan == 'deposit':
        deposit = min(control.due_days_deposit, MAX_DUE_DAYS)
        balance = min(max(control.due_days_balance, deposit), MAX_DUE_DAYS)
        return {'due_deposit': today + timedelta(days=deposit), 'due_balance': today + timedelta(days=balance)}
    return {'due_full': today + timedelta(days=min(control.due_days_full, MAX_DUE_DAYS))}


def check_due_dates(plan: str, dates: dict[str, date], *, today: date) -> list[str]:
    """Problems: due_missing, due_past, due_far (over 90 days) and due_order, each with `:<field>`."""
    problems = []
    for field in ('due_deposit', 'due_balance') if plan == 'deposit' else ('due_full',):
        value = dates.get(field)
        if value is None:
            problems.append(f'due_missing:{field}')
        elif value < today:
            problems.append(f'due_past:{field}')
        elif value > today + timedelta(days=MAX_DUE_DAYS):
            problems.append(f'due_far:{field}')
    if plan == 'deposit' and not problems and dates['due_balance'] < dates['due_deposit']:
        problems.append('due_order:due_balance')
    return problems

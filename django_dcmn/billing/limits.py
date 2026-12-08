"""Limits of amounts and sends (DESIGN §6.3)."""

import time

from django.core.cache import cache

from . import flags
from .models import BillingControl, DiscountRule, Invoice, OrderAccount
from .types import Role

MAX_LINES = 25
MIN_TOTAL_CENTS = 100
MIN_DEPOSIT_CENTS = 100
LIVE_CHECK_TOTAL_CENTS = 100   # production + test only (§0)
LIVE_CHECK_DEPOSIT_CENTS = 50
SENDS_PER_ORDER_HOUR = 3
SENDS_PER_HOUR = 40
HOUR_S = 3600


def live_check() -> bool:
    """The $1 check: production with test only on."""
    return flags.environment() == 'production' and flags.test_only()


def total_cap(role: Role, *, control: BillingControl, live_check: bool) -> int:
    cap = control.agent_max_total_cents if role == 'agent' else control.manager_max_total_cents
    return min(cap, LIVE_CHECK_TOTAL_CENTS) if live_check else cap


def typed_cap(role: Role, *, control: BillingControl) -> int:
    return control.agent_max_typed_cents if role == 'agent' else control.manager_max_typed_cents


def min_deposit(live_check: bool) -> int:
    return LIVE_CHECK_DEPOSIT_CENTS if live_check else MIN_DEPOSIT_CENTS


def may_discount(rule: DiscountRule, role: Role) -> bool:
    allowed = {'agent'} if role == 'agent' else {'agent', 'manager'}
    return bool(allowed & set(rule.roles))


def check_amounts(invoice: Invoice, *, role: Role) -> str | None:
    """The frozen rows against the limits of `role`: 'over_limit', 'stale_draft' (the numbers of the draft do not
    agree: it was saved with a problem and not repaired) or None."""
    control, check = flags.control(), live_check()
    lines = list(invoice.lines.all())
    gross = sum(line.quantity * line.unit_cents for line in lines)
    discount = sum(line.discount_cents for line in lines)
    total = invoice.total_cents
    deposit = (total + 1) // 2
    if (not lines or total < MIN_TOTAL_CENTS or invoice.payment_plan not in ('full', 'deposit')
            or (invoice.subtotal_cents, invoice.discount_cents, total) != (gross, discount, gross - discount)
            or any(line.total_cents != line.quantity * line.unit_cents - line.discount_cents for line in lines)):
        return 'stale_draft'
    if invoice.payment_plan == 'deposit' and (
            (invoice.deposit_cents, invoice.balance_cents_planned) != (deposit, total - deposit)
            or deposit < min_deposit(check)):
        return 'stale_draft'

    typed = [line for line in lines if line.price_item_id is None]
    if (len(lines) > MAX_LINES or total > total_cap(role, control=control, live_check=check)
            or any(line.quantity * line.unit_cents > typed_cap(role, control=control) for line in typed)):
        return 'over_limit'
    if role == 'agent' and control.other_charge_managers_only and any(line.kind == 'other' for line in typed):
        return 'over_limit'
    if invoice.discount_rule and not may_discount(invoice.discount_rule, role):
        return 'over_limit'
    return None


def _send_keys(account: OrderAccount) -> tuple[str, str]:
    hour = int(time.time() // HOUR_S)
    return f'billing:sends:{account.pk}:{hour}', f'billing:sends:all:{hour}'


def check_rates(account: OrderAccount) -> str | None:
    """'rate' when this order or everybody has used up the sends of this hour."""
    order_key, all_key = _send_keys(account)
    if cache.get(order_key, 0) >= SENDS_PER_ORDER_HOUR or cache.get(all_key, 0) >= SENDS_PER_HOUR:
        return 'rate'
    return None


def count_send(account: OrderAccount) -> None:
    for key in _send_keys(account):
        if not cache.add(key, 1, HOUR_S + 60):
            try:
                cache.incr(key)
            except ValueError:   # expired between add and incr
                cache.add(key, 1, HOUR_S + 60)

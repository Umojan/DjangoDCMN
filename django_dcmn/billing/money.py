"""Integer cents (DESIGN §2.2)."""

import re
from decimal import Decimal

_DOLLARS = re.compile(r'(\d{1,9}|\d{1,3}(?:,\d{3}){1,2})(?:\.(\d{1,2}))?', re.ASCII)


def parse_dollars(text: str) -> int:
    """'1,045.00' -> 104500. A sign, text or more than two decimals is a ValueError."""
    match = _DOLLARS.fullmatch(text.strip()) if isinstance(text, str) else None
    if match is None:
        raise ValueError('not an amount of dollars')
    whole, cents = match.groups(default='')
    return int(whole.replace(',', '')) * 100 + int(cents.ljust(2, '0'))


def fmt(cents: int) -> str:   # '$1,045.00'
    dollars, rest = divmod(abs(cents), 100)
    return f'{"-" if cents < 0 else ""}${dollars:,}.{rest:02}'


def zoho_number(cents: int) -> float:
    """The only float: Zoho currency fields take a JSON number."""
    return float(Decimal(cents) / 100)


def half_even(n: int, d: int) -> int:
    """n / d rounded to the nearest integer, a tie to the even one (d > 0)."""
    quotient, rest = divmod(n, d)
    if rest * 2 > d or (rest * 2 == d and quotient % 2):
        quotient += 1
    return quotient

"""Switches of the appointments. Square itself (token, offices, live or not) is set in `billing.flags`."""

from billing import flags as billing
from billing.flags import _word


def enabled() -> bool:
    return _word('BOOKINGS_ENABLED', default=False, safe=False)


def live() -> bool:
    """Appointments are written to Square. There is no dry run: with invoices not live, the panel is off."""
    return enabled() and billing.effective_mode() == 'live'


def test_only() -> bool:
    return _word('BOOKINGS_TEST_ONLY', default=True, safe=True)


def staff_emails() -> bool:
    """Square tells nobody about an appointment that an app makes, so the person who has to come is told by us."""
    return _word('BOOKINGS_STAFF_EMAILS', default=True, safe=False)

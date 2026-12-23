"""How an appointment is said to people."""

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

KINDS = {'office': 'Office', 'mobile': 'Mobile', 'online': 'Online', 'phone': 'Phone'}
STATUSES = {'ACCEPTED': 'Booked', 'PENDING': 'Pending', 'CANCELLED_BY_CUSTOMER': 'Canceled by client',
            'CANCELLED_BY_SELLER': 'Canceled', 'DECLINED': 'Declined', 'NO_SHOW': 'No show', 'GONE': 'Canceled'}

ADDRESS = re.compile(r'(?P<street>.+?),\s*(?P<city>[A-Za-z .\'-]{2,60}),?\s+(?P<state>[A-Za-z]{2})[,\s]+'
                     r'(?P<zip>\d{5})(?:-\d{4})?(?:,?\s*(?:USA|US|United States))?\s*')
ONLY_ZIP = re.compile(r'(?:ZIP:?\s*)?(\d{5}(?:-\d{4})?)', re.IGNORECASE)   # the website writes 'ZIP 20001'


def local(moment: datetime, zone: str) -> datetime:
    return moment.astimezone(ZoneInfo(zone))


def day(moment: datetime) -> str:
    """'Tue, Dec 29, 2026'"""
    return f'{moment:%a}, {moment:%b} {moment.day}, {moment.year}'


def long_day(moment: datetime) -> str:
    return f'{moment:%A}, {moment:%B} {moment.day}, {moment.year}'


def clock(moment: datetime) -> str:
    """'10:00 AM'"""
    return f'{moment:%I:%M %p}'.lstrip('0')


def zone_word(moment: datetime) -> str:
    return 'ET' if moment.tzname() in ('EST', 'EDT') else moment.tzname() or ''


def when(moment: datetime, zone: str, *, year: bool = True) -> str:
    """'Tue, Dec 29, 2026 at 10:00 AM ET'"""
    there = local(moment, zone)
    date = day(there) if year else day(there).rpartition(',')[0]
    return f'{date} at {clock(there)} {zone_word(there)}'


def span(moment: datetime, minutes: int, zone: str) -> str:
    """'10:00 AM to 11:00 AM ET'"""
    there = local(moment, zone)
    return f'{clock(there)} to {clock(local(moment + timedelta(minutes=minutes), zone))} {zone_word(there)}'


def length(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    parts = [f'{hours} hour{"s" if hours > 1 else ""}' if hours else '', f'{rest} min' if rest else '']
    return ' '.join(part for part in parts if part) or '0 min'


def split_address(text: str) -> dict[str, str]:
    """'1 Main St, Arlington, VA 22201' in its parts; text that is not like that stays in the street."""
    only_zip = ONLY_ZIP.fullmatch(text.strip())
    if only_zip:
        return {'zip': only_zip[1]}
    match = ADDRESS.fullmatch(text)
    if not match:
        return {'street': text[:200]} if text else {}
    parts = {name: value.strip() for name, value in match.groupdict().items()}
    return parts | {'state': parts['state'].upper()}

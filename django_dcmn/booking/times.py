"""When somebody is free: Square's own free times, and the appointments that are already in its calendar.

An app may double book in Square (its docs say so), so the calendar of the person is read again right before a write.
"""

from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from billing import flags as billing
from billing.square.client import SquareClient
from billing.square.types import SquareAuth, SquareBooking, SquarePermanent, SquareService

from .models import ACTIVE, IN_FLIGHT, Appointment

STEP = timedelta(minutes=30)      # Square offers a time every half hour (alignment_time of the account)
GRAIN = timedelta(minutes=5)      # every length and every start is a multiple of it
LONGEST = timedelta(hours=24)
SHORTEST = timedelta(hours=24, minutes=1)   # range of a search that Square accepts
OPEN, CLOSE = 8, 20               # hours of the day, for a person whose hours Square does not know
FRESH = timedelta(minutes=2)      # Square's own list may not have our last write yet
Verdict = Literal['free', 'busy', 'closed']


def at(day: date, clock: time, zone: str) -> datetime:
    return datetime.combine(day, clock, tzinfo=ZoneInfo(zone))


def is_outside(item: SquareService, team_id: str) -> bool:
    """This person is not on the list of the service, so Square offers no times. The staff books such people by hand:
    in this office that is more than every second appointment."""
    return bool(team_id and item.team_ids and team_id not in item.team_ids)


# --- Free times -----------------------------------------------------------------------------------------

def free_times(square: SquareClient, item: SquareService, *, location_id: str, team_id: str, minutes: int,
               start: datetime, end: datetime, zone: str, moving: Appointment | None = None) -> dict[datetime, str]:
    """{start: a free person}. `team_id` empty: anyone who does this service. `moving`: its own time counts as free."""
    ask = _Question(square, item, location_id, minutes, start, end, zone)
    if team_id:
        return _of_person(ask, team_id, moving)
    if minutes <= item.minutes:
        found = _starts(ask, '', start, end)
    else:
        found = _of_anyone(ask)
    if moving is not None and not is_outside(item, moving.team_id):
        try:
            found |= _of_person(ask, moving.team_id, moving)   # the same person stays when both are free
        except SquareAuth:
            raise
        except SquarePermanent:
            if not found:
                raise
    return dict(sorted(found.items()))


class _Question:
    def __init__(self, square: SquareClient, item: SquareService, location_id: str, minutes: int, start: datetime,
                 end: datetime, zone: str):
        self.square, self.item, self.location_id, self.minutes = square, item, location_id, minutes
        self.start, self.end, self.zone = start, end, zone


def _of_anyone(ask: _Question) -> dict[datetime, str]:
    """A longer appointment needs one person for the whole time, so everybody is asked."""
    found: dict[datetime, str] = {}
    refused, answered = None, False
    for person in ask.item.team_ids:
        try:
            times, answered = _of_person(ask, person, None), True
        except SquareAuth:
            raise
        except SquarePermanent as exc:   # Square knows no hours of this person: the others may be free
            refused = exc
            continue
        for moment in times:
            found.setdefault(moment, person)
    if refused is not None and not answered:
        raise refused
    return found


def _of_person(ask: _Question, team_id: str, moving: Appointment | None) -> dict[datetime, str]:
    if is_outside(ask.item, team_id):
        return _gaps(ask, team_id, moving)
    own = moving if moving is not None and moving.team_id == team_id else None
    if own is None and ask.minutes <= ask.item.minutes:
        return _starts(ask, team_id, ask.start, ask.end)
    # Square answers for the length of the service. Put together, its answers say when this person is free.
    length = timedelta(minutes=ask.minutes)
    offered = _starts(ask, team_id, ask.start - timedelta(minutes=ask.item.minutes), ask.end + length)
    free = {grain for moment in offered for grain in _grains(moment, ask.item.minutes)}
    candidates: Iterable[datetime] = offered
    if own is not None:   # Square does not offer the time the appointment itself takes
        free |= set(_grains(own.start_at, own.minutes))
        free |= {grain for moment in _around(ask, own, length) for grain in _grains(moment, own.minutes)}
        candidates = {grain for grain in free if grain.minute % 30 == 0} | {ask.start}
    now = timezone.now()
    return {moment: team_id for moment in sorted(candidates)
            if ask.start <= moment < ask.end and moment > now and free.issuperset(_grains(moment, ask.minutes))}


def _around(ask: _Question, own: Appointment, length: timedelta) -> list[datetime]:
    """The free times of the same person as if this appointment was not there."""
    start = max(ask.start - length, timezone.now())
    try:
        rows = ask.square.search_around(own.square_booking_id, start=start, end=max(ask.end + length, start + SHORTEST))
    except SquareAuth:
        raise
    except SquarePermanent:   # then its own time and the times beside it have to do
        return []
    return [parse_datetime(row.start_at) for row in rows if row.start_at and row.team_id == own.team_id]


def _grains(start: datetime, minutes: int) -> list[datetime]:
    """The whole five minutes inside."""
    first = start if not (start.minute % 5 or start.second or start.microsecond) else (
        start.replace(second=0, microsecond=0) + timedelta(minutes=5 - start.minute % 5))
    count = (start + timedelta(minutes=minutes) - first) // GRAIN
    return [first + number * GRAIN for number in range(count)]


def _starts(ask: _Question, team_id: str, start: datetime, end: datetime) -> dict[datetime, str]:
    start = max(start, timezone.now())
    last = max(end, start + SHORTEST)
    rows = ask.square.search_availability(service_id=ask.item.id, location_id=ask.location_id, team_id=team_id,
                                          start=start, end=last)
    found = {parse_datetime(row.start_at): row.team_id for row in rows if row.start_at}
    return {moment: person for moment, person in found.items() if moment < end}


def _gaps(ask: _Question, team_id: str, moving: Appointment | None) -> dict[datetime, str]:
    """The half hours of the day in which this calendar is empty."""
    mine = moving.square_booking_id if moving is not None else ''
    taken = [row for row in ask.square.list_bookings(team_id=team_id, start=ask.start - LONGEST, end=ask.end + LONGEST)
             if row.status in ACTIVE and row.id != mine]
    now, length, found = timezone.now(), timedelta(minutes=ask.minutes), {}
    day = ask.start.astimezone(ZoneInfo(ask.zone)).date()
    while at(day, time(OPEN), ask.zone) < ask.end:
        moment = at(day, time(OPEN), ask.zone)
        while _in_day(moment, ask.minutes, ask.zone):
            if max(ask.start, now) <= moment < ask.end \
                    and not any(_overlaps(row, team_id, moment, moment + length) for row in taken):
                found[moment] = team_id
            moment += STEP
        day += timedelta(days=1)
    return found


def _in_day(moment: datetime, minutes: int, zone: str) -> bool:
    there = moment.astimezone(ZoneInfo(zone))
    return there.hour >= OPEN and there + timedelta(minutes=minutes) <= there.replace(
        hour=CLOSE, minute=0, second=0, microsecond=0)


# --- One time ---------------------------------------------------------------------------------------------

def verdict(square: SquareClient, item: SquareService | None, *, location_id: str, team_id: str, start: datetime,
            minutes: int, zone: str, moving: Appointment | None = None) -> Verdict:
    """'busy': something is in the calendar of this person. 'closed': not one of the free times of Square, for example
    outside the working hours."""
    if clashes(square, team_id, start, minutes, ignore=moving.square_booking_id if moving else ''):
        return 'busy'
    if moving is not None and team_id == moving.team_id and _inside(moving, start, minutes):
        return 'free'
    if item is None:
        return 'closed'
    if is_outside(item, team_id):   # the calendar was read above, and nobody knows the hours
        return 'free' if _in_day(start, minutes, zone) else 'closed'
    try:
        found = free_times(square, item, location_id=location_id, team_id=team_id, minutes=minutes, start=start,
                           end=start + timedelta(minutes=1), zone=zone, moving=moving)
    except SquareAuth:
        raise
    except SquarePermanent:   # Square knows no hours of this person for this service
        return 'closed'
    return 'free' if start in found else 'closed'


def _inside(row: Appointment, start: datetime, minutes: int) -> bool:
    return row.start_at <= start and start + timedelta(minutes=minutes) <= row.start_at + timedelta(minutes=row.minutes)


def clashes(square: SquareClient, team_id: str, start: datetime, minutes: int, *, ignore: str = ''
            ) -> list[SquareBooking]:
    end = start + timedelta(minutes=minutes)
    rows = square.list_bookings(team_id=team_id, start=start - LONGEST, end=end)
    return [row for row in rows if row.id != ignore and row.status in ACTIVE and _overlaps(row, team_id, start, end)]


def _overlaps(row: SquareBooking, team_id: str, start: datetime, end: datetime) -> bool:
    begin = parse_datetime(row.start_at)
    for segment in row.segments:
        finish = begin + timedelta(minutes=segment.minutes)
        if segment.team_id == team_id and begin < end and start < finish:
            return True
        begin = finish
    return False


def ours_in_the_way(team_id: str, start: datetime, minutes: int, *, exclude: int | None = None) -> bool:
    """An appointment of ours that Square's list may not show yet: it is being written now, or was a moment ago. All
    others were just read from Square itself. Under the lock of the person."""
    end = start + timedelta(minutes=minutes)
    active = Q(stage__in=IN_FLIGHT) | Q(stage='booked', square_status__in=ACTIVE)
    young = Q(stage__in=IN_FLIGHT) | ~Q(change_op='') | Q(updated_at__gte=timezone.now() - FRESH)
    for row in Appointment.objects.filter(active, young, environment=billing.environment()).exclude(pk=exclude):
        spots = [(row.team_id, row.start_at, row.minutes)]
        if row.change_op == 'move':
            spots.append((row.change['team_id'], parse_datetime(row.change['start_at']), row.change['minutes']))
        if any(person == team_id and begin < end and start < begin + timedelta(minutes=length)
               for person, begin, length in spots):
            return True
    return False

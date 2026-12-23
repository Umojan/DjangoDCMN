"""Services and people of Square Appointments, cached for 10 minutes. Errors are those of the Square client."""

from dataclasses import asdict

from django.core.cache import cache

from billing import flags as billing
from billing import locations
from billing.square.client import client
from billing.square.types import Location, SquareService, TeamProfile

CACHE_S = 600
KEY = 'booking:{name}:2:{environment}'   # a new number when a type gets a field


def _cached(name: str, kind, read, fresh: bool) -> list:
    key = KEY.format(name=name, environment=billing.environment())
    rows = None if fresh else cache.get(key)
    if rows is None:
        found = read()
        cache.set(key, [asdict(item) for item in found], CACHE_S)
        return found
    return [kind(**row) for row in rows]


def services(*, fresh: bool = False) -> list[SquareService]:
    """What can be booked, by name. Fees and other lines of the catalog that are no appointment are left out."""
    found = _cached('services', SquareService, lambda: client('read', tries=2).list_services(), fresh)
    return sorted((item for item in found if item.bookable and item.minutes and item.name),
                  key=lambda item: item.name.lower())


def service(service_id: str, *, fresh: bool = False) -> SquareService | None:
    return next((item for item in services(fresh=fresh) if item.id == service_id), None)


def name_of_service(service_id: str) -> str:
    """Also of one that can not be booked any more."""
    found = _cached('services', SquareService, lambda: client('read', tries=2).list_services(), False)
    return next((item.name for item in found if item.id == service_id), '')


def staff() -> list[TeamProfile]:
    found = _cached('staff', TeamProfile, lambda: client('read', tries=2).list_team_profiles(), False)
    return sorted((item for item in found if item.name), key=lambda item: item.name.lower())


def takes_bookings(team_id: str) -> bool:
    """'Bookable' in Square. Most people here are not, and the staff books them by hand every day."""
    return any(item.id == team_id and item.bookable for item in staff())


def email_of(team_id: str) -> str:
    """'' when Square has no address of an active person."""
    key = KEY.format(name=f'email:{team_id}', environment=billing.environment())
    address = cache.get(key)
    if address is None:
        member = client('read', tries=2).get_team_member(team_id)
        address = member.email if member and member.active else ''
        cache.set(key, address, CACHE_S)
    return address


def name_of(team_id: str) -> str:
    return next((item.name for item in staff() if item.id == team_id), '')


def at_office(item: SquareService, location_id: str) -> bool:
    return location_id not in item.absent_ids and (not item.location_ids or location_id in item.location_ids)


def offices() -> list[Location]:
    return locations.active()

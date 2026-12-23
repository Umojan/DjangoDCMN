"""Square locations, cached (DESIGN §2.1). Errors are those of the Square client."""

from dataclasses import asdict

from django.core.cache import cache

from . import flags
from .square.client import client
from .square.types import Location

CACHE_KEY = 'billing:loc:2:{environment}'   # a new number when `Location` gets a field
CACHE_S = 24 * 3600


def refresh() -> list[Location]:
    """Read from Square and cache."""
    found = client('read', tries=1).list_locations()
    cache.set(CACHE_KEY.format(environment=flags.environment()), [asdict(location) for location in found], CACHE_S)
    return found


def every() -> list[Location]:
    """All locations, the inactive ones too: an old office may have open invoices."""
    rows = cache.get(CACHE_KEY.format(environment=flags.environment()))
    return refresh() if rows is None else [Location(**row) for row in rows]


def get(location_id: str) -> Location | None:   # cache, read on a miss
    cached = cache.get(CACHE_KEY.format(environment=flags.environment())) is not None
    found = _find(every(), location_id)
    return _find(refresh(), location_id) if found is None and cached and location_id else found


def _find(locations: list[Location], location_id: str) -> Location | None:
    return next((location for location in locations if location.id == location_id), None)


def usable(location: Location) -> bool:
    """It may invoice: named in SQUARE_LOCATION_IDS (the fake Square: any), active and in dollars."""
    named = location.id in flags.location_ids() or (flags.environment() == 'fake' and not flags.location_ids())
    return named and location.status == 'ACTIVE' and location.currency == 'USD'


def active() -> list[Location]:
    """The offices that may invoice, in the order of SQUARE_LOCATION_IDS; the first one is the default."""
    order = {location_id: index for index, location_id in enumerate(flags.location_ids())}
    return sorted((location for location in every() if usable(location)), key=lambda item: order.get(item.id, 0))

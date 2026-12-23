"""Book, move, cancel and read an appointment in Square.

One rule for every write: the key and the body are saved before the call, an answer that was lost is never guessed.
Then the calendar is read, and the same call may go again with the same key. What people and Zoho have to know is
queued in the transaction that saves the answer of Square.
"""

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from billing import flags as billing
from billing import locations, locks
from billing.models import OrderAccount
from billing.sources import SOURCE_MAPS, SourceRecord
from billing.square.client import SquareClient, client
from billing.square.types import (SquareAuth, SquareBooking, SquareCircuitOpen, SquareConflict, SquareError,
                                  SquarePermanent, SquareTransient, WriteBlocked)
from billing.types import Recipient
from crm import zoho
from crm.alerts import alert_ops

from . import catalog, clients, flags, notices, times, words, zoho_sync
from .errors import Refused
from .models import ACTIVE, IN_FLIGHT, Appointment

logger = logging.getLogger(__name__)

NOT_SENT = frozenset({'CONNECT', 'RATE_LIMITED', 'CIRCUIT_OPEN'})   # Square surely did nothing
RETRY_S = (45, 60, 180, 600)         # the first is longer than a page waits for Square
KEY_MAX_AGE = timedelta(hours=12)    # after that the key is not sent again
ADDRESS_WAIT = timedelta(minutes=1)   # between the two calls of a move of ours, see `_address_back`
ADDRESS_NAMES = ('address_line_1', 'address_line_2', 'locality', 'administrative_district_level_1', 'postal_code')
CHANGE_WAIT = timedelta(minutes=2)   # a lost move or cancel is decided by a read after that
NOTE_MAX = 4000                      # of 4096 in Square
CLOCK_SKEW = timedelta(seconds=60)
LOOK_BACK, LOOK_AHEAD = timedelta(days=2), timedelta(days=28)   # one ListBookings call, at most 31 days
OTHER_FIELD = re.compile(r'customer|location|service|start_at|version|note', re.IGNORECASE)
ADDRESS_FIELD = re.compile(r'address|city|state|zip|locality|postal', re.IGNORECASE)


@dataclass(frozen=True)
class Plan:
    """What the manager confirmed. `accept`: the verdict about the time they saw and agreed to."""

    kind: str
    service_id: str
    location_id: str
    team_id: str
    start: datetime
    minutes: int
    recipient: Recipient
    address: dict            # of a mobile appointment, in Square's names
    place: str
    link: str
    client_note: str
    staff_note: str
    tell_client: bool
    customer: str = ''       # a Square profile, 'new', or '' (find it)
    accept: str = ''


# --- Book -------------------------------------------------------------------------------------------

def book(plan: Plan, *, source: SourceRecord, account: OrderAccount, user, nonce: str) -> Appointment:
    """The appointment, booked or still `unknown`. Refused, NeedClient: nothing was booked."""
    first = Appointment.objects.filter(nonce=nonce).first()
    if first is not None:   # a double click
        return first
    _live(source.is_test)
    square = client('write', tries=2)
    try:
        item = catalog.service(plan.service_id, fresh=True)
        if item is None or not catalog.at_office(item, plan.location_id):
            raise Refused('service_gone')
        office = locations.get(plan.location_id)
        if office is None or not locations.usable(office):
            raise Refused('office_gone')
        if plan.start <= timezone.now():
            raise Refused('past')
        zone = office.timezone or 'America/New_York'
        verdict = times.verdict(square, item, location_id=plan.location_id, team_id=plan.team_id, start=plan.start,
                                minutes=plan.minutes, zone=zone)
        twin = Appointment.objects.filter(nonce=nonce).first()
        if twin is not None:   # the same form was sent twice: the time is taken by its own appointment
            return twin
        _agree(verdict, plan.accept)
        profile = clients.resolve(source, plan.recipient, plan.customer, square)
        team_name = catalog.name_of(plan.team_id)
    except SquareError as exc:
        raise refusal(exc) from None

    row = Appointment(
        environment=billing.environment(), account=account, owner=user, made_by=user.get_username(), nonce=nonce,
        client_name=plan.recipient.name, client_email=plan.recipient.email, client_phone=plan.recipient.phone_e164,
        square_customer_id=profile.id, kind=plan.kind, service_id=item.id, service_name=item.name, team_id=plan.team_id,
        team_name=team_name, location_id=plan.location_id, timezone=zone,
        place=plan.place, link=plan.link, start_at=plan.start, minutes=plan.minutes, client_note=plan.client_note,
        staff_note=plan.staff_note, accepted=plan.accept, tell_client=plan.tell_client and bool(plan.recipient.email),
        next_try_at=timezone.now() + timedelta(seconds=RETRY_S[0]))
    row.body = _body(row, item.version, plan.address, source)
    try:
        with transaction.atomic():
            locks.hold([_calendar(plan.team_id)])
            twin = Appointment.objects.filter(nonce=nonce).first()
            if twin is not None:
                return twin
            if plan.accept != 'busy' and times.ours_in_the_way(plan.team_id, plan.start, plan.minutes):
                raise Refused('busy')
            row.save()
    except IntegrityError:   # the same form was sent twice at the same moment
        return Appointment.objects.get(nonce=nonce)
    return _send(row, square)


def _live(is_test: bool) -> None:
    if not flags.live():
        raise Refused('off')
    if flags.test_only() and not is_test:
        raise Refused('test_only')


def _calendar(team_id: str) -> str:
    return f'cal:{team_id}'[:120]


def _agree(verdict: times.Verdict, accept: str) -> None:
    if verdict != 'free' and accept not in (verdict, 'busy'):   # who takes a busy time also takes a closed one
        raise Refused(verdict)


def _body(row: Appointment, version: int, address: dict, source: SourceRecord) -> dict:
    booking = {
        'location_id': row.location_id, 'customer_id': row.square_customer_id, 'start_at': utc(row.start_at),
        # Square has no online kind: such an appointment stands in the calendar of the office, and its note says so.
        'location_type': 'CUSTOMER_LOCATION' if row.kind == 'mobile' else 'BUSINESS_LOCATION',
        'appointment_segments': [_segment(row.service_id, version, row.team_id, row.minutes)],
        'customer_note': row.client_note[:NOTE_MAX],
        'seller_note': staff_text(row, zoho.record_url(SOURCE_MAPS[source.module].tab, source.record_id)),
    }
    if row.kind == 'mobile':
        booking['address'] = address
    return {'idempotency_key': str(row.public_id), 'booking': {name: value for name, value in booking.items() if value}}


def staff_text(row: Appointment, record_url: str) -> str:
    """The seller note: only our people see it."""
    online = f'ONLINE appointment. {row.link}'.strip() if row.kind == 'online' else ''
    tail = f'{row.ref} · {record_url}'
    text = '\n'.join(part for part in (online, row.staff_note) if part)
    return f'{text[:NOTE_MAX - len(tail) - 1]}\n{tail}'.strip()


def _segment(service_id: str, version: int, team_id: str, minutes: int) -> dict:
    return {'service_variation_id': service_id, 'service_variation_version': version, 'team_member_id': team_id,
            'duration_minutes': minutes}


def utc(moment: datetime) -> str:
    return moment.astimezone(dt_timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _send(row: Appointment, square: SquareClient, *, again: bool = False) -> Appointment:
    """One CreateBooking. Every try has the same key, so Square makes one appointment at most. `again`: the answer may
    be the one that was lost, and the staff may have changed the appointment since."""
    attempts = row.attempts + 1
    wait = timedelta(seconds=RETRY_S[min(attempts, len(RETRY_S)) - 1])
    if not _set(row, attempts=attempts, next_try_at=timezone.now() + wait):
        return row
    try:
        booking = square.create_booking(row.body)
    except (SquareTransient, SquareAuth, WriteBlocked) as exc:
        if attempts == 1 and (not isinstance(exc, SquareTransient) or exc.code in NOT_SENT):
            if not _fail(row, exc.code):
                return row
            raise refusal(exc) from None
        _set(row, stage='unknown', error_code=exc.code[:60])
        return row
    except SquarePermanent as exc:
        logger.warning('booking_refused ref=%s code=%s field=%s', row.ref, exc.code, exc.field)
        if not _fail(row, exc.code):
            return row
        raise refusal(exc, row) from None
    if again:
        try:
            booking = square.get_booking(booking.id) or booking
        except SquareError:   # the sweep reads it again
            pass
    return _booked(row, booking)


def _booked(row: Appointment, booking: SquareBooking) -> Appointment:
    name = _team_name(row, booking)
    with transaction.atomic():
        row = Appointment.objects.select_for_update().get(pk=row.pk)
        if row.stage == 'booked':   # the tick and the page at once
            return row
        row.stage, row.square_booking_id, row.error_code, row.body = 'booked', booking.id, '', {}
        _copy(row, booking, name)
        row.square_place = booking.address
        row.save()
        # Canceled in the Square app before we knew it was made: nobody has to hear of it.
        notices.tell(row, 'booked' if row.square_status in ACTIVE else 'changed')
        zoho_sync.mark_dirty(row.account)
    return row


def _fail(row: Appointment, code: str) -> bool:
    return _set(row, stage='failed', error_code=code[:60], next_try_at=None, body={})


def _set(row: Appointment, **values) -> bool:
    """False: the tick and the page worked at once, and the other one has decided. The row is as it is now."""
    if not Appointment.objects.filter(pk=row.pk, stage__in=IN_FLIGHT).update(updated_at=timezone.now(), **values):
        row.refresh_from_db()
        return False
    for name, value in values.items():
        setattr(row, name, value)
    return True


def refusal(exc: SquareError, row: Appointment | None = None, *, team_id: str = '') -> Refused:
    """In the words of the panel. `row`, `team_id`: what the call was about, for a better reason."""
    if isinstance(exc, WriteBlocked):
        return Refused('off')
    if isinstance(exc, SquareAuth):
        return Refused('square_auth')
    if isinstance(exc, (SquareTransient, SquareCircuitOpen)):
        return Refused('square_down')
    if exc.field == 'phone':
        code = 'need_phone'
    elif row is not None and row.kind == 'mobile' and ADDRESS_FIELD.search(exc.field):
        code = 'mobile_move' if row.square_booking_id else 'bad_address'
    elif row is not None and not OTHER_FIELD.search(exc.field) and not _takes_bookings(team_id or row.team_id):
        code = 'not_bookable'
    else:
        code = 'square_refused'
    return Refused(code, field=exc.field or exc.code)


def _takes_bookings(team_id: str) -> bool:
    try:
        return catalog.takes_bookings(team_id)
    except SquareError:
        return True


def settle(row: Appointment) -> Appointment:
    """A CreateBooking whose answer was lost: found in Square, sent again, or given up."""
    square = client('write', tries=1)
    booking = _made(row, square)
    if booking is not None:
        return _booked(row, booking)
    if timezone.now() - row.created_at > KEY_MAX_AGE or row.attempts > len(RETRY_S):
        return _lost(row, 'no_answer')
    if row.accepted != 'busy' and times.clashes(square, row.team_id, row.start_at, row.minutes):   # taken meanwhile
        return _lost(row, 'busy')
    try:
        return _send(row, square, again=True)
    except Refused as refused:
        return _lost(row, refused.code)


def _lost(row: Appointment, code: str) -> Appointment:
    """The manager may have left the page: a Note on the record and our team say that nothing was booked."""
    if row.stage != 'failed' and not _fail(row, code):
        return row
    notices.tell(row, 'failed')
    alert_ops('booking_lost', row.ref, 'Square appointments: one was not booked',
              f'{row.ref} got no answer from Square and is not in its calendar ({code}). Nobody was told that it is '
              'booked. Open the record in Zoho and book it again.')
    return row


def _made(row: Appointment, square: SquareClient) -> SquareBooking | None:
    """By our number in its note: the staff may have moved it already. Else by the time, the person and its age."""
    known = set(Appointment.objects.filter(environment=row.environment).exclude(square_booking_id='').values_list(
        'square_booking_id', flat=True).filter(square_customer_id=row.square_customer_id))
    found = [booking for booking in square.list_bookings(
        customer_id=row.square_customer_id, start=row.start_at - LOOK_BACK, end=row.start_at + LOOK_AHEAD)
        if booking.id not in known and booking.segments]
    return next((booking for booking in found if booking.ref == row.ref), None) or next(
        (booking for booking in found if not booking.ref and _looks_like(row, booking)), None)


def _looks_like(row: Appointment, booking: SquareBooking) -> bool:
    created = parse_datetime(booking.created_at) if booking.created_at else None
    return bool(created and created >= row.created_at - CLOCK_SKEW and booking.segments[0].team_id == row.team_id
                and parse_datetime(booking.start_at) == row.start_at)


# --- Move and cancel ----------------------------------------------------------------------------------

def move(row: Appointment, *, start: datetime, minutes: int, team_id: str, client_note: str, tell_client: bool,
         accept: str, user) -> Appointment:
    """Another time, length or person of the same appointment. The service, the office and the address stay: Square
    does not change them."""
    _changeable(row)
    if row.square_status == 'PENDING':   # nobody accepted it, so the client must not get a confirmed event
        raise Refused('pending')
    if start <= timezone.now():
        raise Refused('past')
    if (start, minutes, team_id, client_note) == (row.start_at, row.minutes, row.team_id, row.client_note):
        raise Refused('same')
    square = client('write', tries=2)
    try:
        booking = square.get_booking(row.square_booking_id)
        if booking is None or booking.version != row.square_version:
            sync(row.square_booking_id)
            raise Refused('changed')
        if len(booking.segments) != 1:
            raise Refused('several_services')
        if (start, minutes, team_id) != (row.start_at, row.minutes, row.team_id):
            _agree(times.verdict(square, catalog.service(row.service_id), location_id=row.location_id, team_id=team_id,
                                 start=start, minutes=minutes, zone=row.timezone, moving=row), accept)
        team_name = catalog.name_of(team_id)
        segment, body = booking.segments[0], {'version': booking.version}
        item = catalog.service(segment.service_id, fresh=True) if (minutes, team_id) != (row.minutes, row.team_id) \
            else None   # a service that was edited has a new version, and Square may want that one
    except SquareError as exc:
        raise refusal(exc) from None
    if start != row.start_at:
        body['start_at'] = utc(start)
    if (minutes, team_id) != (row.minutes, row.team_id):
        body['appointment_segments'] = [
            _segment(segment.service_id, item.version if item else segment.service_version, team_id, minutes)]
    if client_note != row.client_note:
        body['customer_note'] = client_note[:NOTE_MAX]
    change = {'start_at': utc(start), 'minutes': minutes, 'team_id': team_id, 'team_name': team_name,
              'client_note': client_note, 'tell': tell_client and bool(row.client_email), 'by': user.get_username(),
              'key': str(uuid.uuid4()), 'version': booking.version,
              'note_only': (start, minutes, team_id) == (row.start_at, row.minutes, row.team_id),
              'address': _address_of(row, booking)}
    with transaction.atomic():
        locks.hold([_calendar(team_id)])
        if accept != 'busy' and times.ours_in_the_way(team_id, start, minutes, exclude=row.pk):
            raise Refused('busy')
        _claim(row, 'move', change)
    return _change(row, lambda: _address_back(square, _update(square, row, change, body), change))


def _update(square: SquareClient, row: Appointment, change: dict, body: dict) -> SquareBooking:
    key, address = change['key'], change['address']
    try:
        return square.update_booking(row.square_booking_id, {'idempotency_key': key, 'booking': body})
    except SquarePermanent as exc:
        if not address or not ADDRESS_FIELD.search(exc.field):
            raise
    # The docs name a check that asks for the address again.
    return square.update_booking(row.square_booking_id, {
        'idempotency_key': str(uuid.uuid5(uuid.UUID(key), 'address')), 'booking': {**body, 'address': address}})


def _address_of(row: Appointment, booking: SquareBooking) -> dict:
    """The address of a mobile appointment for `_address_back`. Square refuses one with a country."""
    if row.kind != 'mobile':
        return {}
    fields = booking.address_fields
    if not booking.address:   # lost before: ours is the right one
        parts = words.split_address(row.place)
        fields = {'address_line_1': parts.get('street'), 'locality': parts.get('city'),
                  'administrative_district_level_1': parts.get('state'), 'postal_code': parts.get('zip')}
    return {name: fields[name] for name in ADDRESS_NAMES if fields.get(name)}


def _address_back(square: SquareClient, booking: SquareBooking, change: dict) -> SquareBooking:
    """Measured on the live account, 24.12.2026: every update takes the address away from an appointment that has one,
    also when the address is sent along, and sets it on one that has none. So it goes back in a second call. The
    version in it stops a repeat, which would take the address away again."""
    address = change.get('address')
    if not address or booking.address or booking.status not in ACTIVE:
        return booking
    body = {'idempotency_key': str(uuid.uuid5(uuid.UUID(change['key']), f'address:{booking.version}')),
            'booking': {'version': booking.version, 'address': address}}
    for _try in range(2):
        try:
            return square.update_booking(booking.id, body)
        except (SquarePermanent, WriteBlocked) as exc:
            logger.warning('booking_address_refused booking=%s code=%s', booking.id, exc.code)
            break
        except SquareTransient as exc:   # the same key: Square does it once
            logger.warning('booking_address_unknown booking=%s code=%s', booking.id, exc.code)
    return booking   # the page and an alert say that the address is missing


def cancel(row: Appointment, *, reason: str, tell_client: bool, user) -> Appointment:
    _changeable(row)
    if row.square_status == 'PENDING':   # Square cancels only an accepted one
        raise Refused('pending')
    square = client('write', tries=2)
    change = {'tell': tell_client and bool(row.client_email), 'reason': reason, 'by': user.get_username(),
              'key': str(uuid.uuid4())}
    _claim(row, 'cancel', change)
    return _change(row, lambda: square.cancel_booking(
        row.square_booking_id, version=row.square_version or 0, key=change['key']))


def _changeable(row: Appointment) -> None:
    _live(row.account.is_test)
    if row.stage != 'booked' or row.square_status not in ACTIVE:
        raise Refused('not_active')
    if row.change_op:
        raise Refused('changing')


def _claim(row: Appointment, op: str, change: dict) -> None:
    now = timezone.now()
    free = Appointment.objects.filter(pk=row.pk, change_op='', stage='booked', square_version=row.square_version)
    # A missing address in Square stays said until somebody corrected it.
    code = 'address_lost' if row.error_code == 'address_lost' else ''
    if not free.update(change_op=op, change=change, change_at=now, error_code=code, updated_at=now):
        raise Refused('changing')
    row.change_op, row.change, row.change_at = op, change, now


def _release(row: Appointment) -> None:
    Appointment.objects.filter(pk=row.pk).update(change_op='', change={}, change_at=None, updated_at=timezone.now())
    row.change_op, row.change, row.change_at = '', {}, None


def _change(row: Appointment, call) -> Appointment:
    try:
        booking = call()
    except SquareConflict:   # somebody changed it in the Square app meanwhile
        _release(row)
        sync(row.square_booking_id)
        raise Refused('changed') from None
    except (SquareAuth, WriteBlocked) as exc:
        _release(row)
        raise refusal(exc) from None
    except SquarePermanent as exc:
        logger.warning('booking_change_refused ref=%s op=%s code=%s field=%s', row.ref, row.change_op, exc.code,
                       exc.field)
        team_id = row.change.get('team_id', '')
        _release(row)
        raise refusal(exc, row, team_id=team_id) from None
    except SquareTransient as exc:
        if exc.code in NOT_SENT:
            _release(row)
            raise refusal(exc) from None
        # Done: told as ours. Not seen yet: the tick decides.
        return sync(row.square_booking_id, by_us=True) or row
    return _apply(row.pk, booking, done=True)


# --- What Square says ---------------------------------------------------------------------------------

def sync(booking_id: str, *, by_us: bool = False) -> Appointment | None:
    """Read one appointment of ours again (webhook, tick, page). None: it is not on any record. `by_us`: the
    caller makes the change that is open."""
    row = Appointment.objects.filter(environment=billing.environment(), square_booking_id=booking_id).first()
    if row is None or not booking_id:
        return None
    if row.purged_at:   # its client data must not come back
        return row
    try:
        booking = client('read', tries=1).get_booking(booking_id)
    except SquareError:
        if row.change_op:   # the page and the tick come back to it
            return row
        raise
    if booking is not None and row.change_op == 'move' and row.change.get('address') and not booking.address \
            and booking.version > row.change['version']:
        if not by_us and row.change_at and timezone.now() - row.change_at < ADDRESS_WAIT:
            return row   # between our two calls
        try:
            booking = _address_back(client('write', tries=1), booking, row.change)
        except SquareError:   # no access: say what is in the calendar
            pass
    return _apply(row.pk, booking)


def _apply(pk: int, booking: SquareBooking | None, *, done: bool = False) -> Appointment:
    """`done`: this is the answer of Square to our move or cancel."""
    name = _team_name(Appointment.objects.get(pk=pk), booking)
    with transaction.atomic():
        row = Appointment.objects.select_for_update().select_related('account').get(pk=pk)
        if booking is not None and row.square_version is not None and booking.version < row.square_version:
            return row   # an older answer came later
        before, old_name, old_team = _seen(row), row.team_name, row.team_id
        was = {'start_at': row.start_at.isoformat(), 'minutes': row.minutes, 'team': row.team_name}
        if booking is None:
            row.square_status, row.last_synced_at = 'GONE', timezone.now()
        else:
            _copy(row, booking, name)
        change, ours, lost, address = row.change, '', '', ''
        done = bool(row.change_op) and (done or _is_done(row, booking))
        if booking is not None:
            address = _copy_address(row, booking, by_us=done and row.change_op == 'move')
        if done:
            ours = {'move': 'moved', 'cancel': 'canceled'}[row.change_op]
            row.tell_client, row.client_note = change['tell'], change.get('client_note', row.client_note)
            row.cancel_reason = change.get('reason', '')
            row.client_behind = bool(row.client_email) and not row.tell_client
        elif row.change_op and row.change_at and timezone.now() - row.change_at > CHANGE_WAIT:
            lost = row.change_op
        changed = not ours and _seen(row) != before   # in the Square app
        if changed:
            row.client_behind = bool(row.client_email) and row.square_status != 'NO_SHOW'
        if ours or lost:
            row.change_op, row.change, row.change_at = '', {}, None
        if ours or changed:
            row.sequence += 1
        if lost:
            row.error_code = f'{lost}_lost'
        elif address == 'bad':
            row.error_code = 'address_lost'
        elif address == 'good' or ((ours or changed) and row.error_code != 'address_lost'):
            row.error_code = ''
        row.save()
        by = change.get('by', '')
        if ours or changed:
            notices.tell(row, ours or 'changed', old_team=old_team, was=was, by=by if ours else '')
        if lost:
            notices.tell(row, 'lost', by=by, op=lost)
        if ours or changed or row.team_name != old_name:
            zoho_sync.mark_dirty(row.account)
    if lost:
        what = {'move': 'moved', 'cancel': 'canceled'}[lost]
        alert_ops('booking_change_lost', f'{row.ref}:{change.get("key", "")}',
                  f'Square appointments: one was not {what}',
                  f'{row.ref} was not {what}: Square did not answer, and its calendar still has the old one. Nobody '
                  'was told about a change. Open the record in Zoho and do it again.')
    if address == 'bad':
        alert_ops('booking_address', f'{row.ref}:{row.square_version}', 'Square appointments: check an address',
                  f'{row.ref} has no address or another address in Square after a change. Open it in the Square app '
                  'and compare it with the Zoho record.')
    return row


def _seen(row: Appointment) -> tuple:
    return row.start_at, row.minutes, row.team_id, row.square_status, row.place


def _is_done(row: Appointment, booking: SquareBooking | None) -> bool:
    """A read shows the change whose answer was lost."""
    if row.change_op == 'cancel':
        return row.square_status not in ACTIVE
    change = row.change
    if booking is None or change.get('note_only') and _flat(booking.customer_note) != _flat(change['client_note']):
        return False
    return (row.square_status in ACTIVE and (row.square_version or 0) > change['version']
            and row.start_at == parse_datetime(change['start_at'])
            and row.minutes == change['minutes'] and row.team_id == change['team_id'])


def _flat(text: str) -> str:
    return ' '.join(text[:NOTE_MAX].split())


def _copy(row: Appointment, booking: SquareBooking, team_name: str) -> None:
    row.square_version, row.square_status = booking.version, booking.status
    row.last_synced_at = timezone.now()
    start = parse_datetime(booking.start_at) if booking.start_at else None
    if start is not None:
        row.start_at = start
    if booking.minutes:
        row.minutes = min(booking.minutes, 1440)
    if booking.segments:
        row.team_id, row.team_name = booking.segments[0].team_id, team_name


def _copy_address(row: Appointment, booking: SquareBooking, *, by_us: bool) -> str:
    """'' the same as before, 'good' corrected in the Square app, 'bad' Square lost it or our own move changed it: then
    ours stays, and somebody has to look."""
    if row.kind != 'mobile' or booking.address == row.square_place:
        return ''
    row.square_place = booking.address
    if not booking.address or (by_us and booking.address != row.place):
        return 'bad'
    row.place = booking.address
    return 'good'


def _team_name(row: Appointment, booking: SquareBooking | None) -> str:
    """Before the transaction: it may be a call to Square."""
    team_id = booking.segments[0].team_id if booking is not None and booking.segments else row.team_id
    if team_id == row.team_id and row.team_name:
        return row.team_name
    if row.change.get('team_id') == team_id and row.change.get('team_name'):
        return row.change['team_name']
    try:
        return catalog.name_of(team_id)
    except SquareError:   # only a name, and the next read of this appointment asks again
        return ''


# --- Made by hand in Square ---------------------------------------------------------------------------

def by_hand(source: SourceRecord, recipient: Recipient) -> list[SquareBooking]:
    """Coming appointments of this client that are on no record yet. One whose answer was lost is ours: the tick
    finds it."""
    square = client('read', tries=2)
    sure, _perhaps = clients.look(source, recipient, square)
    now, found = timezone.now(), []
    for profile in sure[:3]:
        found += square.list_bookings(customer_id=profile.id, start=now - timedelta(hours=2),
                                      end=now + timedelta(days=30))
    ours = set(Appointment.objects.filter(environment=billing.environment(), square_booking_id__in=[
        booking.id for booking in found]).values_list('square_booking_id', flat=True))
    writing = list(Appointment.objects.filter(environment=billing.environment(), stage__in=IN_FLIGHT,
                                              square_customer_id__in=[profile.id for profile in sure]))
    return sorted((booking for booking in found if booking.status in ACTIVE and booking.id not in ours
                   and not any(booking.ref == row.ref or booking.segments and _looks_like(row, booking)
                               for row in writing)), key=lambda booking: booking.start_at)


def attach(booking_id: str, *, source: SourceRecord, recipient: Recipient, account: OrderAccount, user) -> Appointment:
    """Put an appointment that was made in the Square app on this record: Zoho shows it and follows its changes. The
    client gets no email from us for it, unless a manager asks for one later."""
    _live(source.is_test)
    try:
        booking = next((item for item in by_hand(source, recipient) if item.id == booking_id), None)
        if booking is None or not booking.segments:
            raise Refused('booking_gone')
        office, segment = locations.get(booking.location_id), booking.segments[0]
        kind = {'CUSTOMER_LOCATION': 'mobile', 'PHONE': 'phone'}.get(booking.location_type, 'office')
        place = {'mobile': booking.address, 'phone': ''}.get(kind, office.address if office else '')
        row = Appointment(
            environment=billing.environment(), source='square', stage='booked', account=account, owner=user,
            made_by=user.get_username(), client_name=recipient.name, client_email=recipient.email,
            client_phone=recipient.phone_e164, square_customer_id=booking.customer_id,
            kind=kind, service_id=segment.service_id,
            service_name=catalog.name_of_service(segment.service_id), team_id=segment.team_id,
            team_name=catalog.name_of(segment.team_id), location_id=booking.location_id,
            timezone=(office.timezone if office else '') or 'America/New_York',
            place=place, square_place=booking.address,
            start_at=parse_datetime(booking.start_at), minutes=booking.minutes or 30, square_booking_id=booking.id,
            tell_client=False)
    except SquareError as exc:
        raise refusal(exc) from None
    _copy(row, booking, row.team_name)
    try:
        with transaction.atomic():
            row.save()
            notices.tell(row, 'attached')
            zoho_sync.mark_dirty(account)
    except IntegrityError:   # put on a record in another window
        raise Refused('booking_gone') from None
    return row


def why_no_email(row: Appointment) -> str:
    """The code of the reason why the client can not get an email about it now, or ''."""
    if not row.client_email:
        return 'no_email'
    if row.stage != 'booked' or row.change_op:
        return 'changing'
    if row.square_status == 'NO_SHOW' or (row.square_status in ACTIVE and row.start_at <= timezone.now()):
        return 'started'
    if row.square_status == 'PENDING' and row.source == 'square':   # a request of the client that nobody accepted
        return 'pending'
    return ''


def send_again(row: Appointment) -> None:
    """The client gets the appointment as it is now, with the calendar event."""
    code = why_no_email(row)
    if code:
        raise Refused(code)
    _live(row.account.is_test)
    active = row.square_status in ACTIVE
    with transaction.atomic():
        row = Appointment.objects.select_for_update().get(pk=row.pk)
        row.sequence += 1
        row.tell_client, row.client_behind = True, False
        row.save(update_fields=['sequence', 'tell_client', 'client_behind', 'updated_at'])
        notices.tell_client(row, 'canceled' if not active else 'moved' if notices.client_knows_other(row) else 'booked')

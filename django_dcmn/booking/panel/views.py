"""The appointment panel: the login, the record and the look of the invoice panel, one page per step.

`GET /booking/panel/?module=&id=` opens a Zoho record. Form → Review → booked. An appointment is found by its public id
inside this record and its quote only.
"""

import logging
import uuid
from collections import OrderedDict
from datetime import date, datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_GET, require_http_methods

from billing import flags as billing
from billing import sources
from billing.messages import panel as billing_messages
from billing.models import OrderAccount
from billing.panel.context import PanelState, shell
from billing.panel.forms import phone_text
from billing.panel.views import Stop, closed, enter, guarded, throttle
from billing.security import login_is_fresh
from billing.square.client import client
from billing.square.types import SquareAuth, SquareError, SquarePermanent
from crm.api_views import Refusal
from quotes.validation import clean_text, short_text

from .. import catalog, clients, engine, flags, messages, times, words
from ..errors import NeedClient, Refused
from ..models import ACTIVE, IN_FLIGHT, Appointment
from . import forms

logger = logging.getLogger(__name__)

DAYS = 7
FAR_DAYS = 180
ZONE = 'America/New_York'
OPS = ('review', 'edit', 'book', 'move', 'cancel', 'attach', 'send_again')
SHOW_HOURS = timedelta(hours=24)   # how long a past appointment can still be changed
# After these a page shows the appointment as it is. A redirect, so that a reload of the page never repeats the change.
SAID = ('changed', 'changing', 'not_active', 'several_services', 'pending', 'started', 'no_email', 'off')


# --- Entry --------------------------------------------------------------------------------------------------

@guarded
@require_http_methods(['GET', 'POST'])
def panel(request):
    """GET, POST /booking/panel/?module=&id=[&from=gmail][&appointment=][&move=][&cancel=]"""
    state = _open(request)
    if request.method == 'POST':
        op = request.POST.get('op', '')
        if op not in OPS:
            return closed(request, 'bad_request', back=url(state))
        return HANDLERS[op](request, state)
    for name, page in (('appointment', _result), ('move', _move_page), ('cancel', _cancel_page)):
        if name in request.GET:
            return page(request, state, _find(request, state, request.GET[name]))
    return _form(request, state)


def _open(request, *, poll: bool = False) -> PanelState:
    role = enter(request)
    throttle(request, 'poll' if poll else 'panel')
    if not flags.live():
        raise Stop(_closed(request, 'off'))
    if not login_is_fresh(request):   # before the form is filled in, not after
        raise Stop(_closed(request, 'reauth', login=request.get_full_path()))
    try:
        source = sources.gate(request.GET.get('module', ''), request.GET.get('id', ''))
    except Refusal as refusal:
        raise Stop(closed(request, refusal.code, message=refusal.message, status=refusal.http_status)) from None
    if flags.test_only() and not source.is_test:
        raise Stop(_closed(request, 'test_only'))
    account = sources.account_for(source)
    return PanelState(source=source, account=account, family=tuple(sources.family_of(account)), user=request.user,
                      role=role, origin='gmail' if request.GET.get('from') == 'gmail' else '')


def _closed(request, code: str, **options) -> HttpResponse:
    status, text = messages.CODES[code]
    known = code if code in billing_messages.CODES else 'bad_request'
    return closed(request, known, message=text, status=status, **options)


def url(state: PanelState, name: str = 'booking_panel', **extra) -> str:
    query = {'module': state.source.module, 'id': state.source.record_id} | (
        {'from': state.origin} if state.origin else {}) | extra
    return f'{reverse(name)}?{urlencode(query)}'


def _find(request, state: PanelState, public_id: str) -> Appointment:
    try:
        key = uuid.UUID(str(public_id))
    except ValueError:
        key = None
    row = Appointment.objects.select_related('account').filter(
        public_id=key, environment=billing.environment(), account__in=state.family).first() if key else None
    if row is None:
        raise Stop(_closed(request, 'appointment_gone', back=url(state), back_text='Open the panel'))
    return row


def _context(state: PanelState, step: int, **extra) -> dict:
    context = shell(state, step)
    badges = [word for word in context['badges'] if word not in ('TEST ONLY', 'PAUSED')]   # those are of the invoices
    if flags.test_only():
        badges.append('TEST ONLY')
    return context | {'page_url': url(state), 'badge': 'Appointment', 'first_step': 'Appointment', 'badges': badges,
                      'paused': '', 'dry_run': False} | extra


# --- What the pages show --------------------------------------------------------------------------------------

def card(state: PanelState, row: Appointment) -> dict:
    """One appointment as a template shows it."""
    status = words.STATUSES.get(row.square_status, row.square_status)
    if row.stage in ('sending', 'unknown'):
        status, css = 'Checking', 'suggested'
    elif row.stage == 'failed':
        status, css = 'Not booked', 'failed'
    else:
        css = 'paid' if row.square_status in ACTIVE else 'canceled'
    open_ = row.stage == 'booked' and row.square_status in ACTIVE and not row.change_op \
        and row.start_at > timezone.now() - SHOW_HOURS
    return {
        'row': row, 'ref': row.ref, 'status': status, 'css': css,
        'day': words.long_day(words.local(row.start_at, row.timezone)),
        'span': words.span(row.start_at, row.minutes, row.timezone), 'length': words.length(row.minutes),
        'when': words.when(row.start_at, row.timezone), 'kind': words.KINDS[row.kind],
        'service': row.service_name or 'Appointment', 'team': row.team_name, 'link': row.link,
        'where': {'online': row.link or 'The link is sent later', 'phone': 'We call the client'}.get(
            row.kind, row.place),
        'lost': _lost(row), 'version': row.square_version, 'may_email': not engine.why_no_email(row),
        'open': open_, 'future': open_ and row.start_at > timezone.now(), 'by_hand': row.source == 'square',
        'details': url(state, appointment=row.public_id),
        # A request has to be accepted first; Square cancels only an accepted one.
        'move': '' if row.square_status == 'PENDING' else url(state, move=row.public_id),
        'cancel': '' if row.square_status == 'PENDING' else url(state, cancel=row.public_id)}


def _lost(row: Appointment) -> str:
    texts = [messages.LOST] if row.error_code in ('move_lost', 'cancel_lost') else []
    missing = row.stage == 'booked' and row.kind == 'mobile' and row.place and not row.square_place
    if row.square_status in ACTIVE and (missing or row.error_code == 'address_lost'):
        texts.append(messages.LOST_ADDRESS)
    return ' '.join(texts)


def _rows(state: PanelState) -> list[Appointment]:
    return list(Appointment.objects.select_related('account').filter(
        account__in=state.family, environment=billing.environment()).exclude(stage='failed').order_by('-start_at')[:20])


def _upcoming(rows: list[Appointment]) -> Appointment | None:
    now = timezone.now()
    return next((row for row in reversed(rows) if row.active and row.end_at > now), None)


def _zone(location_id: str) -> str:
    office = next((item for item in catalog.offices() if item.id == location_id), None)
    return (office.timezone if office else '') or ZONE


# --- The form ------------------------------------------------------------------------------------------------

def _form(request, state: PanelState, values: forms.Values | None = None, *, code: str = '', profiles=(),
          status: int = 0):
    try:
        services, staff, offices = catalog.services(), catalog.staff(), catalog.offices()
    except SquareError as exc:
        return _closed(request, engine.refusal(exc).code, back=url(state), back_text='Try again')
    values = values or forms.from_source(state.source, services, offices)
    if code in messages.ACCEPT:
        forms.as_typed(values, _zone(values.office))
    rows = _rows(state)
    coming = _upcoming(rows)
    asked = forms.wanted(state.source)
    context = _context(
        state, 1, values=values, services=services, staff=staff, offices=offices,
        kinds=[(kind, words.KINDS[kind]) for kind in forms.KINDS], lengths=_lengths(values.minutes),
        rows=[card(state, row) for row in rows],
        upcoming=messages.UPCOMING.format(what=_what(coming)) if coming else '',
        instructions={'texts': messages.INSTRUCTIONS, 'sign': messages.DO_NOT_SIGN},
        asked=words.when(asked, ZONE) if asked else '', times_url=url(state, 'booking_times'),
        client_url=url(state, 'booking_client'), first_day=_first_day(values, asked),
        profiles=[_profile(item) for item in profiles], today=_today().isoformat(),
        catalog={item.id: {'minutes': item.minutes, 'notary': messages.is_notary(item.name)} for item in services})
    problems = [{'place': place, 'text': text} for place, text in values.problems.items()]
    context['bad'] = {*values.problems, PLACES.get(code, '')}
    context['accept'] = _accepted(values, code, _zone(values.office))
    if code in messages.ACCEPT:
        problems.append({'place': 'accept', 'text': messages.PROBLEMS['accept']})
        status = status or messages.CODES[code][0]
    elif code:
        problems.append({'place': PLACES.get(code, ''), 'text': messages.CODES[code][1]})
        status = status or messages.CODES[code][0]
    context['problems'] = problems
    return render(request, 'booking/panel/form.html', context, status=status or (400 if problems else 200))


def _accepted(values: forms.Values, code: str, zone: str) -> dict | None:
    """The question about a busy or closed time. A yes stays when the form comes back for another reason."""
    given = '' if code in messages.ACCEPT else forms.agreed(values, zone)
    code = given or code
    if code not in messages.ACCEPT:
        return None
    return {'code': code, 'text': messages.CODES[code][1], 'tick': messages.ACCEPT[code],
            'what': forms.what(values, zone), 'checked': bool(given)}


PLACES = {'need_phone': 'phone', 'service_gone': 'service', 'office_gone': 'office', 'past': 'slot',
          'bad_address': 'street', 'not_bookable': 'team'}


def _what(row: Appointment) -> str:
    parts = [words.when(row.start_at, row.timezone), row.service_name, f'with {row.team_name}' if row.team_name else '']
    return ', '.join(part for part in parts if part)


def _lengths(chosen: int) -> list[tuple[int, str]]:
    return [(minutes, words.length(minutes)) for minutes in sorted({*forms.LENGTHS, *([chosen] if chosen else [])})]


def _today():
    return timezone.localdate(timezone=ZoneInfo(ZONE))


def _first_day(values: forms.Values, asked: datetime | None) -> str:
    chosen = values.when(ZONE)
    moment = chosen[0] if chosen else asked
    day = words.local(moment, ZONE).date() if moment else _today()
    return max(day, _today()).isoformat()


def _profile(item) -> dict:
    name = ' '.join(part for part in (item.given_name, item.family_name) if part) or item.company_name or 'No name'
    return {'id': item.id, 'name': name, 'email': item.email, 'phone': phone_text(item.phone)}


# --- Free times (a part of the page) ----------------------------------------------------------------------------

@guarded
@require_GET
def free_times(request):
    """GET /booking/panel/times/?service=&office=&team=&minutes=&day=&slot=[&appointment=] — no Zoho call.
    `appointment`: the one that is being moved."""
    enter(request)
    throttle(request, 'poll')
    if not flags.live():
        return _closed(request, 'off')
    day = parse_date(request.GET.get('day', '')) if len(request.GET.get('day', '')) == 10 else None
    today = _today()
    day = min(max(day or today, today), today + timedelta(days=FAR_DAYS))
    minutes = request.GET.get('minutes', '')
    context = {'first': day.isoformat(), 'chosen': request.GET.get('slot', ''),
               'earlier': max(today, day - timedelta(days=DAYS)).isoformat() if day > today else '',
               'later': (day + timedelta(days=DAYS)).isoformat() if day < today + timedelta(days=FAR_DAYS) else '',
               'range': f'{_short_day(day)} to {_short_day(day + timedelta(days=DAYS - 1))}'}
    try:
        item = catalog.service(request.GET.get('service', ''))
        office, team = request.GET.get('office', ''), request.GET.get('team', '')
        if not request.GET.get('service') or not (minutes.isascii() and minutes.isdigit() and 5 <= int(minutes) <= 720):
            context['text'] = 'Choose the service first.'
        elif item is None:   # made in the Square app with a service that is not open for booking
            context['text'] = messages.NOT_OFFERED
        else:
            zone, outside = _zone(office), times.is_outside(item, team)
            start = datetime.combine(day, datetime.min.time(), tzinfo=ZoneInfo(zone))
            found = times.free_times(client('read', tries=2), item, location_id=office, team_id=team,
                                     minutes=int(minutes), start=start, end=start + timedelta(days=DAYS), zone=zone,
                                     moving=_of_record(request) if request.GET.get('appointment') else None)
            context['days'] = _days(found, zone)
            name = (catalog.name_of(team) if outside else '') or 'This person'
            if not context['days']:
                context['text'] = messages.NO_GAPS.format(name=name) if outside else messages.NO_TIMES
            elif outside:
                context['text'] = messages.GAPS.format(name=name)
    except SquareAuth:
        context['text'] = messages.CODES['square_auth'][1]
    except SquarePermanent as exc:
        logger.warning('booking_times_refused code=%s field=%s', exc.code, exc.field)
        context['text'] = messages.NO_TIMES
    except SquareError:
        context['text'] = messages.CODES['square_down'][1]
    return render(request, 'booking/panel/_times.html', context)


def _short_day(day: date) -> str:
    return words.day(datetime.combine(day, datetime.min.time())).rpartition(',')[0]


def _days(found: dict[datetime, str], zone: str) -> list[dict]:
    days: OrderedDict = OrderedDict()
    for moment, person in found.items():
        there = words.local(moment, zone)
        days.setdefault(there.date(), []).append({
            'value': f'{engine.utc(moment)}|{person}', 'clock': words.clock(there), 'team': catalog.name_of(person)})
    return [{'day': f'{day:%A}, {day:%b} {day.day}', 'short': f'{day:%a}', 'date': f'{day:%b} {day.day}', 'times': rows}
            for day, rows in days.items()]


# --- Appointments of the client in Square (a part of the page) ----------------------------------------------------

@guarded
@require_GET
def client_bookings(request):
    state = _open(request, poll=True)
    try:
        found = engine.by_hand(state.source, clients.in_zoho(state.source))
        rows = [{'id': booking.id,
                 'when': words.when(datetime.fromisoformat(booking.start_at), _zone(booking.location_id)),
                 'service': catalog.name_of_service(booking.segments[0].service_id) if booking.segments else '',
                 'team': catalog.name_of(booking.segments[0].team_id) if booking.segments else ''} for booking in found]
    except SquareError:
        return HttpResponse('')
    return render(request, 'booking/panel/_client.html', {'rows': rows, 'action': url(state)})


# --- Review and book ---------------------------------------------------------------------------------------------

def _review(request, state: PanelState):
    return _reviewed(request, state, forms.from_post(request.POST))


def _reviewed(request, state: PanelState, values: forms.Values):
    try:
        zone = _zone(values.office)
        values.problems = forms.check(values, zone=zone)
        if _upcoming(_rows(state)) is not None and not values.again:
            values.problems['again'] = messages.PROBLEMS['again']
        if values.problems:
            return _form(request, state, values)
        start, team_id = values.when(zone)
        if start <= timezone.now():
            return _form(request, state, values, code='past')
        square, item = client('read', tries=2), catalog.service(values.service)
        if item is None:
            return _form(request, state, values, code='service_gone')
        verdict = times.verdict(square, item, location_id=values.office, team_id=team_id, start=start,
                                minutes=values.minutes, zone=zone)
        # A yes to 'busy' stays also when Square says free: our own appointment may be on its way to that calendar.
        given = forms.agreed(values, zone)
        values.accept = given if verdict != 'free' or given == 'busy' else ''
        if verdict != 'free' and values.accept not in (verdict, 'busy'):
            return _form(request, state, values, code=verdict)
        try:
            profile = clients.pick(state.source, values.recipient, values.customer, square)
        except NeedClient as need:
            values.problems['customer'] = messages.PROBLEMS['customer']
            return _form(request, state, values, profiles=need.profiles)
        except Refused as refused:
            values.customer = ''
            return _form(request, state, values, code=refused.code)
        office = next((item_ for item_ in catalog.offices() if item_.id == values.office), None)
        context = _context(
            state, 2, values=values, day=words.long_day(words.local(start, zone)),
            span=words.span(start, values.minutes, zone), length=words.length(values.minutes), service=item.name,
            team=catalog.name_of(team_id) or team_id,
            kind=words.KINDS[values.kind], where=_place(values, office), office=office.name if office else '',
            profile=_profile(profile) if profile else None, adds_phone=bool(profile and not profile.phone),
            recipient=values.recipient, phone=phone_text(values.recipient.phone_e164),
            warning=messages.CODES[values.accept][1] if values.accept else '', staff_told=_staff_told(team_id),
            payload=forms.sign(values, record_id=state.source.record_id), nonce=uuid.uuid4().hex)
    except SquareError as exc:
        return _form_after(request, state, values, exc)
    return render(request, 'booking/panel/review.html', context)


def _staff_told(team_id: str) -> str:
    """'yes', 'no' (Square has no address of this person) or '' (we do not know, or these emails are off)."""
    if not flags.staff_emails():
        return ''
    try:
        return 'yes' if catalog.email_of(team_id) else 'no'
    except SquareError:
        return ''


def _form_after(request, state: PanelState, values: forms.Values, exc: SquareError):
    logger.warning('booking_review_failed code=%s', exc.code)
    return _form(request, state, values, code=engine.refusal(exc).code)


def _place(values: forms.Values, office) -> str:
    if values.kind == 'mobile':
        region = f'{values.state} {values.zip}'
        return ', '.join(part for part in (values.street, values.unit, values.city, region) if part)
    if values.kind == 'online':
        return values.link or 'Online, the link is sent later'
    return (office.address or office.name) if office else ''


def _payload(request, state: PanelState) -> tuple[forms.Values | None, bool]:
    return forms.unsign(request.POST.get('payload', ''), record_id=state.source.record_id)


def _edit(request, state: PanelState):
    values, _old = _payload(request, state)
    return _form(request, state, values, code='' if values else 'expired')


def _book(request, state: PanelState):
    nonce = request.POST.get('nonce', '')
    if len(nonce) != 32 or not nonce.isalnum():
        return closed(request, 'bad_request', back=url(state))
    first = Appointment.objects.filter(nonce=nonce, account=state.account).first()
    if first is not None:   # a double click, or a resend by the browser
        return HttpResponseRedirect(url(state, appointment=first.public_id))
    values, old = _payload(request, state)
    if values is None or old:
        return _form(request, state, values, code='expired')
    try:
        zone = _zone(values.office)
        start, team_id = values.when(zone)
        office = next((item for item in catalog.offices() if item.id == values.office), None)
        row = engine.book(engine.Plan(
            kind=values.kind, service_id=values.service, location_id=values.office, team_id=team_id, start=start,
            minutes=values.minutes, recipient=values.recipient, address=values.address,
            place='' if values.kind == 'online' else _place(values, office),
            link=values.link if values.kind == 'online' else '', client_note=values.client_note,
            staff_note=values.staff_note, tell_client=values.tell, customer=values.customer, accept=values.accept),
            source=state.source, account=state.account, user=request.user, nonce=nonce)
    except NeedClient as need:
        values.problems = {'customer': messages.PROBLEMS['customer']}
        return _form(request, state, values, profiles=need.profiles)
    except Refused as refused:
        if refused.code == 'client_gone':
            values.customer = ''
        return _form(request, state, values, code=refused.code)
    except SquareError as exc:
        return _form_after(request, state, values, exc)
    return HttpResponseRedirect(url(state, appointment=row.public_id))


# --- One appointment ------------------------------------------------------------------------------------------------

def _said(state: PanelState, row: Appointment, code: str) -> HttpResponse:
    """Why the last click changed nothing, on the page of the appointment."""
    return HttpResponseRedirect(url(state, appointment=row.public_id, said=code))


def _result(request, state: PanelState, row: Appointment, *, code: str = ''):
    said = request.GET.get('said', '') if not code else ''
    if row.stage == 'booked' and not code and row.last_synced_at \
            and row.last_synced_at < timezone.now() - timedelta(minutes=2):
        try:   # what Square has now, not what it had
            row = engine.sync(row.square_booking_id) or row
        except SquareError:
            pass
    notices = list(row.notices.order_by('-pk'))
    client_notice = next((item for item in notices if item.audience == 'client' and item.state != 'skipped'), None)
    staff = [item for item in notices if item.audience == 'staff']
    staff = [item for item in staff if item.sequence == staff[0].sequence]   # the new person and the one before
    sync = getattr(row.account, 'booking_sync', None)
    context = _context(
        state, 3, item=card(state, row), waiting=_waiting(row), delivering=_delivering(row),
        failed=row.stage == 'failed', checking=messages.CHECKING, failed_text=messages.FAILED,
        behind=messages.BEHIND if row.client_behind else '',
        pending=messages.PENDING if row.square_status == 'PENDING' else '',
        client_notice=client_notice, staff_notices=staff, zoho=sync.state if sync else '', email=row.client_email,
        state_url=url(state, 'booking_state', appointment=row.public_id), new_url=url(state),
        done=_done(row, request.GET.get('done', '')))
    if code or said in SAID:
        context['error'] = {'text': messages.CODES[code or said][1]}
    return render(request, 'booking/panel/result.html', context, status=messages.CODES[code][0] if code else 200)


def _done(row: Appointment, done: str) -> str:
    """The word for the green line, when it is still true."""
    if row.error_code in ('move_lost', 'cancel_lost') or (done == 'canceled') == (row.square_status in ACTIVE):
        return ''
    return {'moved': 'updated', 'canceled': 'canceled'}.get(done, '')


@guarded
@require_GET
def state(request):
    """GET /booking/panel/state/?module=&id=&appointment= — has Square answered? No Zoho call."""
    enter(request)
    throttle(request, 'poll')
    row = _of_record(request)
    if row is None:
        return JsonResponse({'done': True}, status=404)
    return JsonResponse({'done': not _waiting(row), 'told': not _delivering(row)})


def _of_record(request) -> Appointment | None:
    """The appointment of the query, when it is on its record. For the parts of a page that make no Zoho call."""
    account = OrderAccount.objects.filter(environment=billing.environment(), module=request.GET.get('module', ''),
                                          record_id=request.GET.get('id', '')).first()
    try:
        key = uuid.UUID(request.GET.get('appointment', ''))
    except ValueError:
        return None
    return Appointment.objects.filter(public_id=key, account__in=sources.family_of(account)).first() \
        if account else None


def _waiting(row: Appointment) -> bool:
    return row.stage in ('sending', 'unknown') or bool(row.change_op)


def _delivering(row: Appointment) -> bool:
    """The emails and Zoho are on their first try; a later one takes too long to look at."""
    sync = getattr(row.account, 'booking_sync', None)
    return (row.notices.filter(state__in=('pending', 'sending'), attempts=0).exists()
            or bool(sync and sync.state in ('dirty', 'retry') and not sync.attempts and sync.error_code != 'gate'))


# --- Move -------------------------------------------------------------------------------------------------------------

def _why_closed(state: PanelState, row: Appointment) -> str:
    """The code of the reason why it can not be moved or canceled here, or ''."""
    if row.stage in IN_FLIGHT or row.change_op:
        return 'changing'
    if row.stage != 'booked' or row.square_status not in ACTIVE:
        return 'not_active'
    if row.square_status == 'PENDING':
        return 'pending'
    return '' if card(state, row)['open'] else 'over'


def _same_page(request, row: Appointment) -> bool:
    """The page showed the appointment as it still is. Our row may have followed a change in the Square app since."""
    return request.POST.get('version', '') == str(row.square_version)


def _move_page(request, state: PanelState, row: Appointment, values: forms.Values | None = None, *, code: str = ''):
    closed_ = _why_closed(state, row)
    if closed_:
        return _result(request, state, row, code=closed_)
    values = values or forms.from_appointment(row)
    if code in messages.ACCEPT:
        forms.as_typed(values, row.timezone)
    try:
        staff = catalog.staff()
    except SquareError as exc:
        return _closed(request, engine.refusal(exc).code, back=url(state), back_text='Try again')
    problems = [{'place': place, 'text': text} for place, text in values.problems.items()]
    context = _context(
        state, 0, item=card(state, row), values=values, staff=staff, lengths=_lengths(values.minutes),
        times_url=url(state, 'booking_times', appointment=row.public_id), today=_today().isoformat(),
        email=row.client_email,
        first_day=_move_day(values, row), catalog={})
    context['bad'] = set(values.problems)
    context['accept'] = _accepted(values, code, row.timezone)
    if code in messages.ACCEPT:
        problems.append({'place': 'accept', 'text': messages.PROBLEMS['accept']})
    elif code:
        problems.append({'place': '', 'text': messages.CODES[code][1]})
    context['problems'] = problems
    return render(request, 'booking/panel/move.html', context,
                  status=messages.CODES[code][0] if code else 400 if problems else 200)


def _move_day(values: forms.Values, row: Appointment) -> str:
    """The list opens at the chosen time, else at the present one."""
    chosen = values.when(row.timezone)
    moment = chosen[0] if chosen else forms.moment_of(values.picked) or row.start_at
    return min(max(words.local(moment, row.timezone).date(), _today()), _today() + timedelta(days=FAR_DAYS)).isoformat()


def _move(request, state: PanelState):
    row = _find(request, state, request.POST.get('appointment', ''))
    if not _same_page(request, row):
        return _said(state, row, 'changed')
    values = forms.from_post(request.POST)
    values.picked = values.slot or values.picked
    # Without a time only the length, the person or the instructions are new. But a time that was chosen and is not in
    # the list any more must not turn into the old one.
    if not values.custom and not values.slot and not values.picked:
        values.slot = f'{engine.utc(row.start_at)}|{values.team or row.team_id}'
    values.problems = forms.check_time(values, zone=row.timezone)
    if values.problems:
        return _move_page(request, state, row, values)
    start, team_id = values.when(row.timezone)
    try:
        row = engine.move(row, start=start, minutes=values.minutes, team_id=team_id, client_note=values.client_note,
                          tell_client=values.tell, accept=forms.agreed(values, row.timezone), user=request.user)
    except Refused as refused:
        row.refresh_from_db()
        if refused.code in SAID:
            return _said(state, row, refused.code)
        return _move_page(request, state, row, values, code=refused.code)
    return HttpResponseRedirect(url(state, appointment=row.public_id, done='moved'))


# --- Cancel, attach, email again ----------------------------------------------------------------------------

def _cancel_page(request, state: PanelState, row: Appointment, *, code: str = ''):
    closed_ = _why_closed(state, row)
    if closed_:
        return _result(request, state, row, code=closed_)
    context = _context(state, 0, item=card(state, row), email=row.client_email, reason=request.POST.get('reason', ''),
                       tell=request.POST.get('tell') == '1' if request.method == 'POST' else bool(row.client_email))
    if code:
        context['error'] = {'text': messages.CODES[code][1]}
    return render(request, 'booking/panel/cancel.html', context, status=messages.CODES[code][0] if code else 200)


def _cancel(request, state: PanelState):
    row = _find(request, state, request.POST.get('appointment', ''))
    if not _same_page(request, row):
        return _said(state, row, 'changed')
    reason = short_text(request.POST.get('reason', ''), 200)
    if len(reason) < 3:
        return _cancel_page(request, state, row, code='need_reason')
    try:
        row = engine.cancel(row, reason=reason, tell_client=request.POST.get('tell') == '1', user=request.user)
    except Refused as refused:
        row.refresh_from_db()
        if refused.code in SAID:
            return _said(state, row, refused.code)
        return _cancel_page(request, state, row, code=refused.code)
    return HttpResponseRedirect(url(state, appointment=row.public_id, done='canceled'))


def _attach(request, state: PanelState):
    booking_id = clean_text(request.POST.get('booking', ''))[:64]
    try:
        row = engine.attach(booking_id, source=state.source, recipient=clients.in_zoho(state.source),
                            account=state.account, user=request.user)
    except Refused as refused:
        saved = Appointment.objects.filter(environment=billing.environment(), square_booking_id=booking_id,
                                           account__in=state.family).first() if booking_id else None
        if saved is None:
            return _form(request, state, code=refused.code)
        row = saved   # a double click
    return HttpResponseRedirect(url(state, appointment=row.public_id))


def _send_again(request, state: PanelState):
    row = _find(request, state, request.POST.get('appointment', ''))
    try:
        engine.send_again(row)
    except Refused as refused:
        return _said(state, row, refused.code)
    return HttpResponseRedirect(url(state, appointment=row.public_id))


HANDLERS = {'review': _review, 'edit': _edit, 'book': _book, 'move': _move, 'cancel': _cancel, 'attach': _attach,
            'send_again': _send_again}

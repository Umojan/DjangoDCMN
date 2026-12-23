"""The form of an appointment: read from Zoho, from a POST, or from the signed values of the review page."""

import re
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, time
from urllib.parse import urlsplit

from django.core import signing
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime, parse_time

from billing import drafts
from billing.panel.forms import phone_text
from billing.sources import SourceRecord
from billing.types import Recipient, RecipientInput
from quotes.validation import clean_text, short_text

from .. import messages, times, words
from ..models import Appointment

SALT = 'booking.review'
REVIEW_MAX_S = 30 * 60
KINDS = ('office', 'mobile', 'online')
LENGTHS = (15, 30, 45, 60, 75, 90, 120, 150, 180, 240)
NOTE_MAX = 1500
ADDRESS_FIELDS = ('Service_Address_for_mobile', 'Client_Address_Location', 'Client_Address', 'Address')
WANTED_FIELDS = ('Appointment_Date_Time', 'Appointment_Date_and_Time_Request')
ADDRESS = re.compile(r'(?P<street>.+?),\s*(?P<city>[A-Za-z .\'-]{2,60}),?\s+(?P<state>[A-Za-z]{2})[,\s]+'
                     r'(?P<zip>\d{5})(?:-\d{4})?(?:,?\s*(?:USA|US|United States))?\s*')
ONLY_ZIP = re.compile(r'(?:ZIP:?\s*)?(\d{5}(?:-\d{4})?)', re.IGNORECASE)   # the website writes 'ZIP 20001'
# Words in the name of a service in Square, by Zoho module: which one is chosen when the panel opens.
SERVICE_WORDS = {
    'Deals': 'fingerprint', 'FINGERPRINT_SERVICES': 'fingerprint', 'Notary_Services': 'notary services',
    'Apostille_Services': 'apostille services', 'Embassy_Legalization': 'embassy',
    'Translation_Services': 'translation',
    'I_9_Verification': 'i-9', 'Triple_Seal_Apostilles': 'triple seal',
}


@dataclass
class Values:
    service: str = ''
    kind: str = 'office'
    office: str = ''
    team: str = ''                 # '' = anyone
    minutes: int = 0
    slot: str = ''                 # '2026-12-29T15:00:00Z|<team member>'
    picked: str = ''               # move page: the time that was chosen before the list was loaded again
    custom: bool = False           # another time, typed
    date: str = ''
    time: str = ''
    custom_team: str = ''
    street: str = ''
    unit: str = ''
    city: str = ''
    state: str = ''
    zip: str = ''
    link: str = ''
    client_note: str = ''
    staff_note: str = ''
    name: str = ''
    email: str = ''
    phone: str = ''
    tell: bool = True
    again: bool = False
    accept: str = ''               # 'busy' or 'closed': the manager agreed to it
    accept_for: str = ''           # the time and person they agreed to
    customer: str = ''
    problems: dict = field(default_factory=dict)

    @property
    def recipient(self) -> Recipient:
        return drafts.normalise(RecipientInput(self.name, self.email, self.phone))

    @property
    def address(self) -> dict:
        """In Square's names."""
        return {name: value for name, value in (
            ('address_line_1', self.street), ('address_line_2', self.unit), ('locality', self.city),
            ('administrative_district_level_1', self.state), ('postal_code', self.zip)) if value}

    def when(self, zone: str) -> tuple[datetime, str] | None:
        """(start, person) of the chosen or the typed time."""
        if self.custom:
            day, clock = _date(self.date), _time(self.time)
            return (times.at(day, clock, zone), self.custom_team) if day and clock and self.custom_team else None
        moment, _, person = self.slot.partition('|')
        start = _moment(moment)
        return (start, person) if start and person else None


def agreed(values: Values, zone: str) -> str:
    """The verdict the manager took, only for the very time, length and person it was about."""
    return values.accept if values.accept and values.accept_for == what(values, zone) else ''


def what(values: Values, zone: str) -> str:
    chosen = values.when(zone)
    return f'{chosen[0].timestamp():.0f}|{chosen[1]}|{values.minutes}' if chosen else ''


def as_typed(values: Values, zone: str) -> None:
    """A chosen time that is not free any more is not in the list: show it in the fields of 'Another time'."""
    chosen = values.when(zone)
    if chosen and not values.custom:
        there = words.local(chosen[0], zone)
        values.custom, values.custom_team = True, chosen[1]
        values.date, values.time = f'{there:%Y-%m-%d}', f'{there:%H:%M}'


def _date(text: str) -> date | None:
    try:
        return parse_date(text)
    except ValueError:
        return None


def _time(text: str) -> time | None:
    try:
        return parse_time(text)
    except ValueError:
        return None


def moment_of(slot: str) -> datetime | None:
    return _moment(slot.partition('|')[0])


def _moment(text: str) -> datetime | None:
    try:
        moment = parse_datetime(text)
    except ValueError:
        return None
    return moment if moment and moment.tzinfo else None


# --- Where the values come from ---------------------------------------------------------------------------

def from_source(source: SourceRecord, services, offices) -> Values:
    values = Values(kind=default_kind(source), office=offices[0].id if offices else '', name=source.name,
                    email=source.email, phone=phone_text(source.phone))
    chosen = default_service(source, services, values.kind)
    if chosen is not None:
        values.service, values.minutes = chosen.id, chosen.minutes
    for name, value in split_address(_address(source)).items():
        setattr(values, name, value)
    values.client_note = messages.instructions(values.kind, chosen.name if chosen else '')
    values.tell = bool(source.email)
    return values


def default_kind(source: SourceRecord) -> str:
    raw = source.raw
    said = ' '.join(str(raw.get(name) or '') for name in ('Appointment_Type', 'Service_Requesting')).lower()
    if 'online' in said or 'remote' in said or re.search(r'\bron\b', said):
        return 'online'
    if 'mobile' in said:
        return 'mobile'
    return 'office'


def default_service(source: SourceRecord, services, kind: str):
    word = SERVICE_WORDS.get(source.module, '')
    if source.module == 'Notary_Services' and kind == 'online':
        word = 'remote online'
    return next((item for item in services if word and word in item.name.lower()), None)


def _address(source: SourceRecord) -> str:
    raw = source.raw
    if source.module == 'Contacts':
        region = f'{raw.get("Mailing_State") or ""} {raw.get("Mailing_Zip") or ""}'.strip()
        return ', '.join(str(part) for part in (raw.get('Mailing_Street'), raw.get('Mailing_City'), region) if part)
    return next((clean_text(raw.get(name)) for name in ADDRESS_FIELDS if raw.get(name)), '')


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


def wanted(source: SourceRecord) -> datetime | None:
    """The time the client asked for, when the record has it and it did not pass."""
    moments = (_moment(str(source.raw.get(name) or '')) for name in WANTED_FIELDS)
    return next((moment for moment in moments if moment and moment > timezone.now()), None)


def from_post(data) -> Values:
    def text(name: str, limit: int = 200) -> str:
        return short_text(data.get(name, ''), limit)

    minutes = text('minutes', 4)
    return Values(
        service=text('service', 64), kind=text('kind', 8), office=text('office', 64), team=text('team', 64),
        minutes=int(minutes) if minutes.isascii() and minutes.isdigit() else 0, slot=text('slot', 120),
        picked=text('picked', 120),
        custom=data.get('custom') == '1', date=text('date', 10), time=text('time', 8),
        custom_team=text('custom_team', 64), street=text('street'), unit=text('unit', 60), city=text('city', 80),
        state=text('state', 20).upper(), zip=text('zip', 10), link=text('link', 500),
        client_note=clean_text(data.get('client_note', ''), multiline=True)[:NOTE_MAX],
        staff_note=clean_text(data.get('staff_note', ''), multiline=True)[:NOTE_MAX], name=text('name', 300),
        email=text('email', 254), phone=text('phone', 40), tell=data.get('tell') == '1', again=data.get('again') == '1',
        accept=text('accept', 8) if text('accept', 8) in messages.ACCEPT else '', accept_for=text('accept_for', 120),
        customer=text('customer', 191))


def from_appointment(row: Appointment) -> Values:
    """The move page."""
    return Values(service=row.service_id, kind=row.kind, office=row.location_id, team=row.team_id, minutes=row.minutes,
                  client_note=row.client_note, tell=bool(row.client_email), custom_team=row.team_id)


# --- Checks -----------------------------------------------------------------------------------------------

def check(values: Values, *, zone: str) -> dict[str, str]:
    """{place: text} of what is missing or wrong in the form itself. Square is asked later."""
    wrong = {}
    recipient = values.recipient
    if not values.service:
        wrong['service'] = ''
    if values.kind not in KINDS:
        wrong['kind'] = ''
    if not values.office:
        wrong['office'] = ''
    wrong |= check_time(values, zone=zone)
    if values.kind == 'mobile':
        for name, ok in (('street', values.street), ('city', values.city),
                         ('state', re.fullmatch(r'[A-Z]{2}', values.state)),
                         ('zip', re.fullmatch(r'\d{5}(-\d{4})?', values.zip))):
            if not ok:
                wrong[name] = ''
    if values.kind == 'online' and values.link and not is_link(values.link):
        wrong['link'] = ''
    if not recipient.name:
        wrong['name'] = ''
    if 'bad_email' in recipient.problems:
        wrong['email'] = ''
    elif values.tell and not recipient.email:
        wrong['email'] = messages.CODES['no_email'][1]
    if not recipient.phone_e164:
        wrong['phone'] = ''
    return {place: text or messages.PROBLEMS[place] for place, text in wrong.items()}


def check_time(values: Values, *, zone: str) -> dict[str, str]:
    wrong = {}
    if not 5 <= values.minutes <= 720:
        wrong['minutes'] = messages.PROBLEMS['minutes']
    chosen = values.when(zone)
    if chosen is None:
        place = 'custom' if values.custom else 'slot'
        wrong[place] = messages.PROBLEMS[place]
    elif not values.custom and values.team and chosen[1] != values.team:   # the person was changed after the time
        wrong['slot'] = messages.PROBLEMS['slot']
    return wrong


def is_link(text: str) -> bool:
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    return parts.scheme == 'https' and '.' in parts.netloc and ' ' not in text


# --- The review page ----------------------------------------------------------------------------------------

def sign(values: Values, *, record_id: str) -> str:
    data = asdict(values)
    data.pop('problems')
    return signing.dumps({'record': record_id, 'values': data}, salt=SALT, compress=True)


def unsign(text: str, *, record_id: str) -> tuple[Values | None, bool]:
    """(values, whether the page is too old to book from). None: not ours, or of another record."""
    old = False
    try:
        try:
            data = signing.loads(text, salt=SALT, max_age=REVIEW_MAX_S)
        except signing.SignatureExpired:   # still ours: what was typed is not lost
            old, data = True, signing.loads(text, salt=SALT)
    except signing.BadSignature:
        return None, False
    if data.get('record') != record_id:
        return None, False
    names = {item.name for item in fields(Values)}
    return Values(**{name: value for name, value in data['values'].items() if name in names}), old

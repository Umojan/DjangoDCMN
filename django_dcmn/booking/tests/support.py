"""Fixtures: the panel of the invoice tests with appointments switched on, and a time that is free in Square."""

import html
import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core import mail
from django.test import override_settings
from django.utils import timezone

from billing.tests.panel_support import CONTACT, EMAIL, MODULE, RECORD, PanelCase, form_of
from booking.models import Appointment
from crm.tests.support import seed_metadata

NY = ZoneInfo('America/New_York')
BOOKING_SETTINGS = {'BOOKINGS_ENABLED': 'on', 'BOOKINGS_TEST_ONLY': 'off', 'BOOKINGS_STAFF_EMAILS': '',
                    'EMAIL_CLIENT_FROM': 'DC Mobile Notary <hello@example.com>'}
booking_settings = override_settings(**BOOKING_SETTINGS)
PHONE = '+12025550123'


def workday(days: int = 3, hour: int = 10, minute: int = 0) -> datetime:
    """A time on a weekday, at least `days` from now."""
    day = timezone.localdate(timezone=NY) + timedelta(days=days)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime.combine(day, time(hour, minute), tzinfo=NY)


def z(moment: datetime) -> str:
    return moment.astimezone(ZoneInfo('UTC')).strftime('%Y-%m-%dT%H:%M:%SZ')


@booking_settings
class BookingCase(PanelCase):
    """An apostille lead of Jane Doe. Square knows her with an email and a phone."""

    def setUp(self):
        super().setUp()
        seed_metadata()   # PanelCase empties the cache
        self.profile = self.square.make_customer(given_name='Jane', family_name='Doe', email_address=EMAIL,
                                                 phone_number=PHONE, reference_id=CONTACT)
        self.start = workday()

    # --- The panel ------------------------------------------------------------------------------------

    def page(self, name: str = 'booking_panel', **query):
        return self.client.get(self.url(name=name, **query))

    def send(self, op: str, data: dict, *, follow: bool = True, **query):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url(name='booking_panel', **query), {'op': op, **data}, follow=follow)

    def values(self, page=None, **changes) -> dict:
        page = page or self.page()
        chosen = {'service': 'SVC_NOTARY', 'minutes': '60', 'slot': f'{z(self.start)}|TM_ANN'}
        return self.fields(page) | chosen | changes

    @staticmethod
    def fields(page) -> dict:
        """The form as a browser posts it; the helper of the invoices knows no textarea."""
        form = form_of(page) | {name: [html.unescape(text)] for name, text in re.findall(
            r'<textarea[^>]*name="(\w+)"[^>]*>(.*?)</textarea>', page.content.decode(), flags=re.S)}
        return {name: value for name, value in form.items() if name not in ('op', 'csrfmiddlewaretoken')}

    def review(self, page=None, **changes):
        return self.send('review', self.values(page, **changes))

    def confirm(self, review):
        self.assertEqual(review.status_code, 200, self.text(review))
        return self.send('book', {name: value for name, value in form_of(review, 'send').items()
                                  if name in ('payload', 'nonce')})

    def book(self, **changes) -> Appointment:
        page = self.confirm(self.review(**changes))
        self.assertEqual(page.status_code, 200)
        return Appointment.objects.latest('pk')

    # --- What came out --------------------------------------------------------------------------------

    @staticmethod
    def text(page) -> str:
        text = re.sub(r'<(style|script)[^>]*>.*?</\1>|<[^>]+>', ' ', page.content.decode(), flags=re.S)
        return html.unescape(re.sub(r'\s+', ' ', text))

    def booking(self, row: Appointment) -> dict:
        return self.square.store.load()['bookings'][row.square_booking_id]

    def bookings(self) -> list[dict]:
        return list(self.square.store.load()['bookings'].values())

    def mails(self, to: str) -> list:
        return [message for message in mail.outbox if message.to == [to]]

    @staticmethod
    def calendar(message) -> str:
        part = next(item for item in message.message().walk() if item.get_content_type() == 'text/calendar')
        return part.get_payload(decode=True).decode().replace('\r\n ', '')

    def zoho(self, module: str = MODULE, record_id: str = RECORD) -> dict:
        return self.crm.records[module][record_id]

    def notes(self) -> list[dict]:
        return self.crm.notes[(MODULE, RECORD)]

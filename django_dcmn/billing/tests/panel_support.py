"""Fixtures of the panel tests: a signed-in login, one Zoho record, and the forms of a page as a browser posts them."""

from html.parser import HTMLParser
from urllib.parse import urlencode

from django.core.cache import cache
from django.urls import reverse

from billing.models import Invoice, OrderAccount
from billing.square import fake
from billing.tests.support import BillingTestCase, make_price, make_user

CONTACT = '6686316000000900001'
RECORD = '6686316000033717001'
MODULE = 'Apostille_Services'
EMAIL = 'jane.doe@example.com'
LOOKUP = {'id': CONTACT, 'name': 'Jane Doe'}


class Forms(HTMLParser):
    """The fields of every form, with the `form` attribute, the checked and the selected ones."""

    VOID = {'input', 'br', 'hr', 'img', 'meta', 'link'}

    def __init__(self, html: str):
        super().__init__()
        self.forms: list[dict] = []
        self.buttons: list[dict] = []
        self._form: dict | None = None
        self._select: dict | None = None
        self._template = 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'template':
            self._template += 1
        if self._template:
            return
        if tag == 'form':
            self._form = {'id': attrs.get('id', ''), 'action': attrs.get('action', ''), 'fields': []}
            self.forms.append(self._form)
        elif tag == 'button':
            self.buttons.append(attrs)
        elif self._form is None or 'form' in attrs or 'disabled' in attrs:
            return
        elif tag == 'input' and attrs.get('name'):
            if attrs.get('type') in ('radio', 'checkbox'):
                if 'checked' in attrs:
                    self._form['fields'].append((attrs['name'], attrs.get('value', 'on')))
            else:
                self._form['fields'].append((attrs['name'], attrs.get('value', '')))
        elif tag == 'select' and attrs.get('name'):
            self._select = {'name': attrs['name'], 'value': None}
        elif tag == 'option' and self._select is not None:
            value = attrs.get('value')
            if self._select['value'] is None or 'selected' in attrs:
                self._select['value'] = value
                self._select['text'] = value is None
                self._open = 'selected' in attrs

    def handle_data(self, data):
        if self._select is not None and self._select.get('text') and self._select['value'] is None:
            self._select['value'] = data

    def handle_endtag(self, tag):
        if tag == 'template':
            self._template -= 1
        if self._template:
            return
        if tag == 'form':
            self._form = None
        elif tag == 'select' and self._select is not None:
            self._form['fields'].append((self._select['name'], self._select['value'] or ''))
            self._select = None


def form_of(response, form_id: str = 'form') -> dict[str, list[str]]:
    """{name: [values]} of one form of the page, without its buttons."""
    for form in Forms(response.content.decode()).forms:
        if form['id'] == form_id:
            data: dict[str, list[str]] = {}
            for name, value in form['fields']:
                data.setdefault(name, []).append(value)
            return data
    raise AssertionError(f'no form {form_id!r} on the page')


class PanelCase(BillingTestCase):
    role = 'agent'

    def setUp(self):
        super().setUp()
        cache.clear()
        self.warm_zoho_token()
        self.square = fake.reset()
        self.user = make_user(self.role, username='AB')
        self.client.force_login(self.user)
        self.price = make_price(code='dc', name='DC apostille', suggest_for=MODULE)
        self.record()

    def record(self, module: str = MODULE, record_id: str = RECORD, **fields):
        if module == MODULE:
            fields = {'Name': 'Apostille Jane', 'Client_Name': 'Jane Doe', 'Client_Email': EMAIL,
                      'Phone_Number': '(202) 555-0123', 'Client_Contact': LOOKUP} | fields
        return self.crm.add(module, **{'id': record_id, **fields})

    def contact(self, **fields):
        return self.record('Contacts', CONTACT, **{'Full_Name': 'Jane Doe', 'Email': EMAIL, 'Phone': '2025550123',
                                                   **fields})

    def login(self, role: str | None, **fields):
        user = make_user(role, **fields)
        self.client.force_login(user)
        return user

    def account(self, module: str = MODULE, record_id: str = RECORD) -> OrderAccount:
        return OrderAccount.objects.get(module=module, record_id=record_id)

    # --- Requests --------------------------------------------------------------------------------

    def url(self, module: str = MODULE, record_id: str = RECORD, name: str = 'billing_panel', **query) -> str:
        return f'{reverse(name)}?{urlencode({"module": module, "id": record_id} | query)}'

    def open(self, **query):
        return self.client.get(self.url(**query))

    def post(self, op: str, data=None, *, follow: bool = True, **query):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url(**query), {'op': op, **(data or {})}, follow=follow)

    def fill(self, page=None, **changes) -> dict[str, list[str]]:
        """The form of screen 1 with the payment plan chosen and `changes` on top."""
        data = form_of(page or self.open()) | {'plan': ['full']}
        for name, value in changes.items():
            data[name.replace('decide_', 'decide:')] = value if isinstance(value, list) else [value]
        return data

    def review(self, page=None, *, query=None, **changes):
        return self.post('review', self.fill(page, **changes), **(query or {}))

    def send(self, page, *, query=None, **changes):
        data = form_of(page, 'send')
        data.pop('op')
        return self.post('send', data | {name: [value] for name, value in changes.items()}, **(query or {}))

    def sent(self, *, pay: bool = False, **changes) -> Invoice:
        """An invoice sent through the three screens; `pay` pays its first request."""
        delivery = changes.pop('delivery', 'link')
        self.send(self.review(**changes), delivery=delivery)
        invoice = Invoice.objects.filter(stage='published', source='dcmn').latest('pk')
        if pay:
            self.square.pay(invoice.square_invoice_id)
            from billing.sync import sync_invoice

            sync_invoice(invoice.square_invoice_id, reason='test')
            invoice.refresh_from_db()
        return invoice

    def hand_made(self, *, email: str = EMAIL, cents: int = 24900, **fields) -> str:
        """An invoice made in Square for this client; its Square id."""
        customer = self.square.make_customer(given_name='Jane', family_name='Doe', email_address=email)
        return self.square.make_manual(customer, lines=(('Apostille by hand', 1, cents),), **fields)

    # --- Assertions ------------------------------------------------------------------------------

    def assert_says(self, response, text: str, status: int | None = None):
        if status is not None:
            self.assertEqual(response.status_code, status)
        self.assertContains(response, text, status_code=response.status_code, html=False)

    def assert_safe(self, response):
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response['Referrer-Policy'], 'same-origin')
        self.assertEqual(response['X-Frame-Options'], 'DENY')
        self.assertEqual(response['X-Robots-Tag'], 'noindex')

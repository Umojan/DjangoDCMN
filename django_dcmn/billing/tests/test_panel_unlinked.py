"""The page "Unlinked Square invoices" (DESIGN §1.13)."""

import datetime as dt
import time
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from billing.models import Invoice, InvoiceAction
from billing.panel import unlinked
from billing.security import AUTH_AT
from billing.tests.panel_support import EMAIL, MODULE, RECORD, PanelCase
from billing.tests.support import make_manual, make_published

LINK = f'https://crm.zoho.com/crm/org1/tab/CustomModule1/{RECORD}'


class UnlinkedTests(PanelCase):
    role = 'manager'

    def setUp(self):
        super().setUp()
        self.page_url = reverse('billing_panel_unlinked')
        self.open()

    def manual(self, number: str = '000031', *, email: str = EMAIL, **fields) -> Invoice:
        customer = self.square.make_customer(given_name='Jane', family_name='Doe', email_address=email)
        square_id = self.square.make_manual(customer, lines=(('By hand', 1, 24900),))
        return make_manual(**{'square_invoice_id': square_id, 'invoice_number': number, 'total_cents': 24900,
                                    'square_status': 'UNPAID', 'is_open': True, **fields})

    def page(self, **query):
        return self.client.get(self.page_url, query)

    def do(self, op: str, invoice: Invoice, **data):
        with self.captureOnCommitCallbacks(execute=False):
            return self.client.post(self.page_url, {'op': op, 'invoice': str(invoice.public_id), **data}, follow=True)

    def names(self, **query) -> list[str]:
        return [row['name'] for row in self.page(**query).context['rows']]

    # --- The list --------------------------------------------------------------------------------

    def test_row(self):
        self.manual(line_names=['Apostille', 'Shipping'], square_created_at=timezone.now())
        page = self.page()
        for text in ('1 to look at', '#000031', '$249.00', 'Apostille, Shipping', 'Show client', 'Not an order',
                     'Paste a Zoho record link'):
            self.assert_says(page, text)
        self.assert_safe(page)
        self.assertNotContains(page, EMAIL)

    def test_empty(self):
        self.assert_says(self.page(), 'Nothing to link.')

    def test_open_first_then_paid_of_180_days(self):
        now = timezone.now()
        self.manual('000001', square_status='PAID', is_open=False, paid_net_cents=24900, square_created_at=now)
        self.manual('000002', square_created_at=now - dt.timedelta(days=400))
        self.manual('000003', square_status='PAID', is_open=False, paid_net_cents=24900,
                    square_created_at=now - dt.timedelta(days=200))
        self.manual('000004', square_status='CANCELED', is_open=False)
        self.assertEqual(self.names(), ['#000002', '#000001'])

    def test_ours_linked_and_other_environment_are_not_here(self):
        self.manual('000005', environment='sandbox')
        self.manual('000006', account=self.account())
        make_published(self.account())
        self.assertEqual(self.names(), [])

    def test_pages(self):
        with patch.object(unlinked, 'PAGE_SIZE', 2):
            for number in ('1', '2', '3'):
                self.manual(f'00000{number}')
            self.assertEqual((len(self.names()), len(self.names(page=2))), (2, 1))
            self.assert_says(self.page(), 'Page 1 of 2')

    def test_candidates(self):
        self.record(record_id='6686316000000300001', Name='Bob', Client_Name='Bob', Phone_Number='',
                    Client_Email='bob@example.com', Client_Contact={'id': '6686316000000900002', 'name': 'Bob'})
        self.open(record_id='6686316000000300001')
        self.manual(email_hash=self.account().email_hash)
        rows = self.page().context['rows']
        self.assertEqual([item['value'] for item in rows[0]['candidates']], [f'{MODULE}:{RECORD}'])
        self.manual('000032')
        self.assertEqual([row['candidates'] for row in self.page().context['rows'] if row['name'] == '#000032'], [[]])

    # --- Actions ---------------------------------------------------------------------------------

    def test_show_client_stores_nothing(self):
        invoice = self.manual()
        before = Invoice.objects.filter(pk=invoice.pk).values().get()
        self.assert_says(self.do('show', invoice), f'Jane Doe · {EMAIL}', 200)
        self.assertEqual(Invoice.objects.filter(pk=invoice.pk).values().get(), before)

    def test_show_client_when_square_is_down_or_the_invoice_is_gone(self):
        invoice = self.manual()
        for _ in range(3):
            self.square.fail_next('get_invoice', '500')
        self.assert_says(self.do('show', invoice), 'Square is not answering. Try again.', 200)
        gone = self.manual('000032', square_invoice_id='inv:gone')
        self.assert_says(self.do('show', gone), 'This invoice was deleted in Square.', 200)

    def test_attach_and_undo(self):
        for data in ({'record': f'{MODULE}:{RECORD}'}, {'link': LINK}):
            with self.subTest(data=data), patch('billing.sources.parse_zoho_url', return_value=(MODULE, RECORD)):
                invoice = self.manual(str(len(data)) + '00041')
                page = self.do('attach', invoice, **data)
                invoice.refresh_from_db()
                self.assertEqual(invoice.account, self.account())
                self.assert_says(page, 'Done lately')
                self.assert_says(page, f'On Apostille Services …{RECORD[-6:]}')
                self.do('undo', invoice)
                invoice.refresh_from_db()
                self.assertIsNone(invoice.account)
                self.assertEqual(set(invoice.actions.values_list('kind', flat=True)) & {'attached', 'detached'},
                                 {'attached', 'detached'})

    def test_not_an_order_and_undo(self):
        invoice = self.manual()
        self.assert_says(self.do('not_order', invoice), 'Not an order')
        invoice.refresh_from_db()
        self.assertTrue(invoice.not_an_order)
        self.assertEqual(self.names(), [])
        self.do('not_order', invoice)   # twice: nothing more happens
        self.do('undo', invoice)
        self.assertEqual(self.names(), ['#000031'])
        self.assertEqual([action.data['decision'] for action in
                          InvoiceAction.objects.filter(invoice=invoice, kind='decided').order_by('pk')],
                         ['not_an_order', 'undone'])

    def test_refusals(self):
        invoice = self.manual()
        for data, status, text in (
                ({'link': 'https://example.com/x'}, 400, 'Paste the address of a Zoho record.'),
                ({'record': 'Leads:1'}, 403, ''),
                ({'record': f'{MODULE}:6686316000000999999'}, 404, '')):
            with self.subTest(data=data):
                answer = self.do('attach', invoice, **data)
                self.assertEqual(answer.status_code, status)
                self.assert_says(answer, '#000031')
        invoice.refresh_from_db()
        self.assertIsNone(invoice.account)

    def test_canceled_meanwhile(self):
        invoice = self.manual()
        with patch('billing.rules.may_attach', return_value=False):
            answer = self.do('attach', invoice, record=f'{MODULE}:{RECORD}')
        self.assertEqual(answer.status_code, 409)

    def test_old_login(self):
        invoice = self.manual()
        session = self.client.session
        session[AUTH_AT] = int(time.time()) - 13 * 3600
        session.save()
        self.assert_says(self.do('not_order', invoice), 'Sign in again', 403)
        invoice.refresh_from_db()
        self.assertFalse(invoice.not_an_order)

    def test_bad_requests(self):
        invoice = self.manual()
        self.assertEqual(self.do('destroy', invoice).status_code, 400)
        for value in ('', 'x', '7a1d1a36-0000-4000-8000-000000000000'):
            self.assertEqual(self.client.post(self.page_url, {'op': 'show', 'invoice': value}).status_code, 400)
        ours = make_published(self.account())
        self.assertEqual(self.do('show', ours).status_code, 400)

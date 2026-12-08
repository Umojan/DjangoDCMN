"""The demo page of the fake staging (DESIGN §9.6)."""

from django.test import override_settings
from django.urls import reverse

from billing.demo import DemoCrm
from billing.models import Invoice
from billing.tests.panel_support import MODULE, PanelCase

DEMO = override_settings(BILLING_DEMO_CRM=True, SQUARE_FAKE_ALLOWED=True)


class DemoPageTests(PanelCase):
    def setUp(self):
        super().setUp()
        self.page_url = reverse('billing_panel_demo')

    def test_not_there_outside_the_fake_staging(self):
        for settings in ({'BILLING_DEMO_CRM': False}, {'SQUARE_FAKE_ALLOWED': False}, {'BILLING_DEMO_CRM': 'on'}):
            with self.subTest(settings=settings), override_settings(**{'BILLING_DEMO_CRM': True, **settings}):
                for method in ('get', 'post'):
                    self.assertEqual(getattr(self.client, method)(self.page_url).status_code, 404)

    @DEMO
    def test_login_is_needed(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.page_url).status_code, 403)

    @DEMO
    def test_records(self):
        page = self.client.get(self.page_url)
        for text in ('ZZ TEST apostille', 'ZZ TEST FBI', 'Create Invoice', 'Make a hand-made invoice'):
            self.assert_says(page, text)
        self.assert_safe(page)

    @DEMO
    def test_pay_and_refund(self):
        record_id = next(record['id'] for module, record in DemoCrm().all_records() if module == MODULE)
        where = {'record_id': record_id}
        data = self.fill(self.open(**where))
        answer = self.post('review', data, **where)
        self.send(answer, query=where, delivery='link')
        invoice = Invoice.objects.get(stage='published')
        total = invoice.total_cents
        for op, money in (('pay', (total, 0)), ('refund', (total, total))):
            with self.captureOnCommitCallbacks(execute=True):
                page = self.client.post(self.page_url, {'op': op, 'invoice': str(invoice.public_id)}, follow=True)
            self.assertEqual(page.status_code, 200)
            invoice.refresh_from_db()
            self.assertEqual((invoice.paid_gross_cents, invoice.refunded_cents), money)

    @DEMO
    def test_hand_made(self):
        record_id = next(record['id'] for module, record in DemoCrm().all_records() if module == MODULE)
        for record in (f'{MODULE}:{record_id}', 'nothing'):
            self.assertEqual(self.client.post(self.page_url, {'op': 'manual', 'record': record}).status_code, 302)
        self.assert_says(self.open(record_id=record_id), 'Consultation by phone')

    @DEMO
    def test_bad_invoice(self):
        for value in ('', 'x', '7a1d1a36-0000-4000-8000-000000000000'):
            answer = self.client.post(self.page_url, {'op': 'pay', 'invoice': value})
            self.assertEqual(answer.status_code, 404)

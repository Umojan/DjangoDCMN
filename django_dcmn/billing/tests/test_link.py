"""The public link /billing/i/<token>/ (DESIGN §4.4)."""

import datetime as dt
from unittest import skipUnless
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import override_settings, tag
from django.urls import reverse
from django.utils import timezone

from billing import link, zoho_sync
from billing.models import Invoice, OrderAccount, new_link_token
from billing.tests.engine_support import MODULE, RECORD, EngineCase
from billing.tests.support import make_invoice, make_published


class LinkCase(EngineCase):
    def get(self, invoice, **headers):
        return self.client.get(reverse('billing_link', args=[invoice.link_token]), **headers)

    def assert_page(self, response, status=404):
        self.assertEqual(response.status_code, status)
        self.assertContains(response, 'not active', status_code=status)
        self.assertContains(response, 'DC Mobile Notary', status_code=status)
        self.assert_headers(response)

    def assert_headers(self, response):
        self.assertEqual((response['Cache-Control'], response['Referrer-Policy'], response['X-Robots-Tag']),
                         ('no-store', 'no-referrer', 'noindex'))


class LinkTests(LinkCase):
    def test_fresh_then_cached(self):
        invoice = self.sent()
        with self.square._world() as state:
            state['invoices'][invoice.square_invoice_id]['public_url'] = 'https://squareup.com/pay-invoice/new'
        self.square.calls.clear()
        for _ in range(3):
            response = self.get(invoice)
            self.assertEqual((response.status_code, response['Location']), (302, 'https://squareup.com/pay-invoice/new'))
            self.assert_headers(response)
        self.assertEqual(self.ops(), ['get_invoice'])
        invoice.refresh_from_db()
        self.assertEqual(invoice.public_url, 'https://squareup.com/pay-invoice/new')

    def test_square_down(self):
        invoice = self.sent()
        self.square.fail_next('get_invoice', 'timeout')
        self.assertEqual(self.get(invoice)['Location'], invoice.public_url)
        self.assertEqual(self.ops().count('get_invoice'), 3)   # one try

    def test_short_timeout(self):
        invoice = self.sent()
        with patch('billing.link.client') as client:
            client.return_value.get_invoice.return_value = None
            self.get(invoice)
        self.assertEqual(client.call_args.kwargs, {'tries': 1, 'timeout': (2, 4)})
        self.assertEqual(client.call_args.args, ('read',))

    def test_off(self):
        invoice = self.sent()
        self.square.calls.clear()
        with override_settings(INVOICES_ENABLED='off'):
            self.assertEqual(self.get(invoice)['Location'], invoice.public_url)
        self.assertEqual(self.ops(), [])

    def test_one_read_at_a_time(self):
        invoice = self.sent()
        self.square.calls.clear()
        cache.add(link.LOCK_KEY.format(invoice_id=invoice.pk), 1, 10)
        self.assertEqual(self.get(invoice)['Location'], invoice.public_url)
        self.assertEqual(self.ops(), [])

    def test_foreign_host(self):
        invoice = self.sent()
        for url in ('https://evil.example/', 'http://squareup.com/', 'javascript:alert(1)'):
            cache.clear()
            with self.square._world() as state:
                state['invoices'][invoice.square_invoice_id]['public_url'] = url
            self.assertEqual(self.get(invoice)['Location'], invoice.public_url)
        Invoice.objects.filter(pk=invoice.pk).update(public_url='https://evil.example/')
        cache.clear()
        self.assert_page(self.get(invoice))

    def test_closed(self):
        invoice = self.sent()
        self.square.pay(invoice.square_invoice_id)
        self.sync(invoice)
        self.assertEqual(self.get(invoice).status_code, 302)   # the Square page says that it is paid
        Invoice.objects.filter(pk=invoice.pk).update(closed_at=timezone.now() - dt.timedelta(days=31))
        self.assert_page(self.get(invoice))

    def test_not_active(self):
        for invoice in (make_invoice(), make_published(square_status='DRAFT'), make_published(square_status='DELETED'),
                        make_published(environment='production'), make_published(mode='dry_run')):
            self.assert_page(self.get(invoice))
        for token in ('x', 'a' * 64):
            self.assert_page(self.client.get(f'/billing/i/{token}/'))
        self.assertEqual(self.ops(), [])

    def test_text_that_is_no_token(self):
        """It never reaches the database: PostgreSQL refuses a NUL in text."""
        for token in ('%00', 'a%00b', 'a' * 33, 'a.b', '%C3%A9', 'a%0A'):
            with self.assertNumQueries(0):
                self.assert_page(self.client.get(f'/billing/i/{token}/'))

    @tag('postgres')
    @skipUnless(connection.vendor == 'postgresql', 'SQLite takes a NUL (TEST_POSTGRES_URL)')
    def test_nul_on_postgres(self):
        self.assert_page(self.client.get('/billing/i/%00/'))

    def test_rotation(self):
        """The admin action New link: the old one ends, Zoho gets the new one."""
        invoice = self.sent()
        self.get(invoice)
        old = invoice.link_token
        Invoice.objects.filter(pk=invoice.pk).update(link_token=new_link_token())
        with self.captureOnCommitCallbacks(execute=True):
            zoho_sync.mark_dirty([OrderAccount.objects.get(pk=invoice.account_id)])
        self.assert_page(self.client.get(f'/billing/i/{old}/'))
        invoice.refresh_from_db()
        self.assertEqual(self.get(invoice).status_code, 302)
        self.assertEqual(self.crm.records[MODULE][RECORD]['Square_Invoice_Link'], link.stable_url(invoice))

    def test_throttle(self):
        invoice = self.sent()
        with patch.object(link.LinkThrottle, 'rate', '2/min', create=True):
            statuses = [self.get(invoice).status_code for _ in range(3)]
        self.assertEqual(statuses, [302, 302, 429])

    def test_rate_of_the_settings(self):
        self.assertEqual(link.LinkThrottle().rate, '60/min')

    def test_get_only(self):
        self.assertEqual(self.client.post('/billing/i/x/').status_code, 405)

    def test_demo(self):
        invoice = self.sent()
        with override_settings(BILLING_DEMO_CRM=True):
            self.assertEqual(self.get(invoice)['Location'], link.DEMO_PATH)

    @override_settings(BASE_URL='https://api.example.test/')
    def test_stable_url(self):
        invoice = make_invoice()
        with self.assertNumQueries(0):
            self.assertEqual(link.stable_url(invoice), f'https://api.example.test/billing/i/{invoice.link_token}/')
        self.assertNoHttp()

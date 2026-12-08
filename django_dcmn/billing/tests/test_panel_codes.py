"""Every code of messages.CODES is reached by one screen (DESIGN §1.9)."""

import datetime as dt
import time
from unittest.mock import patch

from django.test import Client
from django.utils import timezone

from billing import flags, limits
from billing.errors import ConfirmRefused
from billing.messages import panel as messages
from billing.models import Invoice, InvoiceAction, PriceItem
from billing.security import AUTH_AT
from billing.tests.panel_support import CONTACT, EMAIL, MODULE, RECORD, PanelCase, form_of
from billing.tests.support import make_invoice, make_manual, make_published, make_user
from crm.testing import FakeResponse

OTHER = '6686316000033717002'


class CodeTests(PanelCase):
    def test_every_code_has_a_screen_test(self):
        tests = {name.removeprefix('test_code_') for name in dir(self) if name.startswith('test_code_')}
        self.assertEqual(set(messages.CODES) - tests, set())

    def says(self, response, code: str, *, status: int | None = None):
        default, text = messages.CODES[code]
        self.assert_says(response, text.split('{')[0].replace('"', '&quot;'), default if status is None else status)
        self.assert_safe(response)
        return response

    def refused(self, code: str, **data):
        """The send, refused with `code` by the engine."""
        page = self.review()
        with patch('billing.panel.views.send.confirm', side_effect=ConfirmRefused(code, data)):
            return self.send(page)

    # --- Before the page -------------------------------------------------------------------------

    def test_code_off(self):
        with self.settings(INVOICES_ENABLED=''):
            self.says(self.open(), 'off')
            self.says(self.client.get('/billing/panel/unlinked/'), 'off')
            self.says(self.client.get(self.url(name='billing_panel_state')), 'off')

    def test_code_sign_in(self):
        self.says(Client().get(self.url()), 'sign_in')

    def test_code_not_in_group(self):
        self.login(None)
        self.says(self.open(), 'not_in_group')

    def test_code_module_not_allowed(self):
        with self.settings(INVOICES_SOURCES_ALLOWED='Deals'):
            self.says(self.open(), 'module_not_allowed')
        self.assertIn(self.open(module='Leads', record_id=RECORD).status_code, (403, 404))

    def test_code_test_only(self):
        with self.settings(INVOICES_TEST_ONLY='on'):
            self.says(self.open(), 'test_only')

    def test_code_not_found(self):
        for module in (MODULE, 'Contacts'):
            self.says(self.open(module=module, record_id='6686316000000999999'), 'not_found')
        self.says(self.client.get(self.url(name='billing_panel_state', scan='x')), 'not_found')

    def test_code_zoho_down(self):
        self.crm.fail[('GET', MODULE)] = [FakeResponse(503, {})] * 5
        self.says(self.open(), 'zoho_down')

    def test_code_other_client(self):
        self.contact()
        self.open(module='Contacts', record_id=CONTACT)
        self.record(Client_Contact={'id': '6686316000000900009', 'name': 'Other'}, Client_Email='other@example.com')
        self.says(self.open(contact=CONTACT), 'other_client')
        self.record()
        self.assertEqual(self.open(contact=CONTACT).status_code, 200)

    def test_code_clicks(self):
        with patch('billing.panel.views.PanelThrottle.allow_request', return_value=False):
            self.says(self.open(), 'clicks')

    def test_code_crash(self):
        with patch('billing.panel.views.screen_of', side_effect=RuntimeError('jane.doe@example.com')), \
                self.assertLogs('billing.panel.views', 'ERROR'):
            self.says(self.open(), 'crash')

    def test_code_bad_request(self):
        self.says(self.post('nonsense'), 'bad_request')
        self.says(self.post('send', {'nonce': 'short'}), 'bad_request')

    def test_code_managers_only(self):
        self.says(self.client.get('/billing/panel/unlinked/'), 'managers_only')

    # --- Square ----------------------------------------------------------------------------------

    def down(self, kind: str):
        for _ in range(3):
            self.square.fail_next('search_customers', kind)

    def test_code_square_down(self):
        self.down('500')
        page = self.says(self.open(), 'square_down')
        self.assertNotContains(page, messages.NO_INVOICES)
        answer = self.review(page)
        self.says(answer, 'square_down')
        self.assertEqual(Invoice.objects.get().fingerprint, '')
        self.says(self.refused_after_review('square_down'), 'square_down')

    def refused_after_review(self, code: str):
        self.post('start_over', form_of(self.open()))
        return self.refused(code)

    def test_code_square_auth(self):
        self.down('401')
        self.says(self.open(), 'square_auth')

    def test_code_not_configured(self):
        with self.settings(INVOICES_MODE='dry_run', SQUARE_ENVIRONMENT='sandbox'):
            self.record(Client_Name='ZZ TEST Jane')
            self.says(self.open(), 'not_configured')
        self.says(self.refused('not_configured'), 'not_configured')

    def test_code_location_bad(self):
        self.says(self.review(location='L_OLD'), 'location_bad')
        self.says(self.refused('location_bad'), 'location_bad')

    def test_code_scan_running(self):
        with patch('billing.tasks.scan.scan_client.delay'):
            page = self.open()
        self.says(self.review(page), 'scan_running')

    def test_code_new_scan(self):
        self.says(self.review(email='new@example.com'), 'new_scan')

    def test_code_scan_changed(self):
        page = self.review()
        self.open()
        make_published(self.account(), square_customer_id='cus_x')
        self.says(self.send(page), 'scan_changed')
        self.assertEqual(Invoice.objects.filter(stage='building').count(), 1)

    # --- The form --------------------------------------------------------------------------------

    def test_code_no_recipient(self):
        self.record(Client_Email='', Phone_Number='')
        self.says(self.review(), 'no_recipient')

    def test_code_over_limit(self):
        self.says(self.review(shipping_amount='1500.01'), 'over_limit')
        self.assertTrue(InvoiceAction.objects.filter(kind='reviewed', data__refused='over_limit').exists())
        page = self.review()
        control = flags.control()
        control.agent_max_total_cents = 10000
        control.save()
        self.says(self.send(page), 'over_limit')

    def test_code_due_past(self):
        yesterday = (timezone.localdate() - dt.timedelta(2)).isoformat()
        self.says(self.review(due_full=yesterday), 'due_past')
        page = self.review(due_full=(timezone.localdate() + dt.timedelta(3)).isoformat())
        Invoice.objects.update(due_full=yesterday)
        self.says(self.send(page), 'due_past')

    def test_code_need_decision(self):
        self.hand_made()
        self.says(self.review(), 'need_decision')

    def test_code_need_extra(self):
        self.sent()
        self.says(self.review(), 'need_extra')

    def test_code_need_customer(self):
        for name in ('Jane', 'Janet'):
            self.square.make_customer(given_name=name, email_address=EMAIL)
        self.says(self.review(), 'need_customer')

    def test_code_need_checked(self):
        for name in ('Jane', 'Janet'):
            self.square.make_customer(given_name=name, email_address=EMAIL)
        self.says(self.review(customer='new'), 'need_checked')

    def test_code_need_mail(self):
        customer = self.square.make_customer(given_name='Jane', email_address='office@example.com',
                                             phone_number='+12025550123')
        self.says(self.review(customer=customer), 'need_mail')

    def test_code_need_delivery(self):
        self.says(self.send(self.review(), delivery=''), 'need_delivery')

    def test_code_bad_link(self):
        self.contact()
        for link in ('https://example.com/crm/org1/tab/Contacts/6686316000000900001', 'hello'):
            self.says(self.client.get(self.url('Contacts', CONTACT, link=link)), 'bad_link')

    def test_code_price_changed(self):
        page = self.review()
        PriceItem.objects.filter(code='dc').update(amount_cents=20000, version=2)
        self.says(self.send(page), 'price_changed')

    # --- Drafts and sends ------------------------------------------------------------------------

    def test_code_stale_draft(self):
        page = self.open()
        self.review(page)
        self.says(self.review(page), 'stale_draft')   # a second window that was open before the first POST
        page = self.review()
        self.post('rescan', self.fill())
        self.says(self.send(page), 'stale_draft')

    def test_code_draft_gone(self):
        page = self.open()
        data = self.fill(page) | {'draft': ['7a1d1a36-0000-4000-8000-000000000000']}
        self.says(self.post('review', data), 'draft_gone')
        self.says(self.post('start_over', data), 'draft_gone')

    def test_code_in_flight(self):
        page = self.review()
        self.record(record_id=OTHER, Name='Second order')
        make_invoice(self.account(), stage='sending', owner=make_user('agent', username='CD'),
                     confirmed_by={'login': 'CD'})
        answer = self.send(page)
        self.assert_says(answer, 'CD is sending an invoice for this client now (INV-', 409)
        self.assert_says(answer, 'Open the result')
        self.assert_safe(answer)

    def test_code_rate(self):
        page = self.review()
        for _ in range(limits.SENDS_PER_ORDER_HOUR):
            limits.count_send(self.account())
        self.says(self.send(page), 'rate')

    def test_code_config_split(self):
        self.says(self.refused('config_split'), 'config_split')

    def test_code_paused(self):
        page = self.review()
        control = flags.control()
        control.paused, control.reason, control.changed_by = True, 'price check', make_user('owner')
        control.save()
        text = 'New invoices are paused by the owner. Reason: price check. Payment updates still work.'
        for answer in (self.open(), self.send(page)):
            self.assertContains(answer, text, count=1)
        self.assertNotContains(answer, '{role}')
        self.assertEqual(Invoice.objects.get().stage, 'building')

    def test_code_test_email(self):
        self.record(Client_Name='ZZ TEST Jane')
        with self.settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS='zz@example.com'):
            self.says(self.review(), 'test_email')
        page = self.review()
        with self.settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS='zz@example.com'):
            for delivery in ('email', 'link'):
                self.says(self.send(page, delivery=delivery), 'test_email')

    def test_code_test_name(self):
        self.record(Client_Name='ZZ TEST Jane')
        with self.settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=EMAIL):
            self.says(self.review(name='Real Client'), 'test_name')

    def test_code_test_profile(self):
        self.record(Client_Name='ZZ TEST Jane')
        customer = self.square.make_customer(given_name='Jane', email_address=EMAIL)
        with self.settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=EMAIL):
            self.says(self.review(customer=customer), 'test_profile')

    def test_code_reauth(self):
        page = self.review()
        session = self.client.session
        session[AUTH_AT] = int(time.time()) - 13 * 3600
        session.save()
        self.says(self.send(page), 'reauth')

    def test_nonce_used(self):
        page = self.review()
        self.send(page)
        again = self.send(page)
        self.assertEqual((again.status_code, Invoice.objects.count()), (200, 1))

    # --- Invoices --------------------------------------------------------------------------------

    def test_code_invoice_gone(self):
        for value in ('x', '7a1d1a36-0000-4000-8000-000000000000'):
            self.says(self.open(invoice=value), 'invoice_gone')

    def test_code_attach_refused(self):
        self.hand_made()
        self.open()
        row = Invoice.objects.get()
        with patch('billing.panel.views.rules.decide', side_effect=ConfirmRefused('attach_refused')):
            self.says(self.review(**{f'decide_{row.public_id}': 'same'}), 'attach_refused')

    def test_code_detach_refused(self):
        self.says(self.post('detach', {'invoice': self.sent().public_id}), 'detach_refused')

    def test_code_cancel_role(self):
        self.says(self.post('cancel', {'invoice': self.sent().public_id}), 'cancel_role')

    def test_code_cancel_refused(self):
        self.login('manager')
        self.open()
        self.says(self.post('cancel', {'invoice': make_manual(self.account()).public_id}), 'cancel_refused')

    def cancel_page(self):
        self.login('manager')
        self.invoice = self.sent()
        return form_of(self.post('cancel', {'invoice': self.invoice.public_id}), 'cancel')

    def test_code_cancel_changed(self):
        data = self.cancel_page()
        self.square.pay(self.invoice.square_invoice_id, 100)
        self.says(self.post('cancel', data | {'reason': ['wrong items']}), 'cancel_changed')

    def test_code_cancel_reason(self):
        self.says(self.post('cancel', self.cancel_page() | {'reason': [' x ']}), 'cancel_reason')

    def test_code_cancel_down(self):
        data = self.cancel_page()
        for _ in range(3):
            self.square.fail_next('get_invoice', '500')
        self.says(self.post('cancel', data | {'reason': ['wrong items']}), 'cancel_down')

    def test_code_cancel_denied(self):
        data = self.cancel_page()
        self.square.fail_next('cancel_invoice', '400:BAD_REQUEST')
        self.says(self.post('cancel', data | {'reason': ['wrong items']}), 'cancel_denied')

    def test_code_cancel_failed(self):
        data = self.cancel_page()
        self.square.fail_next('cancel_invoice', 'timeout')
        self.says(self.post('cancel', data | {'reason': ['wrong items']}), 'cancel_failed')

    def test_code_writes_off(self):
        data = self.cancel_page()
        with self.settings(INVOICES_MODE='dry_run'):
            self.says(self.post('cancel', data | {'reason': ['wrong items']}), 'writes_off')

    def test_offline_text_is_in_both_forms(self):
        self.assert_says(self.open(), messages.OFFLINE)
        self.assert_says(self.review(), messages.OFFLINE)

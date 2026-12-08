"""Ids of one record, client or login never reach another (DESIGN §1.3, §1.9, §10)."""

import re
import uuid

from django.test import Client
from django.urls import reverse

from billing.models import Invoice, InvoiceAction, OrderAccount
from billing.tests.panel_support import MODULE, RECORD, PanelCase, form_of
from billing.tests.support import make_account, make_invoice, make_manual, make_published, make_user

STRANGER = '6686316000000300001'


class ScopeCase(PanelCase):
    def setUp(self):
        super().setUp()
        self.record(record_id=STRANGER, Name='Apostille Bob', Client_Name='Bob Stone',
                    Client_Email='bob.stone@example.com', Phone_Number='(305) 555-0188',
                    Client_Contact={'id': '6686316000000900002', 'name': 'Bob Stone'})
        self.client.get(self.url(record_id=STRANGER))
        self.stranger = self.account(record_id=STRANGER)

    def here(self, name='billing_panel', **query):
        return self.client.get(self.url(name=name, **query))


class CrossRecordTests(ScopeCase):
    def test_draft_of_another_record(self):
        page = self.review()
        draft = Invoice.objects.get(stage='building', account__record_id=RECORD)
        for op in ('review', 'rescan', 'edit', 'send', 'start_over'):
            with self.subTest(op=op):
                data = form_of(page, 'send') if op in ('send', 'edit') else self.fill()
                answer = self.post(op, data | {'op': op, 'delivery': 'link'}, record_id=STRANGER)
                if op != 'edit':   # only opens the form of the record of the URL
                    self.assertGreaterEqual(answer.status_code, 400)
                self.assertNotContains(answer, 'Jane', status_code=answer.status_code)
        draft.refresh_from_db()
        self.assertEqual((draft.stage, draft.account.record_id), ('building', RECORD))
        self.assertEqual(Invoice.objects.filter(source='dcmn', stage='published').count(), 0)

    def test_draft_of_another_login(self):
        page = self.review()
        data = form_of(page, 'send')
        self.login('agent', username='CD')
        answer = self.client.get(self.url(review=Invoice.objects.get().public_id), follow=True)
        form_of(answer)   # the form of this login
        self.assertNotIn(str(Invoice.objects.get().public_id), answer.content.decode())
        self.assertGreaterEqual(self.post('send', data | {'delivery': 'link'}).status_code, 400)
        self.assertEqual(Invoice.objects.get().stage, 'building')

    def test_scan_of_another_record_or_login(self):
        scan_id = form_of(self.open())['scan'][0]
        self.assertEqual(self.here('billing_panel_state', scan=scan_id).status_code, 200)
        other = self.client.get(self.url(record_id=STRANGER, name='billing_panel_state', scan=scan_id))
        self.assertEqual((other.status_code, 'Jane' in other.content.decode()), (404, False))
        self.login('agent', username='CD')
        self.assertEqual(self.here('billing_panel_state', scan=scan_id).status_code, 404)

    def test_review_with_the_scan_of_another_record(self):
        scan_id = form_of(self.client.get(self.url(record_id=STRANGER)))['scan'][0]
        self.review(scan=scan_id)
        draft = Invoice.objects.get(stage='building')
        self.assertNotEqual(str(draft.scan_id), scan_id)

    def test_invoice_of_another_record(self):
        invoice = self.sent()
        for name in ('billing_panel', 'billing_panel_state'):
            answer = self.client.get(self.url(record_id=STRANGER, name=name, invoice=invoice.public_id))
            self.assertEqual(answer.status_code, 404)
            self.assertNotContains(answer, 'INV-', status_code=404)

    def test_actions_on_the_invoice_of_another_record(self):
        theirs = make_published(self.stranger, square_invoice_id='inv:theirs', total_cents=10000)
        manual = make_manual(self.stranger, total_cents=5000)
        self.login('manager')
        self.open()
        for op, invoice in (('cancel', theirs), ('copied', theirs), ('detach', manual), ('detach', theirs)):
            with self.subTest(op=op):
                answer = self.post(op, {'invoice': invoice.public_id, 'detach': str(invoice.public_id)
                                        if op == 'detach' else '', 'reason': 'wrong items'})
                self.assertEqual(answer.status_code, 404)
        for invoice in (theirs, manual):
            before = invoice.account_id, invoice.stage
            invoice.refresh_from_db()
            self.assertEqual((invoice.account_id, invoice.stage), before)
        self.assertFalse(InvoiceAction.objects.filter(kind__in=('canceled', 'detached')).exists())

    def test_decision_on_an_invoice_outside_the_scan(self):
        theirs = make_manual(self.stranger, total_cents=5000, square_invoice_id='inv:manual')
        loose = make_manual(None, total_cents=5000, square_invoice_id='inv:loose')
        for row in (theirs, loose):
            self.review(**{f'decide_{row.public_id}': 'same'})
            before = row.account_id
            row.refresh_from_db()
            self.assertEqual(row.account_id, before)

    def test_state_of_a_record_the_panel_never_opened(self):
        answer = self.client.get(self.url(record_id='6686316000000777777', name='billing_panel_state',
                                          scan=uuid.uuid4()))
        self.assertEqual(answer.status_code, 404)
        self.assertFalse(OrderAccount.objects.filter(record_id='6686316000000777777').exists())

    def test_other_environment(self):
        self.open()
        elsewhere = make_account(environment='sandbox', module=MODULE, record_id=RECORD)
        invoice = make_published(elsewhere, environment='sandbox', square_invoice_id='inv:sandbox')
        self.assertEqual(self.open(invoice=invoice.public_id).status_code, 404)

    def test_related_record_of_the_same_client_is_family(self):
        """The invoice of the Contact is opened from its orders only after it was moved to one (§1.2)."""
        self.record(record_id='6686316000000300002', Name='Second order')
        invoice = self.sent()
        self.assertEqual(self.client.get(self.url(record_id='6686316000000300002',
                                                  invoice=invoice.public_id)).status_code, 404)

    def test_agent_has_no_managers_pages(self):
        for method in ('get', 'post'):
            self.assertEqual(getattr(self.client, method)(reverse('billing_panel_unlinked')).status_code, 403)


class LeakTests(ScopeCase):
    def test_public_ids_only(self):
        invoice = self.sent()
        self.hand_made()
        self.square.pay(invoice.square_invoice_id)
        for page in (self.open(), self.open(invoice=invoice.public_id)):
            html = page.content.decode()
            for secret in (invoice.square_invoice_id, invoice.square_order_id, invoice.email_hash or '?' * 64,
                           invoice.send_nonce or '?' * 64):
                self.assertNotIn(f'"{secret}"', html)
            for value in re.findall(r'name="(?:invoice|draft|scan|detach)" value="([^"]*)"', html):
                if value:
                    uuid.UUID(value)

    def test_every_route_needs_a_login_and_a_group(self):
        urls = [self.url(), self.url(name='billing_panel_state', scan=uuid.uuid4()), reverse('billing_panel_unlinked')]
        nobody = Client()
        self.login(None)
        for url in urls:
            for method in ('get', 'post'):
                with self.subTest(url=url, method=method):
                    for client in (nobody, self.client):
                        answer = getattr(client, method)(url)
                        self.assertIn(answer.status_code, (401, 403, 405))
                        self.assertNotIn('Jane', answer.content.decode())
                        self.assert_safe(answer)

    def test_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        for url in (self.url(), reverse('billing_panel_unlinked')):
            self.assertEqual(client.post(url, {'op': 'send'}).status_code, 403)

    def test_client_text_is_escaped(self):
        nasty = '<script>alert(1)</script>'
        self.record(Name=nasty, Client_Name=nasty)
        for page in (self.open(), self.review()):
            self.assertNotContains(page, nasty)

    def test_link_of_a_dead_invoice(self):
        invoice = self.sent()
        self.assertContains(self.open(invoice=invoice.public_id), 'id="copy"')
        Invoice.objects.filter(pk=invoice.pk).update(square_status='DELETED', status='', is_open=False)
        page = self.open(invoice=invoice.public_id)
        self.assert_says(page, 'was deleted in Square')
        for text in ('id="copy"', 'Open the invoice'):
            self.assertNotContains(page, text)

    def test_two_tabs_of_two_clients(self):
        mine, theirs = self.open(), self.client.get(self.url(record_id=STRANGER))
        self.post('review', self.fill(mine))
        self.post('review', self.fill(theirs), record_id=STRANGER)
        self.assertEqual({(draft.account.record_id, draft.recipient_email) for draft in
                          Invoice.objects.filter(stage='building')},
                         {(RECORD, 'jane.doe@example.com'), (STRANGER, 'bob.stone@example.com')})

    def test_in_flight_invoice_of_a_stranger_is_not_shown(self):
        make_invoice(self.stranger, stage='sending', owner=make_user('agent', username='CD'))
        self.assertNotContains(self.open(), 'is sending')

"""The manager flow end to end (DESIGN §9.2): the real pages, the real job, FakeSquare, FakeCrm, signed webhooks.

Each step is checked where people see it: on the page, in Square and on the Zoho record.
"""

import json
import re
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from django.core import mail
from django.test import Client, override_settings
from django.urls import reverse

from billing import flags, pricing, send
from billing.models import Invoice, InvoiceAction, OrderAccount, SquareCustomerLink, SquareEvent
from billing.tasks import nightly_sweep, reconcile_invoices, tick
from billing.tests.engine_support import EngineFixtures
from billing.tests.panel_support import CONTACT, EMAIL, MODULE, RECORD, PanelCase, form_of
from billing.tests.test_gmail import CLAIMS, GOOGLE_CLIENT, STAFF
from crm.tests.support import seed_metadata
from quotes.models import GAQL_MODULE

NAME = 'ZZ TEST Jane Doe'
QUOTE = '6686316000033717050'
ORDER_2 = '6686316000033717002'
LOOK = {'id': CONTACT, 'name': NAME}


@override_settings(
    INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=EMAIL, BASE_URL='https://api.example.test',
    SQUARE_WEBHOOK_URL='https://api.example.test/api/square/webhook/', SQUARE_WEBHOOK_SIGNATURE_KEY='test-key')
class E2ECase(PanelCase):
    """Live and test only, as at steps F and J of §8.2: a ZZ TEST record, its email on the test list."""

    role = 'manager'
    deliver, later = EngineFixtures.deliver, EngineFixtures.later

    def setUp(self):
        super().setUp()
        seed_metadata()   # PanelCase empties the cache
        self.record(Client_Name=NAME, Client_Contact=LOOK)
        self.contact(Full_Name=NAME)

    def tearDown(self):
        """Whatever a test did: Zoho got Square_* fields and Notes only, and no rule could run."""
        for call in self.zoho_writes():
            row = call.json['data'][0]
            if call.method == 'PUT':
                self.assertEqual(call.json['trigger'], [])
                self.assertEqual([name for name in row if name != 'id' and not name.startswith('Square_')], [])
            else:
                self.assertTrue(call.url.endswith('/Notes'), call.url)
        super().tearDown()

    def hand_made(self, *, cents: int = 24900, **fields) -> str:
        """As PanelCase, for a Square profile that test only allows."""
        customer = self.square.make_customer(given_name='ZZ', family_name='TEST Jane', email_address=EMAIL)
        return self.square.make_manual(customer, lines=(('Apostille by hand', 1, cents),), **fields)

    # --- The flow ----------------------------------------------------------------------------------

    def result(self, review, *, query=None, **changes):
        """Send, and the page as it is when the job has run (the commit callbacks run after the POST)."""
        self.send(review, query=query, **changes)
        return self.open(**(query or {}), invoice=str(self.mine().public_id))

    def send_form(self, *, query=None, delivery: str = '', **changes):
        """The three screens of one manager; the result page."""
        review = self.review(self.open(**(query or {})), query=query, **changes)
        self.assertEqual(review.status_code, 200)
        return self.result(review, query=query, **({'delivery': delivery} if delivery else {}))

    def mine(self) -> Invoice:
        return Invoice.objects.filter(source='dcmn').latest('pk')

    def webhooks(self, **options) -> None:
        self.deliver(self.square.emit(**options))

    def job(self, task):
        with self.captureOnCommitCallbacks(execute=True):
            return task()

    def in_square(self, invoice: Invoice) -> dict:
        return self.square.store.load()['invoices'][invoice.square_invoice_id]

    def square_writes(self) -> list[str]:
        reads = ('get_', 'search_', 'list_', 'batch_', 'calculate_', 'token_')
        return [call.op for call in self.square.calls if not call.op.startswith(reads)]

    # --- Zoho ---------------------------------------------------------------------------------------

    def zoho(self, record_id: str = RECORD, module: str = MODULE) -> dict:
        return {name: value for name, value in self.crm.records[module][record_id].items()
                if name.startswith('Square_')}

    def assert_zoho(self, status, invoiced, paid, balance, *, due=None, record_id: str = RECORD, module: str = MODULE):
        zoho = self.zoho(record_id, module)
        self.assertEqual(
            [zoho.get(f'Square_{name}') for name in ('Invoice_Status', 'Invoiced_Total', 'Amount_Paid', 'Balance_Due',
                                                     'Next_Due')],
            [status, invoiced, paid, balance, due.isoformat() if due else None])

    def titles(self, record_id: str = RECORD, module: str = MODULE) -> list[str]:
        """The Notes without `DCMN · INV-… · `."""
        return [title.split(' · ', 2)[2] for title in self.crm.note_titles(module, record_id)]


class FullLifeTests(E2ECase):
    def test_full_life(self):
        """Zoho button, sign in, hand-made invoice, deposit by email, deposit, balance, refunds."""
        due = pricing.due_dates('deposit', today=pricing.business_today())
        by_hand = self.hand_made()

        # The Zoho button opens the panel; nobody is signed in.
        self.client.logout()
        answer = self.client.get(self.url())
        self.assert_says(answer, 'Sign in with your own DCMN login.', 403)
        self.assert_safe(answer)
        login_url = re.search(r'href="([^"]*login[^"]*)"', answer.content.decode())[1].replace('&amp;', '&')
        page = self.client.post(login_url, {'username': 'AB', 'password': 'test-only-password'}, follow=True)
        self.assertEqual((page.status_code, page.redirect_chain[-1][0]), (200, self.url()))

        # Prefilled from Zoho; the hand-made invoice is shown and has to be decided.
        data = form_of(page)
        self.assertEqual((data['name'], data['email'], data['title']), ([NAME], [EMAIL], ['Apostille Service']))
        for text in ('Please decide', 'Made by hand', 'Apostille by hand', '$249.00', 'TEST ONLY', NAME):
            self.assert_says(page, text)
        self.assertEqual(self.square_writes(), [])
        deposit = {'plan': 'deposit', 'gov_fee_amount': '850.00'}
        self.assert_says(self.review(page, **deposit), 'Decide about the invoices', 400)
        manual = Invoice.objects.get(square_invoice_id=by_hand)
        review = self.review(**deposit, **{f'decide_{manual.public_id}': 'not'})
        for text in ('$1,045.00', '$522.50', 'Send $522.50 deposit invoice', EMAIL):
            self.assert_says(review, text)
        self.assertEqual((self.square_writes(), self.zoho()), ([], {}))

        # Send: one invoice in Square, the result page, the Zoho record.
        result = self.result(review)
        invoice = self.mine()
        stable = f'https://api.example.test/billing/i/{invoice.link_token}/'
        for text in (f'Sent by Square to {EMAIL}', '$522.50', stable):
            self.assert_says(result, text)
        made = self.in_square(invoice)
        self.assertEqual((made['status'], made['delivery_method'], made['primary_recipient']['email_address']),
                         ('UNPAID', 'EMAIL', EMAIL))
        self.assertEqual([(row['request_type'], row['computed_amount_money']['amount'])
                          for row in made['payment_requests']], [('DEPOSIT', 52250), ('BALANCE', 52250)])
        self.assert_zoho('Unpaid', 1045.0, 0.0, 1045.0, due=due['due_deposit'])
        self.assertEqual(self.zoho()['Square_Invoice_Link'], stable)
        self.assertEqual(self.titles(), ['Sent'])
        self.assertIn(' · by AB', self.crm.notes[(MODULE, RECORD)][0]['Note_Content'])

        # Our own webhooks, late, twice and in the wrong order, change nothing.
        writes = len(self.zoho_writes())
        self.webhooks(order='reversed', duplicate=True)
        self.assertEqual(len(self.zoho_writes()), writes)

        self.square.pay(invoice.square_invoice_id)
        self.webhooks()
        self.assert_zoho('Deposit Paid', 1045.0, 522.5, 522.5, due=due['due_balance'])
        self.assertEqual(self.titles()[1:], ['Deposit Paid'])
        self.assert_says(self.open(), 'Deposit Paid')

        payment = self.square.pay(invoice.square_invoice_id)
        self.webhooks(order='reversed')
        self.assert_zoho('Paid in Full', 1045.0, 1045.0, 0.0)
        self.assertEqual(self.titles()[2:], ['Paid in Full'])

        refund = self.square.refund(payment, 10000, 'PENDING')
        self.webhooks()
        self.assert_zoho('Paid in Full', 1045.0, 1045.0, 0.0)
        self.assertIn('refund pending $100.00', self.zoho()['Square_Invoices'])
        self.square.finish_refund(refund)
        self.webhooks()
        self.assert_zoho('Partially Refunded', 1045.0, 945.0, 0.0)
        self.assertEqual(self.titles()[3:], ['Partially Refunded $100.00'])
        self.square.refund(payment, 42250)
        self.square.refund(next(row['id'] for row in self.square.store.load()['payments'].values()
                                if row['id'] != payment), 52250)
        self.webhooks(order='reversed', duplicate=True)
        self.assert_zoho('Refunded', 1045.0, 0.0, 0.0)
        self.assertEqual(self.titles()[-1], 'Refunded $1,045.00')
        self.assert_says(self.open(invoice=str(invoice.public_id)), 'is refunded')

        # The invoice somebody made by hand stays what it was, and counts nowhere.
        manual.refresh_from_db()
        self.assertEqual((manual.account_id, manual.square_status, manual.source), (None, 'UNPAID', 'square_manual'))
        self.assertEqual(Invoice.objects.filter(source='dcmn').count(), 1)
        self.assertEqual(len(self.square.store.load()['invoices']), 2)
        self.assertFalse(SquareEvent.objects.exclude(state__in=('done', 'ignored')).exists())
        self.assertEqual(mail.outbox, [])   # no alert


class DuplicateTests(E2ECase):
    def test_hand_made_invoice_of_this_order(self):
        """It is attached, so the next one is an extra charge with a reason; Zoho shows both."""
        by_hand = self.hand_made()
        self.open()
        manual = Invoice.objects.get(square_invoice_id=by_hand)
        choose = {f'decide_{manual.public_id}': 'same'}
        self.assert_says(self.review(**choose), 'Confirm that this is an extra charge.', 400)
        page = self.open()
        self.assert_says(page, 'An invoice is already open: #')
        self.assert_says(page, 'Sending another one is an extra charge.')
        self.assert_says(self.review(page, extra='on'), 'extra_reason', 400)
        self.assertEqual(self.square_writes(), [])
        self.send_form(delivery='link', extra='on', extra_reason='second certificate')

        invoice = self.mine()
        manual.refresh_from_db()
        self.assertEqual((manual.account, invoice.is_extra, invoice.extra_reason, invoice.extra_confirmed_against),
                         (invoice.account, True, 'second certificate', [str(manual.public_id)]))
        self.assert_zoho('Unpaid', 444.0, 0.0, 444.0, due=invoice.due_full)
        self.assertEqual(len(self.zoho()['Square_Invoices'].splitlines()), 2)
        self.assertEqual(sorted(self.titles()), ['Attached', 'Extra charge confirmed', 'Sent'])

        # The client pays the hand-made one: one webhook, the same record.
        self.square.pay(by_hand)
        self.webhooks()
        self.assert_zoho('Partially Paid', 444.0, 249.0, 195.0, due=invoice.due_full)

    def test_a_second_click_and_a_second_manager(self):
        review = self.review()
        nonce = form_of(review, 'send')['nonce']
        self.send(review, delivery='link')
        self.send(review, delivery='link')   # the browser sends the form again
        self.assertEqual(Invoice.objects.filter(source='dcmn').count(), 1)

        self.login('agent', username='CD')
        self.assert_says(self.review(), 'Confirm that this is an extra charge.', 400)
        self.assertEqual(len(self.square.store.load()['invoices']), 1)
        self.assertTrue(Invoice.objects.filter(send_nonce=nonce[0]).exists())

    def test_one_made_by_hand_after_the_review(self):
        """It comes between Review and Send: the job sees it and nothing is sent."""
        review = self.review()
        by_hand = self.hand_made()
        self.send(review, delivery='email')
        draft = self.mine()
        self.assertEqual((draft.stage, draft.return_code), ('building', 'scan_changed'))
        self.assertEqual(list(self.square.store.load()['invoices']), [by_hand])
        page = self.open()
        self.assert_says(page, 'Nothing was sent. A new or changed invoice was found for this client.')
        self.assert_says(page, 'Please decide')
        self.assertEqual(self.zoho(), {})


class QuoteAndContactTests(E2ECase):
    def setUp(self):
        super().setUp()
        self.record(GAQL_MODULE, QUOTE, Name='ZZ TEST quote', Quote_Reference='Q-000001', Client_Name=NAME,
                    Client_Email=EMAIL, Name_of_Client=LOOK)
        self.record(Client_Name=NAME, Client_Contact=LOOK, Quote_Request={'id': QUOTE, 'name': 'Q-000001'})

    def test_a_quote_sums_its_order(self):
        self.send_form(delivery='link')
        invoice = self.mine()
        for record_id, module in ((RECORD, MODULE), (QUOTE, GAQL_MODULE)):
            self.assert_zoho('Unpaid', 195.0, 0.0, 195.0, due=invoice.due_full, record_id=record_id, module=module)
        self.assertEqual((self.titles(), self.titles(QUOTE, GAQL_MODULE)), (['Sent'], []))

        # From the quote the same invoice is `This order`, so another one is an extra charge.
        quote = {'module': GAQL_MODULE, 'record_id': QUOTE}
        page = self.open(**quote)
        self.assert_says(page, 'An invoice is already open')
        self.square.pay(invoice.square_invoice_id)
        self.webhooks()
        self.assert_zoho('Paid in Full', 195.0, 195.0, 0.0, record_id=QUOTE, module=GAQL_MODULE)
        self.assert_says(self.open(**quote), 'This order already has a payment.')

    def test_invoice_without_an_order(self):
        """On the Contact; the order of the same client asks about it."""
        contact = {'module': 'Contacts', 'record_id': CONTACT}
        self.assert_says(self.open(**contact), 'orders=1')   # the list of orders is loaded by the page
        orders = self.client.get(self.url(name='billing_panel_state', orders=1, **contact))
        for text in ('No order: bill the client directly', 'Apostille Jane'):
            self.assert_says(orders, text)
        self.send_form(query=contact, delivery='link', line_item='', line_name='Consultation', line_quantity='1',
                       line_unit='80.00', line_note='', title='Notary Service')
        invoice = self.mine()
        self.assert_zoho('Unpaid', 80.0, 0.0, 80.0, due=invoice.due_full, record_id=CONTACT, module='Contacts')
        self.assertEqual(self.zoho(CONTACT, 'Contacts')['Square_Customer_ID'], invoice.square_customer_id)
        self.assertEqual((self.zoho(), self.titles(CONTACT, 'Contacts')), ({}, ['Sent']))

        page = self.open()
        self.assert_says(page, 'Please decide')
        self.review(page, **{f'decide_{invoice.public_id}': 'same'})
        invoice.refresh_from_db()
        self.assertEqual(invoice.account, OrderAccount.objects.get(record_id=RECORD))
        self.assert_zoho('Unpaid', 80.0, 0.0, 80.0, due=invoice.due_full)
        self.assertEqual(self.zoho(CONTACT, 'Contacts')['Square_Invoice_Status'], None)

    def test_one_square_profile_for_two_orders(self):
        self.send_form(delivery='link')
        self.record(record_id=ORDER_2, Client_Name=NAME, Client_Contact=LOOK)
        second = {'record_id': ORDER_2}
        self.assert_says(self.open(**second), 'Other orders of this client')
        self.send_form(query=second, delivery='email')
        self.assertEqual(len(self.square.store.load()['customers']), 1)
        self.assertEqual(SquareCustomerLink.objects.filter(is_primary=True, state='active').count(), 1)
        self.assert_zoho('Unpaid', 195.0, 0.0, 195.0, due=self.mine().due_full, record_id=ORDER_2)


class CancelTests(E2ECase):
    def cancel(self, invoice: Invoice, *, then: str = ''):
        page = self.post('cancel', {'invoice': invoice.public_id})
        self.assert_says(page, 'Square emails the client that it is canceled.')
        return self.post('cancel', form_of(page, 'cancel') | {'reason': ['wrong items']}
                         | ({'then': [then]} if then else {}))

    def test_cancel_and_corrected_invoice(self):
        self.send_form(delivery='email', plan='deposit')
        first = self.mine()
        self.square.pay(first.square_invoice_id)
        self.webhooks()
        self.assert_zoho('Deposit Paid', 195.0, 97.5, 97.5, due=first.due_balance)

        page = self.cancel(first, then='corrected')
        self.assertEqual(self.in_square(first)['status'], 'CANCELED')
        self.assert_says(page, 'This is a new draft with the same items.')
        self.assert_zoho('Canceled', 97.5, 97.5, 0.0)
        self.assertEqual(self.titles(), ['Sent', 'Deposit Paid', 'Canceled'])

        review = self.post('review', form_of(page) | {'gov_fee_amount': ['5.00']})
        self.result(review, delivery='email')
        second = self.mine()
        self.assertNotEqual((first.pk, first.link_token), (second.pk, second.link_token))
        self.assert_zoho('Unpaid', 297.5, 97.5, 200.0, due=second.due_deposit)
        self.assertEqual(self.zoho()['Square_Invoice_Link'],
                         f'https://api.example.test/billing/i/{second.link_token}/')

        # The kept deposit is refunded in Square: the return order is not an order of ours.
        payment = next(iter(self.square.store.load()['payments']))
        self.square.refund(payment, 9750)
        self.webhooks(order='reversed')
        self.assert_zoho('Unpaid', 297.5, 0.0, 200.0, due=second.due_deposit)
        first.refresh_from_db()
        self.assertEqual(first.status, 'Refunded')

    def test_an_agent_can_not_cancel(self):
        self.send_form(delivery='email')
        invoice = self.mine()
        self.login('agent', username='CD')
        self.assert_says(self.post('cancel', {'invoice': invoice.public_id}), 'A manager can cancel this.', 403)
        self.assertEqual(self.in_square(invoice)['status'], 'UNPAID')


class LinkTests(E2ECase):
    def test_link_delivery(self):
        result = self.send_form(delivery='link')
        invoice = self.mine()
        stable = f'https://api.example.test/billing/i/{invoice.link_token}/'
        for text in ('is ready', 'Copy link', stable):
            self.assert_says(result, text)
        self.assertEqual(self.in_square(invoice)['delivery_method'], 'SHARE_MANUALLY')
        self.assertIn('Square sent no email.', self.crm.notes[(MODULE, RECORD)][0]['Note_Content'])
        self.assertIn(stable, self.crm.notes[(MODULE, RECORD)][0]['Note_Content'])
        self.assertEqual(self.post('copied', {'invoice': invoice.public_id}).status_code, 204)
        self.assertTrue(InvoiceAction.objects.filter(kind='link_copied', actor__staff_user_id=self.user.pk).exists())

        client = Client()   # the client of the office: no session
        answer = client.get(urlsplit(stable).path)
        self.assertEqual((answer.status_code, answer['Location']), (302, invoice.public_url))
        self.assertEqual(client.get('/billing/i/unknown-token/').status_code, 404)


class MissedWebhookTests(E2ECase):
    def test_reconcile_and_sweep_heal(self):
        self.send_form(delivery='email', plan='deposit')
        invoice = self.mine()
        self.square.emit(drop={'invoice.created', 'invoice.published', 'invoice.updated'})
        payment = self.square.pay(invoice.square_invoice_id)
        self.square.emit()   # nobody receives them
        self.assert_zoho('Unpaid', 195.0, 0.0, 195.0, due=invoice.due_deposit)
        with self.later(minutes=31):
            self.job(reconcile_invoices)
        self.assert_zoho('Deposit Paid', 195.0, 97.5, 97.5, due=invoice.due_balance)
        self.assertEqual(self.titles(), ['Sent', 'Deposit Paid'])

        self.square.pay(invoice.square_invoice_id)
        self.square.refund(payment, 5000)
        self.square.emit()
        with self.later(days=2):
            self.job(nightly_sweep)
        self.assert_zoho('Partially Refunded', 195.0, 145.0, 0.0)

    def test_zoho_writes_wait_for_the_gate(self):
        self.send_form(delivery='email')
        invoice = self.mine()
        with override_settings(INVOICES_ZOHO_WRITEBACK='off'):
            self.square.pay(invoice.square_invoice_id)
            self.webhooks()
            self.assert_says(self.open(invoice=str(invoice.public_id)), 'Zoho copy is off')
        self.assert_zoho('Unpaid', 195.0, 0.0, 195.0, due=invoice.due_full)
        with self.later(minutes=11):
            self.job(tick)
        self.assert_zoho('Paid in Full', 195.0, 195.0, 0.0)
        self.assertEqual(self.titles(), ['Sent', 'Paid in Full'])

    def test_webhooks_wait_while_the_app_is_off(self):
        self.send_form(delivery='email')
        invoice = self.mine()
        self.square.pay(invoice.square_invoice_id)
        with override_settings(INVOICES_ENABLED='off'):
            self.webhooks()
            self.assert_says(self.open(), 'Square invoices are switched off.', 503)
        self.assertTrue(SquareEvent.objects.filter(state='new').exists())
        self.assert_zoho('Unpaid', 195.0, 0.0, 195.0, due=invoice.due_full)
        self.job(tick)
        self.assert_zoho('Paid in Full', 195.0, 195.0, 0.0)


class GateTests(E2ECase):
    def assert_nothing_written(self):
        self.assertEqual((self.square_writes(), self.zoho_writes()), ([], []))
        self.assertEqual(self.square.store.load()['invoices'], {})

    def test_a_real_client_in_test_mode(self):
        self.record(Client_Name='Jane Doe')
        for answer in (self.open(), self.post('review', {'plan': 'full'}), self.post('send', {'nonce': 'n' * 32})):
            self.assert_says(answer, 'Test mode: only records with a ZZ TEST client name can be invoiced.', 403)
        self.assertEqual(self.square.calls, [])
        self.assertFalse(Invoice.objects.exists())
        self.assert_nothing_written()

    def test_a_record_renamed_after_the_review(self):
        review = self.review()
        self.record(Client_Name='Jane Doe')
        self.assert_says(self.send(review, delivery='link'), 'Test mode', 403)
        self.assert_nothing_written()

    def test_an_email_that_is_not_on_the_test_list(self):
        page = self.review(email='somebody@example.net')
        self.assert_says(page, 'The email or phone changed, so we looked in Square again.', 400)
        self.assert_says(self.review(page), 'Test mode: this email is not on the test list.', 400)
        self.assert_nothing_written()

    @override_settings(INVOICES_MODE='dry_run')
    def test_dry_run_writes_nothing(self):
        self.hand_made()
        self.square.calls.clear()
        before = json.dumps(self.square.store.load(), sort_keys=True, default=str)
        page = self.open()
        self.assert_says(page, 'DRY RUN')
        manual = Invoice.objects.get(source='square_manual')   # the mirror is read, also in a dry run
        review = self.review(page, plan='deposit', **{f'decide_{manual.public_id}': 'not'})
        self.assert_says(review, 'Run the dry run (nothing is sent)')
        result = self.result(review, delivery='email')
        for text in ('Dry run: nothing was sent.', '$97.50 USD'):
            self.assert_says(result, text)
        self.assertNotContains(result, 'customer id')
        self.assertEqual(self.mine().stage, 'dry_run')
        for job in (tick, reconcile_invoices, nightly_sweep):
            self.job(job)
        self.assertEqual(json.dumps(self.square.store.load(), sort_keys=True, default=str), before)
        self.assertEqual((self.square_writes(), self.zoho_writes()), ([], []))
        self.assertEqual(OrderAccount.objects.get(record_id=RECORD).invoiced_cents, 0)

    def test_stop_switch(self):
        """Paused: nothing new, and what is open is still followed and can be canceled."""
        self.send_form(delivery='email')
        first = self.mine()
        self.record(record_id=ORDER_2, Client_Name=NAME, Client_Contact=LOOK)
        second = {'record_id': ORDER_2}
        review = self.review(self.open(**second), query=second)
        control = flags.control()
        control.paused, control.reason, control.changed_by = True, 'price check', self.login('owner', username='OW')
        control.save()
        self.client.force_login(self.user)

        text = 'New invoices are paused by the owner. Reason: price check. Payment updates still work.'
        self.assert_says(self.open(**second), text)
        self.assert_says(self.send(review, query=second, delivery='email'), text)
        self.assertEqual(len(self.square.store.load()['invoices']), 1)

        self.square.pay(first.square_invoice_id, 5000)
        self.webhooks()
        self.assert_zoho('Partially Paid', 195.0, 50.0, 145.0, due=first.due_full)
        page = self.post('cancel', {'invoice': first.public_id})
        self.post('cancel', form_of(page, 'cancel') | {'reason': ['wrong items']})
        self.assert_zoho('Canceled', 50.0, 50.0, 0.0)

    def test_stop_switch_between_send_and_the_job(self):
        review = self.review()
        real = send.process

        def paused_first(invoice_id):
            control = flags.control()
            control.paused = True
            control.save()
            return real(invoice_id)

        with patch('billing.send.process', paused_first):
            self.send(review, delivery='email')
        draft = self.mine()
        self.assertEqual((draft.stage, draft.return_code), ('building', 'paused'))
        self.assertEqual(self.square.store.load()['invoices'], {})
        self.assert_says(self.open(), 'Nothing was sent. New invoices were paused.')


@override_settings(**STAFF, INVOICES_GMAIL_ENABLED='on', CRM_GMAIL_ENABLED=True,
                   CRM_GMAIL_OAUTH_CLIENT_ID=GOOGLE_CLIENT)
class GmailTests(E2ECase):
    def sidebar(self, **data) -> dict:
        with patch('crm.gmail_auth.id_token.verify_oauth2_token', return_value=CLAIMS):
            answer = Client().post(
                reverse('billing_gmail_context'),
                json.dumps({'api_version': 'gm.v1', 'from': f'Jane <{EMAIL}>', 'to': ['office@dcmn.test'],
                            'reply_to': '', 'orders': True} | data),
                content_type='application/json', HTTP_AUTHORIZATION='Bearer header.claims.signature')
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()

    def query_of(self, url: str) -> dict:
        self.assertTrue(url.startswith('https://api.example.test/billing/panel/?'), url)
        query = dict(parse_qsl(urlsplit(url).query))
        return {'record_id' if name == 'id' else name: value for name, value in query.items()}

    def test_from_the_email_to_the_link(self):
        """The order in the sidebar, the same panel, the link preselected, and the status back in Zoho."""
        answer = self.sidebar()
        self.assertEqual([row['id'] for row in answer['contacts']], [CONTACT])
        query = self.query_of(next(row for row in answer['records'] if row['id'] == RECORD)['invoice_url'])
        self.assertEqual(query, {'module': MODULE, 'record_id': RECORD, 'from': 'gmail'})
        self.client.logout()
        self.assert_says(self.open(**query), 'Sign in with your own DCMN login.', 403)
        self.client.force_login(self.user)
        result = self.send_form(query=query)   # nothing chosen: from Gmail the link is preselected
        invoice = self.mine()
        self.assertEqual((invoice.delivery, invoice.square_status), ('link', 'UNPAID'))
        self.assert_says(result, 'Copy link')
        self.assert_zoho('Unpaid', 195.0, 0.0, 195.0, due=invoice.due_full)

    def test_from_the_contact(self):
        query = self.query_of(self.sidebar()['contacts'][0]['invoice_url'])
        self.assertEqual(query, {'module': 'Contacts', 'record_id': CONTACT, 'from': 'gmail'})
        page = self.client.get(self.url(name='billing_panel_state', orders=1, **query))
        target = re.search(r'href="([^"]*id=%s[^"]*)"' % RECORD, page.content.decode())[1].replace('&amp;', '&')
        self.assertIn('from=gmail', target)
        self.assert_says(self.client.get(target), 'Apostille Jane')

    def test_off(self):
        with override_settings(INVOICES_ENABLED='off'):
            answer = self.sidebar()
        self.assertEqual([row['id'] for row in answer['contacts']], [CONTACT])
        self.assertFalse(any(row.get('invoice_url') for row in (*answer['contacts'], *answer['records'])))


class LogTests(E2ECase):
    def test_no_client_data_in_logs_audit_or_mail(self):
        """The whole life of one invoice, with Square and Zoho failing on the way."""
        marker = 'zzmarker'
        email, phone = f'{marker}@example.com', '(202) 555-0177'
        name = f'ZZ TEST {marker.title()}'
        self.record(Client_Name=name, Client_Email=email, Phone_Number=phone, Client_Contact=None)
        with override_settings(INVOICES_TEST_EMAILS=email), self.assertLogs(level='INFO') as logs:
            self.square.fail_next('create_order', 'timeout', 'after')
            self.send_form(delivery='email', line_note=f'note {marker}')
            with self.later(minutes=1):
                self.job(tick)
            invoice = self.mine()
            self.assertEqual(invoice.square_status, 'UNPAID')
            self.square.pay(invoice.square_invoice_id)
            self.webhooks()
        text = '\n'.join(logs.output) + json.dumps(
            list(InvoiceAction.objects.values_list('data', 'actor')), default=str) + json.dumps(
            list(SquareEvent.objects.values_list('refs', flat=True))) + ''.join(
            message.subject + message.body for message in mail.outbox)
        for secret in (marker, '5550177', '555-0177', 'test-key'):
            self.assertNotIn(secret, text.lower())

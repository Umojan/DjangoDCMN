"""Result, Details, cancel and the dry run (DESIGN §1.7, §1.8)."""

from unittest.mock import patch

from django.core.cache import cache

from billing import flags, sync
from billing.messages.panel import CODES
from billing.models import Invoice, InvoiceAction
from billing.square.types import SquareTransient
from billing.tests.panel_support import RECORD, PanelCase, form_of
from billing.tests.support import make_invoice, make_manual, make_user
from quotes.models import GAQL_MODULE

QUOTE = '6686316000033719001'


class ResultTests(PanelCase):
    def result(self, invoice):
        return self.open(invoice=invoice.public_id)

    def in_flight(self, stage: str, *, mine: bool = True) -> Invoice:
        self.open()
        who = self.user if mine else make_user('agent', username='CD')
        return make_invoice(self.account(), stage=stage, owner=who, generation=1,
                            confirmed_by={'login': who.username, 'staff_user_id': who.pk})

    def test_link(self):
        invoice = self.sent(plan='deposit', delivery='link')
        page = self.result(invoice)
        for text in (f'Invoice #{invoice.invoice_number} is ready.', '$195.00', '$97.50', 'Copy link',
                     f'/billing/i/{invoice.link_token}/', 'Open in Zoho', 'Zoho: ', 'A manager can cancel this.',
                     'aria-current="step">Done'):
            self.assert_says(page, text)
        self.assertNotContains(page, 'Cancel invoice')

    def test_deposit_paid(self):
        page = self.result(self.sent(plan='deposit', pay=True))
        for text in ('Deposit Paid', 'class="chip paid">paid', 'width:50%'):
            self.assert_says(page, text)

    def test_paid_meanwhile(self):
        self.login('manager')
        page = self.result(self.sent(pay=True))
        self.assert_says(page, 'is paid in full')
        for text in ('Cancel invoice', 'id="copy"'):
            self.assertNotContains(page, text)

    def test_zoho_lines(self):
        invoice = self.sent()
        account = invoice.account
        for state, text in (('clean', 'Zoho: saved'), ('dirty', 'Zoho: will be saved shortly'),
                            ('blocked', 'Zoho: not saved yet (Vlad has been told)')):
            account.zoho_state = state
            account.save()
            self.assert_says(self.result(invoice), text)
        with self.settings(INVOICES_ZOHO_WRITEBACK='off'):
            self.assert_says(self.result(invoice), 'Zoho copy is off')

    def test_copy_is_audited(self):
        invoice = self.sent()
        self.assertEqual(self.post('copied', {'invoice': invoice.public_id}).status_code, 204)
        self.assertTrue(InvoiceAction.objects.filter(kind='link_copied', invoice=invoice).exists())

    def test_progress_of_the_sender(self):
        invoice = self.in_flight('sending')
        page = self.result(invoice)
        for text in ('Checking Square', 'Customer', 'Creating the invoice', 'Sending',
                     'Still working. It is safe to close this window.'):
            self.assert_says(page, text)
        poll = self.client.get(self.url(name='billing_panel_state', invoice=invoice.public_id))
        self.assertEqual(poll.json(), {'stage': 'sending', 'step': 0, 'done': False})

    def test_in_flight_sentences(self):
        for stage, text in (('queued', 'CD is sending this now (INV-'),
                            ('cleanup', 'Nothing was sent. We are removing'),
                            ('unknown', 'Square did not answer in time. We are checking. Do not create another')):
            with self.subTest(stage):
                invoice = self.in_flight(stage, mine=False)
                self.assert_says(self.result(invoice), text)
                self.assert_says(self.open(), text)
                invoice.delete()
                invoice.owner.delete()

    def test_unknown_reads_the_same_for_the_sender(self):
        self.assert_says(self.result(self.in_flight('unknown')), 'Do not create another invoice.')

    def test_returned_invoice_opens_screen_1(self):
        invoice = self.in_flight('sending')
        Invoice.objects.filter(pk=invoice.pk).update(stage='building', return_code='due_past')
        page = self.client.get(self.url(invoice=invoice.public_id), follow=True)
        self.assert_says(page, 'Nothing was sent. The due date has passed.')

    def test_result_of_a_child_order_on_the_quote(self):
        self.record(GAQL_MODULE, '6686316000033719001', Name='Quote Jane', Client_Name='Jane Doe')
        self.record(Quote_Request={'id': '6686316000033719001', 'name': 'Quote'})
        invoice = self.sent()
        page = self.open(module=GAQL_MODULE, record_id='6686316000033719001', invoice=invoice.public_id)
        self.assert_says(page, 'This invoice is on another order of this quote.')

    def test_details_of_another_order_through_the_scan(self):
        invoice = self.sent()
        other = '6686316000033717002'
        self.record(record_id=other, Name='Second order')
        page = self.open(record_id=other)
        scan_id = form_of(page)['scan'][0]
        details = self.open(record_id=other, invoice=invoice.public_id, scan=scan_id)
        self.assert_says(details, 'This invoice is on another order of this client.', 200)
        self.assertNotContains(details, 'Cancel invoice')


class DryRunTests(PanelCase):
    def test_dry_run(self):
        with self.settings(INVOICES_MODE='dry_run'):
            page = self.send(self.review(plan='deposit', shipping_amount='45'))
            self.assert_says(page, 'Dry run: nothing was sent.')
            for text in ('Payment requests 1 · due date', '$120.00 USD', '$240.00'):
                self.assert_says(page, text)
            self.assertNotContains(page, 'customer_id')
        invoice = Invoice.objects.get()
        self.assertEqual((invoice.stage, invoice.mode), ('dry_run', 'dry_run'))
        self.assertEqual(self.square.store.load()['invoices'], {})
        self.assertEqual(self.zoho_writes(), [])

    def test_not_configured_goes_on_in_a_dry_run(self):
        settings = {'INVOICES_MODE': 'dry_run', 'SQUARE_ENVIRONMENT': 'sandbox', 'INVOICES_TEST_ONLY': 'on'}
        self.record(Client_Name='ZZ TEST Jane')
        with self.settings(**settings):
            page = self.open()
            self.assert_says(page, 'Square is not connected yet. Existing invoices were not checked.')
            for word in ('DRY RUN', 'SANDBOX', 'TEST ONLY'):
                self.assert_says(page, word)
            page = self.review(page)
            self.assert_says(self.send(page, delivery='link'), 'Dry run: nothing was sent.')


class CancelTests(PanelCase):
    role = 'manager'

    def page(self, invoice):
        return self.post('cancel', {'invoice': invoice.public_id})

    def confirm(self, page, **changes):
        return self.post('cancel', form_of(page, 'cancel') | {'reason': ['wrong items']}
                         | {name: [value] for name, value in changes.items()})

    def test_cancel(self):
        invoice = self.sent(delivery='email')
        page = self.page(invoice)
        for text in ('Square emails the client that it is canceled.', 'Unpaid', '$195.00', 'Keep the invoice'):
            self.assert_says(page, text)
        page = self.confirm(page)
        invoice.refresh_from_db()
        self.assertEqual((invoice.square_status, invoice.cancel_reason), ('CANCELED', 'wrong items'))
        for text in ('is canceled', 'Reason: wrong items', 'New invoice on this record'):
            self.assert_says(page, text)

    def test_link_invoice_has_no_email_text(self):
        self.assertNotContains(self.page(self.sent()), 'Square emails the client')

    def test_deposit_is_kept(self):
        invoice = self.sent(plan='deposit', pay=True)
        page = self.page(invoice)
        self.assert_says(page, 'The deposit of $97.50 is kept. To refund it, use Square.')
        self.confirm(page)
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.paid_net_cents), ('Canceled', 9750))

    def test_corrected_invoice(self):
        invoice = self.sent(line_note='two originals', shipping_amount='45')
        page = self.confirm(self.page(invoice), then='corrected')
        self.assert_says(page, 'The invoice was canceled. This is a new draft with the same items.')
        data = form_of(page)
        self.assertEqual((data['line_note'], data['shipping_amount']), (['two originals'], ['45.00']))
        review = self.post('review', data)
        self.assert_says(review, 'Send $240.00 invoice')
        self.send(review)
        self.assertEqual(Invoice.objects.filter(stage='published').count(), 2)

    def test_cancel_ignores_test_only_and_the_module_list(self):
        """An incident: the flags were narrowed first. The money request is stopped anyway (§6.2)."""
        for flag in ({'INVOICES_TEST_ONLY': 'on'}, {'INVOICES_SOURCES_ALLOWED': 'Deals'}):
            with self.subTest(flag):
                invoice = self.sent()
                with self.settings(**flag):
                    closed = self.open()
                    self.assert_says(closed, f'#{invoice.invoice_number}, $195.00', 403)   # the way to it
                    self.assertNotContains(closed, 'Jane', status_code=403)
                    self.assert_says(self.open(invoice=invoice.public_id), 'Cancel invoice', 200)
                    page = self.page(invoice)
                    self.assertNotContains(page, 'make a corrected one')
                    self.assert_says(self.confirm(page, then='corrected'), 'is canceled')
                    for op in ('review', 'send', 'rescan', 'detach', 'copied'):   # everything else stays closed
                        self.assertEqual(self.post(op, {'invoice': invoice.public_id}).status_code, 403, op)
                    self.assertNotContains(self.open(), invoice.invoice_number, status_code=403)
                invoice.refresh_from_db()
                self.assertEqual(invoice.square_status, 'CANCELED')
        self.assertFalse(Invoice.objects.filter(stage='building').exists())

    def test_narrowed_flags_open_only_its_own_record(self):
        invoice = self.sent()
        other = '6686316000033717009'
        self.record(record_id=other, Client_Name='Somebody Else', Client_Email='else@example.com', Client_Contact=None)
        with self.settings(INVOICES_TEST_ONLY='on'):
            for query in ({'record_id': other, 'invoice': invoice.public_id}, {'invoice': 'x'}, {}):
                self.assertEqual(self.open(**query).status_code, 403, query)
            self.assertEqual(self.post('cancel', {'invoice': invoice.public_id}, record_id=other).status_code, 403)
            self.login('agent')
            self.assert_says(self.page(invoice), 'A manager can cancel this.', 403)
            self.login(None)
            self.assertEqual(self.open(invoice=invoice.public_id).status_code, 403)
        with self.settings(INVOICES_ENABLED='off'):
            self.assertEqual(self.open(invoice=invoice.public_id).status_code, 503)

    def test_payment_between_the_page_and_the_cancel(self):
        invoice = self.sent(plan='deposit')
        page = self.page(invoice)
        self.square.pay(invoice.square_invoice_id)
        answer = self.confirm(page)
        self.assert_says(answer, 'The invoice changed in Square. Nothing was canceled.', 409)
        self.assert_says(answer, 'The deposit of $97.50 is kept.')
        self.assertEqual(self.square.store.load()['invoices'][invoice.square_invoice_id]['status'], 'PARTIALLY_PAID')

    def test_paid_in_full_between(self):
        invoice = self.sent()
        page = self.page(invoice)
        self.square.pay(invoice.square_invoice_id)
        answer = self.confirm(page)
        self.assert_says(answer, 'Nothing was canceled.', 409)
        self.assert_says(answer, 'is paid in full')

    def test_cancel_that_square_lost(self):
        invoice = self.sent()
        page = self.page(invoice)
        self.square.fail_next('cancel_invoice', 'timeout', 'before')
        answer = self.confirm(page)
        self.assert_says(answer, 'Square did not confirm the cancel.')
        self.assertEqual(self.square.store.load()['invoices'][invoice.square_invoice_id]['status'], 'UNPAID')

    def test_cancel_whose_answer_was_lost(self):
        invoice = self.sent()
        page = self.page(invoice)
        self.square.fail_next('cancel_invoice', 'timeout', 'after')
        self.assert_says(self.confirm(page), 'is canceled')

    def test_cancel_that_a_gateway_answered(self):
        """A 5xx or 408 after Square did it: a cancel like any other, with the person, the reason and the new draft."""
        for fault in ('500', '504:GATEWAY_TIMEOUT', '408:REQUEST_TIMEOUT'):
            with self.subTest(fault):
                invoice = self.sent()
                page = self.page(invoice)
                self.square.fail_next('cancel_invoice', fault, 'after')
                self.assert_says(self.confirm(page, then='corrected'), 'This is a new draft with the same items.')
                invoice.refresh_from_db()
                self.assertEqual((invoice.square_status, invoice.cancel_reason), ('CANCELED', 'wrong items'))
                self.assertEqual(invoice.actions.filter(kind='canceled').get().actor, {
                    'kind': 'staff', 'staff_user_id': self.user.pk})
                self.assertEqual(invoice.steps.get(name='cancel').state, 'ok')

    def test_cancel_that_a_gateway_lost(self):
        invoice = self.sent()
        page = self.page(invoice)
        self.square.fail_next('cancel_invoice', '504:GATEWAY_TIMEOUT', 'before')
        self.assert_says(self.confirm(page), 'Square did not confirm the cancel.')
        self.assertEqual(invoice.steps.get(name='cancel').state, 'unknown')

    def lost_twice(self, invoice):
        """Square canceled, the answer and the read after it are lost. The page of the first press."""
        page = self.page(invoice)
        self.square.fail_next('cancel_invoice', '500', 'after')
        with patch('billing.send.sync.sync_invoice', side_effect=SquareTransient('CONNECT')):
            self.assert_says(self.confirm(page, then='corrected'), 'Square did not confirm the cancel.')
        return page

    def test_cancel_whose_answer_and_read_were_lost(self):
        """The second press finds the own cancel: a cancel like any other, also when the webhook came in between."""
        for webhook in (False, True):
            with self.subTest(webhook=webhook):
                invoice = self.sent()
                page = self.lost_twice(invoice)
                if webhook:
                    sync.sync_invoice(invoice.square_invoice_id, reason='event')
                self.assert_says(self.confirm(page, then='corrected'), 'This is a new draft with the same items.')
                invoice.refresh_from_db()
                self.assertEqual((invoice.square_status, invoice.cancel_reason), ('CANCELED', 'wrong items'))
                self.assertEqual(invoice.actions.filter(kind='canceled').count(), 1)
                self.assertEqual(invoice.steps.get(name='cancel').state, 'ok')
                self.assertEqual(self.confirm(page).status_code, 409)   # it is done now

    def test_canceled_in_square_is_not_our_cancel(self):
        invoice = self.sent()
        page = self.page(invoice)
        self.square.cancel_in_dashboard(invoice.square_invoice_id)
        self.confirm(page, then='corrected')
        invoice.refresh_from_db()
        self.assertEqual((invoice.square_status, invoice.cancel_reason), ('CANCELED', ''))
        self.assertFalse(invoice.actions.filter(kind='canceled').exists())
        self.assertFalse(Invoice.objects.filter(stage='building').exists())

    def test_why_a_cancel_failed(self):
        """Nothing changed in Square, so the page does not say that it did."""
        invoice = self.sent()
        for fault, code in (('429', 'cancel_down'), ('connection', 'cancel_down'), ('401', 'square_auth'),
                            ('400:BAD_REQUEST', 'cancel_denied'), ('404:NOT_FOUND', 'cancel_denied'),
                            ('409:VERSION_MISMATCH', 'cancel_changed'), ('504:GATEWAY_TIMEOUT', 'cancel_failed')):
            with self.subTest(fault):
                page = self.page(invoice)
                self.square.fail_next('cancel_invoice', fault)
                status, text = CODES[code]
                self.assert_says(self.confirm(page), text, status)
                cache.delete('billing:square:auth_failed')
                cache.delete('billing:square:circuit')
        invoice.refresh_from_db()
        self.assertEqual(invoice.square_status, 'UNPAID')

    def test_a_payment_after_a_lost_cancel(self):
        """The text is of this press, not of the lost one before."""
        invoice = self.sent(plan='deposit')
        page = self.page(invoice)
        self.square.fail_next('cancel_invoice', '500')
        self.assert_says(self.confirm(page), 'Square did not confirm the cancel.')
        self.square.pay(invoice.square_invoice_id)
        self.assert_says(self.confirm(page), 'The invoice changed in Square. Nothing was canceled.', 409)

    def quote_and_order(self) -> dict:
        self.record(GAQL_MODULE, QUOTE, Name='Quote Jane', Client_Name='Jane Doe')
        self.record(Quote_Request={'id': QUOTE, 'name': 'Quote'})
        return {'module': GAQL_MODULE, 'record_id': QUOTE}

    def test_corrected_invoice_from_the_page_of_the_quote(self):
        """The draft is on the order of the invoice, so that record opens."""
        query = self.quote_and_order()
        invoice = self.sent(shipping_amount='45')
        page = self.post('cancel', {'invoice': invoice.public_id}, **query)
        done = self.post('cancel', form_of(page, 'cancel') | {'reason': ['wrong items'], 'then': ['corrected']}, **query)
        self.assertEqual(done.request['QUERY_STRING'], f'module=Apostille_Services&id={RECORD}&corrected=1')
        self.assert_says(done, 'This is a new draft with the same items.', 200)
        self.assertEqual(form_of(done)['shipping_amount'], ['45.00'])
        self.assertEqual(Invoice.objects.get(stage='building').account.record_id, RECORD)

    def test_no_corrected_draft_on_a_closed_record(self):
        """The record of the invoice is closed: the cancel still works and no draft is made that nobody can open."""
        query = self.quote_and_order()
        invoice = self.sent()
        page = self.post('cancel', {'invoice': invoice.public_id}, **query)
        self.assert_says(page, 'make a corrected one')
        with self.settings(INVOICES_SOURCES_ALLOWED=GAQL_MODULE):
            self.assertNotContains(self.post('cancel', {'invoice': invoice.public_id}, **query), 'make a corrected one')
            done = self.post('cancel', form_of(page, 'cancel') | {'reason': ['wrong items'], 'then': ['corrected']},
                             **query)
        self.assert_says(done, 'is canceled', 200)
        self.assertFalse(Invoice.objects.filter(stage='building').exists())

    def test_no_word_of_a_new_draft_without_one(self):
        self.assertNotContains(self.open(corrected=1), 'This is a new draft')

    def test_the_draft_that_is_replaced_is_named(self):
        invoice = self.sent()
        self.assertNotContains(self.page(invoice), 'will be replaced')
        self.review(extra='on', extra_reason='long work', shipping_amount='33')
        self.assert_says(self.page(invoice), 'Your draft on this record ($228.00) will be replaced')
        other = make_user('manager')
        self.client.force_login(other)
        self.assertNotContains(self.page(invoice), 'will be replaced')

    def test_a_draft_after_the_cancel_shows_the_list_of_now(self):
        """The scan of the draft is older than the cancel."""
        invoice = self.sent()
        self.assert_says(self.review(), 'Confirm that this is an extra charge.', 400)
        self.confirm(self.page(invoice))
        page = self.open()
        self.assert_says(page, '<span class="chip canceled">Canceled</span>')
        self.assertNotContains(page, 'An invoice is already open')
        self.send(self.review(page), delivery='link')
        self.assertEqual(Invoice.objects.filter(stage='published', is_extra=False, is_open=True).count(), 1)

    def test_a_detach_is_no_cancel(self):
        """Narrowed flags open the record for Cancel only, also when `detach` hides behind op=cancel."""
        invoice = self.sent()
        attached = make_manual(invoice.account)
        with self.settings(INVOICES_TEST_ONLY='on'):
            answer = self.post('cancel', {'invoice': invoice.public_id, 'detach': attached.public_id, 'draft': ''})
        self.assertEqual(answer.status_code, 403)
        attached.refresh_from_db()
        self.assertEqual(attached.account, invoice.account)
        self.assertFalse(Invoice.objects.filter(stage='building').exists())

    def test_works_while_paused(self):
        invoice = self.sent()
        control = flags.control()
        control.paused = True
        control.save()
        self.confirm(self.page(invoice))
        invoice.refresh_from_db()
        self.assertEqual(invoice.square_status, 'CANCELED')

    def test_hand_made_is_never_canceled(self):
        self.open()
        invoice = make_manual(self.account())
        self.assert_says(self.page(invoice), 'This invoice can not be canceled here.', 409)

    def test_old_login(self):
        invoice = self.sent()
        session = self.client.session
        session['billing_auth_at'] = 0
        session.save()
        self.assert_says(self.page(invoice), 'Please sign in again to cancel. Nothing was canceled.', 403)

    def test_agent(self):
        invoice = self.sent()
        self.login('agent')
        self.assert_says(self.page(invoice), 'A manager can cancel this.', 403)
        self.assertTrue(InvoiceAction.objects.filter(kind='cancel_refused', invoice=invoice).exists())

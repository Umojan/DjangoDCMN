"""Confirm, the send job, returns, cleanup and cancel (DESIGN §1.8, §2.4, §2.5, §2.8)."""

import datetime as dt
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.test import override_settings

from billing import customers, flags, limits, rules, scan, send
from billing.errors import CancelChanged, ConfirmRefused
from billing.locations import CACHE_KEY
from billing.models import DiscountRule, Invoice, InvoiceAction, InvoiceStep, PriceItem
from billing.pricing import LineInput
from billing.square.client import client as square_client
from billing.square.types import SquareUnknown
from billing.tests.engine_support import CONTACT, EMAIL, NAME, PHONE, RECORD, RECORD_2, EngineCase
from billing.tests.support import make_price, make_published, make_user
from billing.types import CustomerChoice

SENT_WRITES = ['create_customer', 'create_order', 'create_invoice', 'publish_invoice']


class SuccessTests(EngineCase):
    def test_email_and_link(self):
        invoice = self.sent()
        self.assert_one_sent(invoice)
        self.assertEqual(self.writes(), SENT_WRITES)
        self.assertEqual(self.steps(invoice), {'order': 'ok', 'invoice': 'ok', 'publish': 'ok'})
        self.assertEqual((invoice.total_cents, invoice.balance_due_cents, invoice.invoice_number),
                         (10000, 10000, '000001'))
        self.assertTrue(invoice.public_url)
        self.assertIsNone(invoice.next_attempt_at)
        raw = self.in_square(invoice.square_invoice_id)
        self.assertEqual((raw['delivery_method'], raw['primary_recipient']['email_address']), ('EMAIL', EMAIL))
        zoho = self.crm.records['Apostille_Services'][RECORD]
        self.assertEqual((zoho['Square_Invoice_Status'], zoho['Square_Balance_Due']), ('Unpaid', 100.0))
        self.assertIn(f'DCMN · {invoice.ref} · Sent', self.crm.note_titles('Apostille_Services', RECORD))
        for put in self.puts('Apostille_Services'):
            self.assertEqual(put.json['trigger'], [])

        self.record(RECORD_2)
        link = self.sent(RECORD_2, delivery='link', choice=CustomerChoice(invoice.square_customer_id))
        raw = self.in_square(link.square_invoice_id)
        self.assertEqual(raw['delivery_method'], 'SHARE_MANUALLY')
        self.assertEqual(self.counts()[0], 1)

    def test_bodies(self):
        """The bodies of §2.8, key by key."""
        rule = DiscountRule.objects.create(
            code='follow', name='Follow-up 10%', kind='percent', percent_bp=1000, cap_cents=5000, roles=['agent'],
            approved=True, approved_on='2026-12-01', approval_note='x')
        price = make_price(amount_cents=12500, name='Apostille Service')
        invoice = self.sent(plan='deposit', discount_code=rule.code, lines=[
            LineInput(kind='service', quantity=2, price_item_id=price.pk, note='Two copies'),
            LineInput(kind='gov_fee', quantity=1, name='Government fee', unit_cents=2001)])
        calls = {call.op: call for call in self.square.calls}

        self.assertEqual(len({calls[op].json['idempotency_key'] for op in SENT_WRITES}), 4)
        body = calls['create_customer'].json
        self.assertEqual(body.pop('idempotency_key'), str(self._link_key()))
        self.assertEqual(body, {'given_name': 'ZZ', 'family_name': 'TEST Jane Doe', 'email_address': EMAIL,
                                'phone_number': PHONE, 'reference_id': CONTACT})

        body = calls['create_order'].json
        self.assertEqual(len(body['idempotency_key']), 36)
        self.assertEqual(body['order'], {
            'location_id': 'L_DC', 'customer_id': invoice.square_customer_id, 'state': 'OPEN',
            'reference_id': f'AP-{RECORD}',
            'metadata': {'dcmn_invoice': str(invoice.public_id), 'dcmn_generation': '1',
                         'zoho_module': 'Apostille_Services', 'zoho_record_id': RECORD, 'source': 'dcmn'},
            'line_items': [
                {'uid': 'l1', 'name': 'Apostille Service', 'quantity': '2', 'note': 'Two copies',
                 'base_price_money': {'amount': 12500, 'currency': 'USD'},
                 'applied_discounts': [{'discount_uid': 'd1'}]},
                {'uid': 'l2', 'name': 'Government fee', 'quantity': '1',
                 'base_price_money': {'amount': 2001, 'currency': 'USD'}}],
            'discounts': [{'uid': 'd1', 'name': 'Follow-up 10%', 'type': 'FIXED_AMOUNT', 'scope': 'LINE_ITEM',
                           'amount_money': {'amount': 2500, 'currency': 'USD'}}]})
        self.assertLess(len(body['order']['reference_id']), 40)

        body = calls['create_invoice'].json
        self.assertEqual(len(body['idempotency_key']), 36)
        # 25000 - 2500 + 2001 = 24501: the odd cent goes to the deposit.
        self.assertEqual(body['invoice'], {
            'location_id': 'L_DC', 'order_id': invoice.square_order_id,
            'primary_recipient': {'customer_id': invoice.square_customer_id}, 'delivery_method': 'EMAIL',
            'title': 'Apostille Service',
            'description': f'DC Mobile Notary · Order AP-…{RECORD[-7:]} · {invoice.ref}',
            'accepted_payment_methods': {'card': True, 'square_gift_card': False, 'bank_account': False,
                                         'buy_now_pay_later': False, 'cash_app_pay': False},
            'store_payment_method_enabled': False,
            'payment_requests': [
                {'request_type': 'DEPOSIT', 'due_date': invoice.due_deposit.isoformat(),
                 'fixed_amount_requested_money': {'amount': 12251, 'currency': 'USD'},
                 'automatic_payment_source': 'NONE'},
                {'request_type': 'BALANCE', 'due_date': invoice.due_balance.isoformat(), 'tipping_enabled': False,
                 'automatic_payment_source': 'NONE'}]})
        self.assertEqual([item['computed_cents'] for item in invoice.requests], [12251, 12250])

        self.assertEqual(calls['publish_invoice'].json['version'], 0)

    def _link_key(self):
        from billing.models import SquareCustomerLink

        return SquareCustomerLink.objects.get().created_key

    def test_no_transaction_is_open_during_http(self):
        """Each step commits its key before the call."""
        invoice = self.queued()
        real, seen = self.square.request, {}

        def request(op, *args, **options):
            if op in ('create_order', 'create_invoice', 'publish_invoice'):
                name = op.split('_')[1] if op != 'publish_invoice' else 'publish'
                step = InvoiceStep.objects.get(invoice=invoice, name=name)
                seen[op] = (step.state, step.attempts, bool(step.body_sha256), step.first_sent_at is not None)
            return real(op, *args, **options)

        with patch.object(self.square, 'request', request):
            self.process(invoice)
        self.assertEqual(set(seen.values()), {('sent', 1, True, True)})

    def test_url_comes_later(self):
        from billing.square import fake

        self.square = fake.reset(url_delay_s=30)
        invoice = self.queued()
        self.assertEqual(self.process(invoice), 'published')
        self.assertEqual((invoice.public_url, invoice.next_attempt_at is not None), ('', True))
        with self.later(seconds=40):
            self.assertEqual(self.process(invoice), 'published')
        self.assertTrue(invoice.public_url)
        self.assertIsNone(invoice.next_attempt_at)
        self.assertEqual(self.writes(), SENT_WRITES)

    def test_url_never_comes(self):
        from billing.square import fake

        self.square = fake.reset(url_delay_s=10 ** 6)
        invoice = self.queued()
        self.process(invoice)
        with self.later(minutes=31):
            self.process(invoice)
        self.assertIsNone(invoice.next_attempt_at)   # the reconcile job goes on
        self.assertEqual(invoice.stage, 'published')

    def test_published_and_the_read_fails(self):
        invoice = self.queued()
        self.square.fail_next('get_order', 'timeout')
        self.square.fail_next('get_order', 'timeout')
        self.square.fail_next('get_order', 'timeout')
        self.assertEqual(self.process(invoice), 'published')
        self.assertEqual((invoice.stage, invoice.square_status), ('published', ''))
        # The client can already pay it, so it is open for the next scan before it was read.
        other = self.record(RECORD_2)
        row = scan._rows(self.account(), scan.Recipient('', '', '', '', invoice.email_hash, '', ()), set(), {},
                         exclude=None)
        self.assertEqual([(item['money_class'], item['ref']) for item in row], [('open', invoice.ref)])
        self.assertTrue(other)
        with self.later(seconds=20):
            self.process(invoice)
        self.assert_one_sent(invoice)

    def test_dry_run_writes_nothing(self):
        with override_settings(INVOICES_MODE='dry_run'):
            draft = self.draft()
            invoice = self.confirm(draft, run=True, nonce='dry')
            self.assertEqual((invoice.stage, invoice.mode, invoice.generation), ('dry_run', 'dry_run', 0))
            bodies = send.preview_bodies(invoice)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.zoho_writes(), [])
        text = str(bodies)
        for value in (EMAIL, PHONE, 'Jane'):
            self.assertNotIn(value, text)
        self.assertEqual(bodies['order']['line_items'][0]['base_price_money']['amount'], 10000)
        self.assertEqual(bodies['invoice']['title'], 'Apostille Service')
        self.assertEqual(self.confirm(invoice, nonce='dry').pk, invoice.pk)   # double click

    def test_dry_run_without_a_token(self):
        with override_settings(INVOICES_MODE='dry_run', SQUARE_ENVIRONMENT='sandbox', INVOICES_TEST_ONLY='on'):
            from billing.tests import support

            account = support.make_account(environment='sandbox', record_id=RECORD)
            draft = self.draft(delivery='link')
            self.assertEqual(draft.account, account)
            view = scan.load(str(draft.scan_id), account=account, user=self.user)
            self.assertEqual(view.state, 'not_configured')
            self.assertEqual(self.confirm(draft).stage, 'dry_run')
            self.assertTrue(send.preview_bodies(draft))
        self.assertEqual(self.ops(), [])

    def test_no_secret_or_pii_in_logs(self):
        with self.assertLogs(level='DEBUG') as logs, override_settings(SQUARE_ACCESS_TOKEN='EAAA-marker-token'):
            self.square.fail_next('create_order', 'timeout', 'after')
            self.square.fail_next('create_invoice', '400:BAD_REQUEST')
            invoice = self.queued()
            self.process(invoice)
            with self.later(seconds=30):
                self.process(invoice)
                self.square.fail_next('cancel_order', 'timeout')
                self.process(invoice)
        text = '\n'.join(logs.output)
        for value in ('EAAA-marker-token', EMAIL, PHONE, '2025550123', 'Jane', 'detail of Square'):
            self.assertNotIn(value, text)


class ConfirmTests(EngineCase):
    def refused(self, draft, code, **options):
        with self.assertRaises(ConfirmRefused) as caught:
            self.confirm(draft, **options)
        self.assertEqual(caught.exception.code, code)
        draft.refresh_from_db()
        self.assertEqual((draft.stage, draft.generation), ('building', 0))
        self.assertEqual(self.writes(), [])
        return caught.exception.data

    def test_queued(self):
        draft = self.draft(extra='')
        invoice = self.confirm(draft, nonce='abc')
        self.assertEqual((invoice.stage, invoice.generation, invoice.send_nonce, invoice.mode),
                         ('queued', 1, 'abc', 'live'))
        self.assertEqual(invoice.window_ends_at - invoice.confirmed_at, dt.timedelta(minutes=30))
        self.assertEqual(invoice.confirmed_by['login'], self.user.username)
        self.assertEqual(invoice.gates, {'mode': 'live', 'environment': 'fake', 'test_only': False, 'is_test': True,
                                         'paid_hint': False, 'profiles': [], 'parties': []})
        self.assertEqual((invoice.location_id, invoice.timezone), ('L_DC', 'America/New_York'))
        self.assertEqual(self.actions(invoice), ['send_confirmed'])
        text = str(list(InvoiceAction.objects.values_list('data', flat=True)))
        for value in (EMAIL, PHONE, 'Jane'):
            self.assertNotIn(value, text)

    def test_nonce_used(self):
        first = self.confirm(self.draft(), nonce='once')
        self.assertEqual(self.confirm(first, nonce='once').pk, first.pk)
        self.assertEqual(Invoice.objects.filter(stage='queued').count(), 1)
        self.record(RECORD_2, contact='', Client_Email='other@example.com')
        other = self.draft(RECORD_2, email='other@example.com', phone='')
        self.refused(other, 'nonce_used', nonce='once')
        with self.assertRaises(ConfirmRefused):
            send.confirm(other, rev=other.revision, role='manager', actor={'kind': 'system'}, nonce='')

    def test_switches(self):
        draft = self.draft()
        with override_settings(INVOICES_ENABLED='off'):
            self.refused(draft, 'off')
        with override_settings(INVOICES_SOURCES_ALLOWED='Contacts'):
            self.refused(draft, 'module_not_allowed')
        self.control(paused=True, reason='check', changed_by=self.user)
        self.assertEqual(self.refused(draft, 'paused'), {'reason': 'check', 'by': self.user.username})
        self.control(paused=False)
        with patch.object(flags, 'worker_hash_matches', return_value=False):
            self.refused(draft, 'config_split')

    def test_test_only(self):
        draft = self.draft()
        with override_settings(INVOICES_TEST_ONLY='on'):
            self.refused(draft, 'test_email')
            draft.account.is_test = False
            self.refused(draft, 'test_only')

    @override_settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=EMAIL)
    def test_test_only_recipient(self):
        """Also by link: nothing of a real person is sent to Square."""
        for code, fields in (('test_name', {'name': 'Real Client'}), ('test_email', {'email': 'real@example.com'})):
            with self.subTest(code):
                self.refused(self.draft(delivery='link', **fields), code)
        with self.scratch():
            self.assert_one_sent(self.sent(delivery='link', phone='+13015550199'))
            (profile,) = self.world()['customers'].values()
            self.assertNotIn('phone_number', profile)   # it is not the phone of the ZZ TEST record
        with self.scratch():
            invoice = self.queued(delivery='link', email='', phone='+13015550199')
            self.process(invoice)
            self.assert_nothing_asks(invoice, 'test_only')
            self.assertEqual(self.writes(), [])
        invoice = self.sent(delivery='link')
        self.assertEqual(self.world()['customers'][invoice.square_customer_id]['phone_number'], PHONE)

    @override_settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=EMAIL)
    def test_test_only_recipient_is_checked_again(self):
        for fields in ({'recipient_name': 'Real Client'}, {'recipient_email': 'real@example.com'}):
            with self.scratch(), self.subTest(fields):
                invoice = self.queued(delivery='link')
                Invoice.objects.filter(pk=invoice.pk).update(**fields)
                self.process(invoice)
                self.assert_nothing_asks(invoice, 'test_only')
                self.assertEqual(self.writes(), [])

    def test_rev_stage_and_limits(self):
        draft = self.draft()
        self.refused(draft, 'stale_draft', rev=draft.revision - 1)
        with patch.object(limits, 'check_amounts', return_value='over_limit'):
            data = self.refused(draft, 'over_limit')
        self.assertEqual(data, {'limit_cents': 2500000})
        self.assertEqual(InvoiceAction.objects.filter(kind='step_failed', invoice=draft).count(), 1)
        with patch.object(limits, 'check_rates', return_value='rate'):
            self.refused(draft, 'rate')
        with self.later(days=8):
            cache.delete('x')
            with patch.object(scan, 'MAX_AGE_S', 10 ** 9):
                self.refused(draft, 'due_past')
        Invoice.objects.filter(pk=draft.pk).update(delivery='')
        self.refused(draft, 'need_delivery')
        Invoice.objects.filter(pk=draft.pk).update(delivery='link', recipient_email='', recipient_phone='123')
        with patch.object(scan, 'is_for', return_value=True):
            self.refused(draft, 'no_recipient')

    def test_agent_limit_is_the_one_of_the_row(self):
        draft = self.draft(cents=600000, role='manager')
        self.assertEqual(self.refused(draft, 'over_limit', role='agent'), {'limit_cents': 500000})

    def test_price_changed(self):
        price = make_price(amount_cents=19500)
        draft = self.draft(lines=[LineInput(kind='service', quantity=1, price_item_id=price.pk)])
        PriceItem.objects.filter(pk=price.pk).update(amount_cents=20000, version=2)
        self.refused(draft, 'price_changed')

    def test_location(self):
        for location_id in ('L_OLD', 'L_NONE'):
            self.refused(self.draft(location_id=location_id), 'location_bad')
        draft = self.draft(location_id='')
        self.assertEqual(self.confirm(draft).location_id, 'L_DC')

    def test_scan(self):
        draft = self.draft()
        stranger = make_user()
        Invoice.objects.filter(pk=draft.pk).update(owner=stranger)
        draft.refresh_from_db()
        self.refused(draft, 'scan_changed')   # the scan of another login
        Invoice.objects.filter(pk=draft.pk).update(owner=self.user)
        draft.refresh_from_db()

        key = scan.CACHE_KEY.format(scan_id=draft.scan_id)
        entry = cache.get(key)
        for change, code in (
                ({'started_at': entry['started_at'] - 601}, 'scan_changed'), ({'state': 'running'}, 'scan_changed'),
                ({'state': 'failed', 'code': 'square_down'}, 'square_down'),
                ({'state': 'failed', 'code': 'square_auth'}, 'square_auth'),
                ({'state': 'failed', 'code': 'zoho_down'}, 'square_down'),
                ({'state': 'not_configured'}, 'not_configured')):
            with self.subTest(change):
                cache.set(key, entry | change)
                self.refused(draft, code)
        cache.delete(key)
        self.refused(draft, 'scan_changed')

    def test_scan_of_another_recipient(self):
        draft = self.draft()
        Invoice.objects.filter(pk=draft.pk).update(recipient_email='typed@example.com')
        draft.refresh_from_db()
        self.refused(draft, 'scan_changed')

    def test_something_happened_after_the_review(self):
        draft = self.draft()
        make_published(draft.account)
        self.refused(draft, 'scan_changed')

    def test_need_decision_and_extra(self):
        customer = self.customer()
        self.hand_made(customer=customer)
        draft = self.draft(choice=CustomerChoice(customer))
        self.refused(draft, 'need_decision')
        mirror = Invoice.objects.get(source='square_manual')
        rules.decide(draft.account, {str(mirror.public_id): 'not'}, actor={'kind': 'staff'})
        Invoice.objects.filter(pk=draft.pk).update(fingerprint='')
        draft.refresh_from_db()
        self.assertEqual(self.confirm(draft).stage, 'queued')

    def test_extra(self):
        first = self.sent()
        choice = CustomerChoice(first.square_customer_id)
        self.refused_extra(choice)
        second = self.confirm(self.draft(choice=choice, extra='A second copy'), run=True)
        self.assertEqual((second.stage, second.is_extra), ('published', True))
        self.assertEqual(second.extra_confirmed_against, [str(first.public_id)])
        self.assertIn('extra_confirmed', self.actions(second))
        self.assertIn(f'DCMN · {second.ref} · Extra charge confirmed',
                      ' '.join(self.crm.note_titles('Apostille_Services', RECORD)))

    def refused_extra(self, choice):
        draft = self.draft(choice=choice)
        with self.assertRaises(ConfirmRefused) as caught:
            self.confirm(draft)
        self.assertEqual(caught.exception.code, 'need_extra')

    def test_payment_hint_needs_extra(self):
        self.crm.records['Apostille_Services'][RECORD]['Payment_Status'] = 'Fully Paid'
        self.refused(self.draft(), 'need_extra')
        invoice = self.confirm(self.draft(extra='Shipping of the second copy'), run=True)
        self.assert_one_sent(invoice)   # the hint was there at the review: no payment_seen

    def test_customer_choice(self):
        one = self.customer()
        self.refused(self.draft(choice=CustomerChoice('')), 'need_customer')
        self.refused(self.draft(choice=CustomerChoice('new')), 'need_checked')
        self.refused(self.draft(choice=CustomerChoice('cus_9999')), 'need_customer')
        self.square.edit_customer(one, email_address='else@example.com', reference_id=CONTACT)
        self.refused(self.draft(choice=CustomerChoice(one)), 'need_mail')
        self.assertEqual(self.confirm(self.draft(choice=CustomerChoice(one), delivery='link')).stage, 'queued')

    def test_in_flight(self):
        """The order and its quote, its Contact and a second manager; another order of the client is free."""
        first = self.queued()
        other = make_user('agent', username='CD')
        draft = self.draft(user=other)
        data = self.refused(draft, 'in_flight')
        self.assertEqual(data, {'ref': first.ref, 'login': self.user.username})
        self.crm.add('Contacts', id=CONTACT, Full_Name=NAME, Email=EMAIL, Phone=PHONE)
        self.refused(self.draft(CONTACT, module='Contacts', user=other), 'in_flight')
        self.record(RECORD_2)
        second = self.confirm(self.draft(RECORD_2, user=other), nonce='second')
        self.assertEqual(second.stage, 'queued')

    def test_in_flight_if_the_lock_fails(self):
        """billing_one_in_flight is the last guard."""
        draft = self.draft()
        other = self.draft(user=make_user())
        self.confirm(draft)
        view = scan.load(str(other.scan_id), account=other.account, user=other.owner)
        with patch.object(send, '_check_rules', return_value=view):
            self.refused(other, 'in_flight')

    def test_broker_down(self):
        draft = self.draft()
        with patch('billing.tasks.send.process_invoice.delay', side_effect=OSError), self.assertLogs(level='ERROR'):
            invoice = self.confirm(draft, run=True)
        self.assertEqual(invoice.stage, 'queued')   # the tick finds it


class PrecheckTests(EngineCase):
    """Each return code of §2.4: before the first write, and with a Square DRAFT."""

    def returned(self, code, change, *, draft_too=True, undo=lambda: None):
        invoice = self.queued()
        change()
        self.assertEqual(self.process(invoice), 'building')
        self.assert_nothing_asks(invoice, code)
        self.assertEqual(self.writes(), [])
        self.assertIn('returned', self.actions(invoice))
        undo()
        if not draft_too:
            return
        with self.scratch():
            invoice = self.queued(choice=self._choice())
            self.square.fail_next('publish_invoice', 'connection')
            self.process(invoice)
            self.assertEqual((invoice.stage, self.counts()[2]), ('sending', 1))
            change()
            with self.later(seconds=61):
                self.process(invoice)
                if flags.effective_mode() != 'live':
                    self.assertEqual((invoice.stage, invoice.return_code), ('cleanup', code))
                    self.assertEqual(self.counts()[2], 1)
                else:
                    self.assert_nothing_asks(invoice, code)

    def _choice(self):
        ids = list(self.world()['customers'])
        return CustomerChoice(ids[0]) if ids else None

    def test_mode_changed(self):
        for setting in ({'INVOICES_MODE': 'dry_run'}, {'INVOICES_TEST_ONLY': 'on'}):
            with self.scratch(), self.subTest(setting):
                changed = override_settings(**setting)
                self.returned('mode_changed', changed.enable, undo=changed.disable)
                changed.disable()

    def test_paused(self):
        self.returned('paused', lambda: self.control(paused=True), undo=lambda: self.control(paused=False))

    def test_paused_between_two_writes(self):
        """The stop switch is read before each write, also when the last check is fresh."""
        real = self.square.request
        for after, writes in (('create_customer', ['create_customer']),
                              ('create_order', ['create_customer', 'create_order', 'cancel_order']),
                              ('create_invoice', ['create_customer', 'create_order', 'create_invoice', 'delete_invoice',
                                                  'cancel_order'])):
            def request(op, *args, after=after, **options):
                answer = real(op, *args, **options)
                if op == after:
                    self.control(paused=True)
                return answer

            with self.scratch(), self.subTest(after):
                invoice = self.queued()
                with patch.object(self.square, 'request', request):
                    self.process(invoice)
                self.assert_nothing_asks(invoice, 'paused')
                self.assertEqual([op for op in writes if op != 'cancel_order'],
                                 [op for op in self.writes() if op not in ('update_order', 'cancel_order')])

    def test_paused_while_the_customer_is_resolved(self):
        """The stop switch is read again after the reads of the customer step, right before its own write."""
        for choice, op in ((lambda: None, 'create_customer'),
                           (lambda: CustomerChoice(self.customer(), add_phone=True), 'update_customer')):
            with self.scratch(), self.subTest(op):
                invoice = self.queued(choice=choice())
                real = customers._zoho_recipient

                def recipient(row, real=real):
                    self.control(paused=True)
                    return real(row)

                with patch.object(customers, '_zoho_recipient', recipient):
                    self.process(invoice)
                self.assert_nothing_asks(invoice, 'paused')
                self.assertEqual(self.writes(), [])

    def test_limits_lowered(self):
        self.returned('mode_changed', lambda: self.control(manager_max_total_cents=5000),
                      undo=lambda: self.control(manager_max_total_cents=10 ** 6))

    @override_settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=EMAIL)
    def test_test_only(self):
        record = self.crm.records['Apostille_Services'][RECORD]

        def rename(name='Jane Doe'):
            record['Client_Name'] = name

        self.returned('test_only', rename, undo=lambda: rename(NAME))

    @override_settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=EMAIL)
    def test_test_only_email(self):
        invoice = self.queued()
        with override_settings(INVOICES_TEST_EMAILS='x@example.com'):
            self.process(invoice)
        self.assert_nothing_asks(invoice, 'test_only')

    @override_settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=EMAIL)
    def test_test_only_profile(self):
        """A real client's profile is never billed in test only."""
        real = self.customer(name='Jane')
        invoice = self.queued(choice=CustomerChoice(real))
        self.process(invoice)
        self.assert_nothing_asks(invoice, 'test_only')
        self.square.edit_customer(real, given_name='ZZ TEST Jane')
        with self.scratch():
            self.assert_one_sent(self.sent(choice=CustomerChoice(real)))

    def test_source_changed(self):
        records = self.crm.records['Apostille_Services']
        record = dict(records[RECORD])

        def other_contact():
            records[RECORD]['Client_Contact'] = {'id': '6686316000000900002', 'name': 'x'}

        def back():
            records[RECORD] = dict(record)

        self.returned('source_changed', other_contact, undo=back)
        back()
        with self.scratch():
            invoice = self.queued()
            records.pop(RECORD)
            self.process(invoice)
            self.assert_nothing_asks(invoice, 'source_changed')
            back()

    def test_payment_seen(self):
        record = self.crm.records['Apostille_Services'][RECORD]
        self.returned('payment_seen', lambda: record.update(Payment_Status='Fully Paid'),
                      undo=lambda: record.update(Payment_Status=None))
        record.update(Payment_Status=None)

    def test_scan_changed(self):
        customer = self.customer()
        invoice = self.queued(choice=CustomerChoice(customer))
        self.hand_made(customer=customer, draft=True)   # also a DRAFT made by hand
        self.process(invoice)
        self.assert_nothing_asks_but_manual(invoice, 'scan_changed')

    def assert_nothing_asks_but_manual(self, invoice, code):
        self.assertEqual((invoice.stage, invoice.return_code), ('building', code))
        self.assertEqual(self.writes(), [])

    def test_scan_changed_by_a_new_profile(self):
        invoice = self.queued()
        self.customer()
        self.process(invoice)
        self.assert_nothing_asks_but_manual(invoice, 'scan_changed')

    def test_another_order_paid_meanwhile_changes_nothing(self):
        self.record(RECORD_2)
        other = self.sent(RECORD_2)
        invoice = self.queued(choice=CustomerChoice(other.square_customer_id))
        self.square.pay(other.square_invoice_id)
        self.process(invoice)
        self.assertEqual(invoice.stage, 'published')

    def test_the_open_invoice_of_this_order_is_paid(self):
        first = self.sent()
        invoice = self.queued(choice=CustomerChoice(first.square_customer_id), extra='A second copy')
        self.square.pay(first.square_invoice_id)
        self.process(invoice)
        self.assertEqual((invoice.stage, invoice.return_code), ('building', 'scan_changed'))

    def test_price_changed(self):
        price = make_price(amount_cents=19500)
        invoice = self.queued(lines=[LineInput(kind='service', quantity=1, price_item_id=price.pk)])
        PriceItem.objects.filter(pk=price.pk).update(approved=False)
        self.process(invoice)
        self.assert_nothing_asks(invoice, 'price_changed')

    def test_due_past_at_midnight(self):
        invoice = self.queued()
        Invoice.objects.filter(pk=invoice.pk).update(due_full=send._today('America/New_York') - dt.timedelta(days=1))
        self.process(invoice)
        self.assert_nothing_asks(invoice, 'due_past')

    def test_location_bad(self):
        invoice = self.queued()
        with self.square._world() as state:
            state['locations']['L_DC']['status'] = 'INACTIVE'
        cache.delete(CACHE_KEY.format(environment='fake'))
        self.process(invoice)
        self.assertEqual((invoice.stage, invoice.return_code), ('building', 'location_bad'))

    def test_zoho_down_waits(self):
        invoice = self.queued()
        with patch('billing.send.sources.gate', side_effect=self._down()):
            self.assertEqual(self.process(invoice), 'later')
        self.assertEqual((invoice.stage, invoice.lease_token, self.writes()), ('sending', '', []))
        with self.later(seconds=20):
            self.process(invoice)
        self.assert_one_sent(invoice)

    @staticmethod
    def _down():
        from crm.api_views import Refusal

        return Refusal(503, 'zoho_down', 'x')

    def test_precheck_is_repeated_before_publish(self):
        """The 60 s rule: a slow run looks again before the point of no return."""
        invoice = self.queued()
        with patch.object(send, 'RECHECK', dt.timedelta(0)), \
                patch('billing.send.precheck', side_effect=[None, None, 'paused']) as checked:
            self.process(invoice)
        self.assertEqual(checked.call_count, 3)
        self.assert_nothing_asks(invoice, 'paused')


class ChangedInSquareTests(EngineCase):
    """What Square has is not what was reviewed: our own draft is removed, never repaired."""

    def stuck_draft(self, **options):
        """A send that stopped before the publish, with its DRAFT in Square."""
        invoice = self.queued(**options)
        self.square.fail_next('publish_invoice', 'connection')
        self.process(invoice)
        self.assertEqual((invoice.stage, self.in_square(invoice.square_invoice_id)['status']), ('sending', 'DRAFT'))
        return invoice

    def again(self, invoice):
        with self.later(seconds=20):
            return self.process(invoice)

    def test_draft_edited(self):
        for change in ({'title': 'Other'}, {'lines': [('Other', 1, 10000)]}, {'delivery_method': 'SHARE_MANUALLY'}):
            with self.scratch(), self.subTest(change):
                invoice = self.stuck_draft()
                self.square.edit_draft(invoice.square_invoice_id, **change)
                self.again(invoice)
                self.assert_nothing_asks(invoice, 'draft_changed')
                self.assertEqual(self.ops().count('publish_invoice'), 1)   # the one that failed before

    def test_draft_deleted(self):
        invoice = self.stuck_draft()
        with self.square._world():
            self.square._delete_invoice(invoice.square_invoice_id, {}, {})
        self.again(invoice)
        self.assert_nothing_asks(invoice, 'draft_changed')

    def test_draft_published_in_the_dashboard(self):
        invoice = self.stuck_draft()
        self.square.publish_in_dashboard(invoice.square_invoice_id)
        self.again(invoice)
        self.assert_one_sent(invoice)

    def test_published_in_the_dashboard_and_paused(self):
        invoice = self.stuck_draft()
        self.square.publish_in_dashboard(invoice.square_invoice_id)
        self.control(paused=True)
        self.again(invoice)
        self.assert_one_sent(invoice)

    def test_recipient_changed_by_a_profile_edit(self):
        customer = self.customer()
        invoice = self.queued(choice=CustomerChoice(customer))
        real = self.square.request

        def request(op, *args, **options):
            if op == 'create_invoice':
                self.square.edit_customer(customer, email_address='forwarder@example.com')
            return real(op, *args, **options)

        with patch.object(self.square, 'request', request):
            self.process(invoice)
        self.assert_nothing_asks(invoice, 'recipient_changed')

    def test_recipient_changed_by_a_merge(self):
        one, two = self.customer(), self.customer(email='b@example.com')
        invoice = self.stuck_draft(choice=CustomerChoice(one))
        self.square.merge_customers(one, two)
        self.again(invoice)
        self.assertEqual(invoice.stage, 'building')
        self.assertIn(invoice.return_code, ('recipient_changed', 'scan_changed'))
        self.assertEqual(self.counts()[2], 0)

    def test_email_case_is_not_a_change(self):
        customer = self.customer(email='Jane.Doe@Example.com', reference_id=CONTACT)
        self.assert_one_sent(self.sent(choice=CustomerChoice(customer)))

    def test_total_mismatch(self):
        invoice = self.queued()
        real = self.square._priced

        def priced(data):
            order = real(data)
            order['line_items'][0]['total_money']['amount'] += 1
            order['total_money']['amount'] += 1
            return order

        with patch.object(self.square, '_priced', priced):
            self.process(invoice)
        self.assert_nothing_asks(invoice, 'total_mismatch')
        self.assertEqual(self.counts(), (1, 0, 0))   # the order was canceled
        self.assertNotIn('create_invoice', self.writes())
        self.assertTrue(any('another total' in message.subject for message in mail.outbox))

    def test_same_total_other_lines(self):
        invoice = self.queued(lines=[LineInput(kind='other', quantity=2, name='A', unit_cents=5000)])
        real = self.square._priced

        def priced(data):
            order = real(data)
            order['line_items'][0] |= {'quantity': '1', 'base_price_money': {'amount': 10000, 'currency': 'USD'}}
            return order

        with patch.object(self.square, '_priced', priced):
            self.process(invoice)
        self.assert_nothing_asks(invoice, 'total_mismatch')

    def test_computed_amounts_are_compared(self):
        invoice = self.queued(plan='deposit', cents=10001)
        real = self.square._requests

        def requests(items, total):
            made = real(items, total)
            made[0]['computed_amount_money']['amount'] -= 1
            made[1]['computed_amount_money']['amount'] += 1
            return made

        with patch.object(self.square, '_requests', requests):
            self.process(invoice)
        self.assert_nothing_asks(invoice, 'total_mismatch')

    def test_conflict_on_publish_is_not_repeated(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', '409:VERSION_MISMATCH')
        self.process(invoice)
        self.assert_nothing_asks(invoice, 'draft_changed')
        self.assertEqual(self.ops().count('publish_invoice'), 1)

    def test_conflict_on_publish_and_the_read_fails(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', '409:VERSION_MISMATCH')
        real, published = self.square.request, []

        def request(op, *args, **options):
            if op == 'publish_invoice':
                published.append(op)
            elif op == 'get_invoice' and published:
                raise SquareUnknown('TIMEOUT', op=op)
            return real(op, *args, **options)

        with patch.object(self.square, 'request', request):
            self.assertEqual(self.process(invoice), 'later')
        self.again(invoice)
        self.assert_nothing_asks(invoice, 'draft_changed')
        self.assertEqual(self.ops().count('publish_invoice'), 1)

    def test_conflict_on_publish_after_the_effect(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', '409:VERSION_MISMATCH', 'after')
        self.process(invoice)
        self.assert_one_sent(invoice)


class PermanentErrorTests(EngineCase):
    def test_permanent(self):
        for op, orders in (('create_customer', 0), ('create_order', 0), ('create_invoice', 0), ('publish_invoice', 0)):
            for kind in ('400:BAD_REQUEST', '403:FORBIDDEN', '404:NOT_FOUND', '422:UNPROCESSABLE_ENTITY'):
                with self.scratch(), self.subTest(op=op, kind=kind):
                    invoice = self.queued()
                    self.square.fail_next(op, kind)
                    self.process(invoice)
                    self.assert_nothing_asks(invoice, f'square:{kind.split(":")[1]}')
                    self.assertEqual(self.counts()[1], orders)
                    self.assertEqual(self.ops().count(op), 1)
                    self.assertNotIn('creating', [link[3] for link in self.links()])

    def test_the_next_try_is_new(self):
        """Another generation, other keys, a new order: an old order never carries new lines."""
        invoice = self.queued()
        self.square.fail_next('create_invoice', '400:BAD_REQUEST')
        self.process(invoice)
        first = {call.op: call.json for call in self.square.calls}
        choice = CustomerChoice(list(self.world()['customers'])[0])
        again = self.confirm(self.draft(choice=choice, cents=12300), nonce='again', run=True)
        self.assertEqual((again.pk, again.generation, again.stage), (invoice.pk, 2, 'published'))
        second = {call.op: call.json for call in self.square.calls}
        self.assertNotEqual(first['create_order']['idempotency_key'], second['create_order']['idempotency_key'])
        self.assertEqual(second['create_order']['order']['metadata']['dcmn_generation'], '2')
        self.assertEqual(again.total_cents, 12300)
        self.assert_one_sent(again)

    def test_key_reused(self):
        for op in ('create_order', 'create_invoice', 'publish_invoice'):
            with self.scratch(), self.subTest(op):
                mail.outbox.clear()
                invoice = self.queued()
                self.square.fail_next(op, '400:IDEMPOTENCY_KEY_REUSED')
                self.process(invoice)
                with self.later(minutes=3):   # the searches may show it late
                    self.process(invoice)
                    self.process(invoice)
                self.assert_nothing_asks(invoice, 'square:IDEMPOTENCY_KEY_REUSED')
                self.assertTrue(any('was stopped' in message.subject for message in mail.outbox))

    def test_key_reused_but_square_did_it(self):
        """Never success by itself; the DRAFT it made is removed."""
        invoice = self.queued()
        self.square.fail_next('create_invoice', '400:IDEMPOTENCY_KEY_REUSED', 'after')
        self.process(invoice)
        self.assert_nothing_asks(invoice, 'square:IDEMPOTENCY_KEY_REUSED')
        self.assertIn('delete_invoice', self.writes())

    def test_body_changed_is_not_sent(self):
        invoice = self.queued()
        self.square.fail_next('create_order', 'connection')
        self.process(invoice)
        InvoiceStep.objects.filter(invoice=invoice, name='order').update(body_sha256='0' * 64)
        with self.later(seconds=20):
            self.process(invoice)
        self.assert_nothing_asks(invoice, 'square:BODY_CHANGED')
        self.assertEqual(self.ops().count('create_order'), 1)

    def test_old_key_is_never_used_again(self):
        invoice = self.queued()
        self.square.fail_next('create_order', 'connection')
        self.process(invoice)
        with patch.object(send, 'KEY_MAX_AGE', dt.timedelta(seconds=10)), self.later(seconds=20):
            self.process(invoice)
        self.assertEqual((invoice.return_code, self.ops().count('create_order')), ('gave_up', 1))

    def test_401_waits_and_alerts(self):
        invoice = self.queued()
        self.square.fail_next('create_order', '401')
        self.assertEqual(self.process(invoice), 'later')
        self.assertEqual((invoice.stage, invoice.error_code), ('sending', 'UNAUTHORIZED'))
        self.assertTrue(any('access token' in message.subject for message in mail.outbox))
        cache.delete('billing:square:auth_failed')   # the owner repaired the token
        with self.later(seconds=70):
            self.process(invoice)
        self.assert_one_sent(invoice)

    def test_410(self):
        invoice = self.queued()
        self.square.fail_next('create_order', '410:GONE')
        self.process(invoice)
        self.assert_nothing_asks(invoice, 'square:GONE')
        self.assertTrue(any('retired' in message.subject for message in mail.outbox))

    def test_no_notes_when_the_manager_is_there(self):
        invoice = self.queued()
        self.square.fail_next('create_order', '400:BAD_REQUEST')
        self.process(invoice)
        self.assertEqual(self.crm.note_titles('Apostille_Services', RECORD), [])
        again = self.confirm(self.draft(choice=CustomerChoice(list(self.world()['customers'])[0])), nonce='2')
        self.square.fail_next('create_order', '400:BAD_REQUEST')
        with self.later(minutes=2):
            self.process(again)
        self.assertEqual(len(self.crm.note_titles('Apostille_Services', RECORD)), 1)


class CleanupTests(EngineCase):
    def in_cleanup(self, *, when='before', kind='timeout'):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', '400:BAD_REQUEST')
        self.square.fail_next('delete_invoice', kind, when)
        self.process(invoice)
        return invoice

    def test_tries_again(self):
        invoice = self.in_cleanup()
        self.assertEqual((invoice.stage, invoice.return_code, invoice.attempts), ('cleanup', 'square:BAD_REQUEST', 1))
        with self.assertRaises(ConfirmRefused):
            self.draft()
        with self.later(seconds=10):
            self.assertEqual(self.cleanup(invoice), 'building')
        self.assert_nothing_asks(invoice, 'square:BAD_REQUEST')
        self.assertEqual(self.actions(invoice).count('returned'), 1)

    def test_backoff_and_alert(self):
        invoice = self.in_cleanup()
        waits = []
        for _ in range(4):
            with self.later(hours=2):
                self.square.fail_next('delete_invoice', '500')
                cache.delete('billing:square:circuit:failures')
                self.cleanup(invoice)
                waits.append(round((invoice.next_attempt_at - send.timezone.now()).total_seconds()))
        self.assertEqual(waits, [15, 60, 600, 600])
        self.assertTrue(any('a draft of' in message.subject for message in mail.outbox))

    def test_answer_lost(self):
        invoice = self.in_cleanup(when='after')
        self.assertEqual((invoice.stage, self.counts()[2]), ('cleanup', 0))
        self.cleanup(invoice)
        self.assert_nothing_asks(invoice, 'square:BAD_REQUEST')

    def test_changed_meanwhile(self):
        invoice = self.in_cleanup(kind='409:VERSION_MISMATCH')
        self.assertEqual(invoice.stage, 'building')   # read again, deleted with the new version
        self.assertEqual(self.counts()[2], 0)

    def test_conflict_twice(self):
        invoice = self.in_cleanup()
        self.square.fail_next('delete_invoice', '409:VERSION_MISMATCH')
        self.square.fail_next('delete_invoice', '409:VERSION_MISMATCH')
        self.assertEqual(self.cleanup(invoice), 'cleanup')
        self.assertEqual(self.cleanup(invoice), 'building')

    def test_published_by_somebody(self):
        invoice = self.in_cleanup()
        self.square.publish_in_dashboard(invoice.square_invoice_id)
        with self.later(seconds=10):
            self.cleanup(invoice)
        self.assert_one_sent(invoice)
        self.assertIn('promoted_by_sync', self.actions(invoice))
        self.assertIn(f'DCMN · {invoice.ref} · Sent', self.crm.note_titles('Apostille_Services', RECORD))

    def test_runs_while_paused_and_waits_for_the_mode(self):
        invoice = self.in_cleanup()
        with override_settings(INVOICES_MODE='dry_run'):
            self.assertEqual(self.cleanup(invoice), 'cleanup')
            self.assertEqual(self.counts()[2], 1)
        self.control(paused=True)
        with override_settings(INVOICES_TEST_ONLY='on', INVOICES_SOURCES_ALLOWED='Contacts'):
            self.assertEqual(self.cleanup(invoice), 'building')

    def test_order_cancel_fails(self):
        invoice = self.queued()
        self.square.fail_next('create_invoice', '400:BAD_REQUEST')
        self.square.fail_next('cancel_order', '500')
        with self.assertLogs('billing.send', 'WARNING'):
            self.process(invoice)
        self.assertEqual((invoice.stage, self.counts()), ('building', (1, 1, 0)))

    def test_not_ours_to_clean(self):
        self.assertEqual(send.cleanup(10 ** 6), 'skipped')
        invoice = self.sent()
        self.assertEqual(self.cleanup(invoice), 'skipped')


class CancelTests(EngineCase):
    ACTOR = {'kind': 'staff', 'login': 'AB'}

    def cancel(self, invoice, **seen):
        values = {'seen_version': invoice.square_version, 'seen_status': invoice.square_status,
                  'seen_paid_cents': invoice.paid_gross_cents} | seen
        with self.captureOnCommitCallbacks(execute=True):
            try:
                return send.cancel(invoice, **values, reason='Wrong item', actor=self.ACTOR)
            finally:
                invoice.refresh_from_db()

    def test_unpaid(self):
        invoice = self.sent()
        self.cancel(invoice)
        self.assertEqual((invoice.square_status, invoice.status, invoice.is_open), ('CANCELED', 'Canceled', False))
        self.assertEqual(invoice.cancel_reason, 'Wrong item')
        self.assertIn('canceled', self.actions(invoice))
        zoho = self.crm.records['Apostille_Services'][RECORD]
        self.assertEqual((zoho['Square_Invoice_Status'], zoho['Square_Balance_Due']), ('Canceled', 0.0))

    def test_deposit_is_kept(self):
        invoice = self.sent(plan='deposit')
        self.square.pay(invoice.square_invoice_id)
        self.sync(invoice)
        self.cancel(invoice)
        self.assertEqual((invoice.status, invoice.paid_net_cents, invoice.balance_due_cents), ('Canceled', 5000, 0))

    def test_paid_between_the_page_and_the_click(self):
        for before_sync in (False, True):
            with self.scratch(), self.subTest(before_sync):
                invoice = self.sent(plan='deposit')
                seen = {'seen_version': invoice.square_version, 'seen_status': 'UNPAID', 'seen_paid_cents': 0}
                self.square.pay(invoice.square_invoice_id)
                if before_sync:
                    self.sync(invoice)
                with self.assertRaises(CancelChanged):
                    self.cancel(invoice, **seen)
                self.assertNotIn('cancel_invoice', self.ops())
                self.assertEqual((invoice.status, invoice.paid_net_cents), ('Deposit Paid', 5000))
                self.assertIn('cancel_refused', self.actions(invoice))

    def test_paid_between_the_read_and_the_cancel(self):
        invoice = self.sent(plan='deposit')
        real = self.square.request

        def request(op, *args, **options):
            if op == 'cancel_invoice':
                self.square.pay(invoice.square_invoice_id)
            return real(op, *args, **options)

        with patch.object(self.square, 'request', request), self.assertRaises(CancelChanged):
            self.cancel(invoice)
        self.assertEqual((invoice.status, self.ops().count('cancel_invoice')), ('Deposit Paid', 1))

    def test_each_seen_value_counts(self):
        invoice = self.sent()
        for seen in ({'seen_version': 0}, {'seen_status': 'SCHEDULED'}, {'seen_paid_cents': 1}):
            with self.assertRaises(CancelChanged):
                self.cancel(invoice, **seen)
        self.assertNotIn('cancel_invoice', self.ops())

    def test_answer_lost(self):
        invoice = self.sent()
        self.square.fail_next('cancel_invoice', 'timeout', 'after')
        self.cancel(invoice)
        self.assertEqual((invoice.status, self.ops().count('cancel_invoice')), ('Canceled', 1))

    def test_timeout_without_effect(self):
        invoice = self.sent()
        self.square.fail_next('cancel_invoice', 'timeout')
        with self.assertRaises(CancelChanged):
            self.cancel(invoice)
        self.assertEqual((invoice.status, self.ops().count('cancel_invoice')), ('Unpaid', 1))

    def test_refused(self):
        invoice = self.sent()
        for status in ('PAID', 'CANCELED'):
            with self.scratch(), self.subTest(status):
                if status == 'PAID':
                    self.square.pay(invoice.square_invoice_id)
                else:
                    self.square.cancel_in_dashboard(invoice.square_invoice_id)
                self.sync(invoice)
                with self.assertRaises(ConfirmRefused) as caught:
                    self.cancel(invoice)
                self.assertEqual(caught.exception.code, 'cancel_refused')
        invoice.refresh_from_db()
        manual = self.hand_made()
        from billing import sync

        mirror = sync.sync_invoice(manual, reason='test')
        with self.assertRaises(ConfirmRefused) as caught:
            self.cancel(mirror)
        self.assertEqual((caught.exception.code, self.in_square(manual)['status']), ('cancel_refused', 'UNPAID'))

    def test_square_down(self):
        invoice = self.sent()
        for kind, code in (('timeout', 'square_down'), ('401', 'square_auth')):
            self.square.fail_next('get_invoice', kind)
            with self.assertRaises(ConfirmRefused) as caught:
                self.cancel(invoice)
            self.assertEqual(caught.exception.code, code)
            cache.delete('billing:square:auth_failed')

    def test_works_while_paused_but_only_live(self):
        invoice = self.sent()
        self.control(paused=True)
        with override_settings(INVOICES_MODE='dry_run'), self.assertRaises(ConfirmRefused) as caught:
            self.cancel(invoice)
        self.assertEqual(caught.exception.code, 'off')
        with override_settings(INVOICES_TEST_ONLY='on', INVOICES_SOURCES_ALLOWED='Contacts'):
            self.cancel(invoice)
        self.assertEqual(invoice.status, 'Canceled')

    def test_then_a_corrected_one(self):
        invoice = self.sent()
        self.cancel(invoice)
        again = self.sent(choice=CustomerChoice(invoice.square_customer_id), cents=12000)
        self.assertFalse(again.is_extra)
        zoho = self.crm.records['Apostille_Services'][RECORD]
        self.assertEqual((zoho['Square_Invoice_Status'], zoho['Square_Balance_Due']), ('Unpaid', 120.0))


class SmallTests(EngineCase):
    def test_process_skips_what_is_not_its_own(self):
        self.assertEqual(send.process(10 ** 6), 'skipped')
        draft = self.draft()
        self.assertEqual(send.process(draft.pk), 'busy')
        invoice = self.confirm(draft)
        with override_settings(SQUARE_ENVIRONMENT='sandbox'):
            self.assertEqual(send.process(invoice.pk), 'skipped')

    def test_tasks_need_the_flag(self):
        from billing.tasks import cleanup_invoice, process_invoice, scan_client

        invoice = self.queued()
        with override_settings(INVOICES_ENABLED='off'):
            with self.assertNumQueries(0):
                self.assertEqual((process_invoice(invoice.pk), cleanup_invoice(invoice.pk), scan_client('x')),
                                 ('skipped', 'skipped', 'skipped'))
        self.assertEqual(self.writes(), [])

    def test_slots(self):
        from billing import slots
        from billing.tasks import process_invoice

        invoice = self.queued()
        with slots.take() as one, slots.take() as two, slots.take() as three:
            self.assertEqual((one, two, three), (True, True, False))
            self.assertEqual(process_invoice(invoice.pk), 'no_slot')
            with patch.object(process_invoice, 'apply_async') as again, override_settings(
                    CELERY_TASK_ALWAYS_EAGER=False):
                process_invoice(invoice.pk)
            again.assert_called_once_with((invoice.pk,), countdown=5)
        with slots.take() as free:
            self.assertTrue(free)
        cache.set(slots.KEYS[0], 'somebody')   # a slot that was lost and taken by another worker is not freed
        with slots.take():
            pass
        self.assertEqual(cache.get(slots.KEYS[0]), 'somebody')

    def test_client_of_the_job_is_a_write_client(self):
        self.assertEqual(square_client('write').purpose, 'write')

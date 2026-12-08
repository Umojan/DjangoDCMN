"""Zoho copy of the totals, notes, the port and the demo records (DESIGN §5.6, §9.6)."""

import contextlib
import time
from datetime import date, timedelta
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from billing import notes, sources, status, zoho_sync
from billing.models import InvoiceAction, OrderAccount, SquareCustomerLink
from billing.demo import DemoCrm
from billing.tasks import sync_account
from billing.tests.support import BillingTestCase, make_account, make_invoice, make_manual, make_published
from billing.zoho_port import CrmPort, get_port
from crm import schema, zoho
from crm.testing import FakeResponse

MODULE, ID = 'Apostille_Services', '6686316000033717001'
QUOTES, QUOTE = 'Get_A_Quote_Leads', '6686316000033717016'
DUE = date(2026, 12, 18)
SANDBOX = {'SQUARE_ENVIRONMENT': 'sandbox', 'SQUARE_ACCESS_TOKEN': 'test-token', 'SQUARE_LOCATION_IDS': 'L1',
           'INVOICES_TEST_ONLY': 'on'}
DEMO = {'BILLING_DEMO_CRM': True}


class ZohoTestCase(BillingTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch('billing.link.stable_url', side_effect=lambda invoice: f'https://api.test/billing/i/{invoice.ref}/')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.account = make_account(module=MODULE, record_id=ID, zoho_state='dirty')
        self.record = self.crm.add(MODULE, id=ID, Client_Name='ZZ TEST Jane Doe')

    def deposit(self, account=None, **fields):
        """$1,045.00, the deposit is paid."""
        return make_published(account or self.account, **({
            'payment_plan': 'deposit', 'total_cents': 104500, 'deposit_cents': 52250, 'balance_cents_planned': 52250,
            'square_status': 'PARTIALLY_PAID', 'status': 'Deposit Paid', 'invoice_number': '000123',
            'paid_gross_cents': 52250, 'paid_net_cents': 52250, 'balance_due_cents': 52250,
            'requests': [
                {'type': 'DEPOSIT', 'due_date': '2026-12-07', 'computed_cents': 52250, 'completed_cents': 52250},
                {'type': 'BALANCE', 'due_date': '2026-12-18', 'computed_cents': 52250, 'completed_cents': 0}],
            'confirmed_by': {'kind': 'staff', 'staff_user_id': 1, 'login': 'ab'}} | fields))

    def write(self, account=None):
        result = zoho_sync.write_account((account or self.account).pk)
        self.account.refresh_from_db()
        return result

    def change(self, invoice, **fields):
        for name, value in fields.items():
            setattr(invoice, name, value)
        invoice.save()

    def pay(self, invoice):
        self.change(invoice, square_status='PAID', status='Paid in Full', is_open=False, paid_gross_cents=104500,
                    paid_net_cents=104500, balance_due_cents=0,
                    requests=[{**row, 'completed_cents': row['computed_cents']} for row in invoice.requests])


class WriteTests(ZohoTestCase):
    def test_written_once(self):
        invoice = self.deposit()

        self.assertEqual(self.write(), 'written')

        (put,) = self.puts(MODULE)
        self.assertEqual(put.json['trigger'], [])
        (data,) = put.json['data']
        ledger = data.pop('Square_Invoices')
        self.assertEqual(data, {
            'id': ID, 'Square_Invoice_Status': 'Deposit Paid', 'Square_Invoice_Number': '000123',
            'Square_Invoice_Link': f'https://api.test/billing/i/{invoice.ref}/', 'Square_Invoiced_Total': 1045.0,
            'Square_Amount_Paid': 522.5, 'Square_Balance_Due': 522.5, 'Square_Next_Due': DUE.isoformat()})
        self.assertIn(invoice.ref, ledger)
        self.assertEqual((self.account.zoho_state, self.account.written_hash, self.account.zoho_lease_until),
                         ('clean', self.account.rollup_hash, None))
        self.assertIsNotNone(self.account.zoho_written_at)
        action = InvoiceAction.objects.get(kind='zoho_written')
        self.assertEqual((action.account, action.data['balance_cents']), (self.account, 52250))

        self.http.calls.clear()
        self.assertEqual(self.write(), 'clean')
        self.assertNoHttp()

    def test_linked_then_unlinked_clears_with_none(self):
        invoice = make_manual(self.account)
        self.assertEqual(self.write(), 'written')
        self.change(invoice, account=None)

        self.assertEqual(self.write(), 'written')   # through the real schema.guard

        data = self.puts(MODULE)[-1].json['data'][0]
        self.assertEqual(data, {'id': ID, **dict.fromkeys(zoho_sync.desired_fields(self.account, status.rollup([])))})
        self.assertEqual(len(data), 9)
        self.assertEqual(set(data.values()), {ID, None})
        self.assertEqual(self.write(), 'clean')

    def test_a_record_without_an_invoice_is_never_written(self):
        make_invoice(self.account)   # a draft of ours
        self.assertEqual(self.write(), 'clean')
        self.assertNoHttp()
        self.assertEqual(self.account.zoho_state, 'clean')

    def test_only_square_fields(self):
        self.deposit()
        with self.assertRaises(AssertionError):
            zoho_sync._put(CrmPort(), self.account, {'Payment_Status': 'Fully Paid'}, zoho_sync._take_lease(self.account),
                           force=False)
        self.assertEqual(self.zoho_writes(), [])
        with self.assertRaises(AssertionError):
            CrmPort().update(MODULE, ID, {'Square_Amount_Paid': 1.0}, trigger=('workflow',))
        self.assertEqual(self.zoho_writes(), [])

    def test_quote_sums_its_child_orders(self):
        self.crm.add(QUOTES, id=QUOTE, Client_Name='ZZ TEST Jane Doe')
        OrderAccount.objects.update(parent_quote_id=QUOTE)
        self.account.refresh_from_db()
        quote = make_account(module=QUOTES, record_id=QUOTE, kind='quote')
        self.deposit()
        make_published(quote, total_cents=10000)

        self.assertEqual(self.write(quote), 'written')

        data = self.puts(QUOTES)[0].json['data'][0]
        self.assertEqual((data['Square_Invoiced_Total'], data['Square_Balance_Due']), (1145.0, 622.5))

    def test_contact_gets_the_customer_id(self):
        contact = make_account(module='Contacts', record_id='6686316000000900001', kind='contact')
        self.crm.add('Contacts', id=contact.record_id, Full_Name='ZZ TEST Jane Doe')
        self.assertEqual(self.write(contact), 'clean')
        for customer, primary in (('CUST1', True), ('CUST2', False)):
            SquareCustomerLink.objects.create(
                environment='fake', party_key=f'zc:{contact.record_id}', square_customer_id=customer,
                is_primary=primary, origin='created', state='active')

        self.assertEqual(self.write(contact), 'written')

        data = self.puts('Contacts')[0].json['data'][0]
        self.assertEqual(data['Square_Customer_ID'], 'CUST1')
        self.assertIsNone(data['Square_Invoice_Status'])
        self.assertEqual(len(data), 10)

    def test_number_is_cut_to_the_field(self):
        self.deposit(invoice_number='9' * 60)
        self.assertEqual(self.write(), 'written')
        self.assertEqual(self.puts(MODULE)[0].json['data'][0]['Square_Invoice_Number'], '9' * 40)

    def test_another_environment_is_left_alone(self):
        self.deposit()
        with override_settings(SQUARE_ENVIRONMENT='production'):
            self.assertEqual(zoho_sync.write_account(self.account.pk), 'off')
        self.assertNoHttp()
        self.assertEqual(OrderAccount.objects.get(pk=self.account.pk).zoho_state, 'dirty')


class GateTests(ZohoTestCase):
    def test_closed_gates_write_nothing_and_stay_dirty(self):
        self.deposit()
        for closed in ({'INVOICES_MODE': 'dry_run'}, {'INVOICES_ZOHO_WRITEBACK': 'off'}, {'INVOICES_ENABLED': 'off'},
                       {'SQUARE_FAKE_ALLOWED': False}):
            with self.subTest(**closed), override_settings(**closed):
                self.assertEqual(self.write(), 'retry')
                self.assertEqual(self.account.zoho_state, 'dirty')
                self.assertGreater(self.account.zoho_next_at, timezone.now())
                self.assertFalse(zoho_sync.gate_open())
        self.assertNoHttp()
        self.assertEqual(self.account.balance_cents, 52250)   # the panel shows the totals all the same
        self.assertEqual(self.write(), 'written')

    @override_settings(INVOICES_TEST_ONLY='on')
    def test_test_only_reads_the_name_before_each_write(self):
        invoice = self.deposit()
        self.assertEqual(self.write(), 'written')
        self.assertEqual([call.method for call in self.http.calls], ['GET', 'PUT'])
        self.pay(invoice)
        self.record['Client_Name'] = 'Jane Doe'   # renamed; is_test of the account is still True

        self.assertEqual(self.write(), 'retry')

        self.assertEqual(len(self.puts(MODULE)), 1)
        self.assertEqual((self.account.is_test, self.account.zoho_state), (True, 'dirty'))
        self.record['Client_Name'] = 'ZZ TEST Jane Doe'
        self.assertEqual(self.write(), 'written')

    @override_settings(**SANDBOX)
    def test_sandbox_writes_test_records_only(self):
        account = make_account(module=MODULE, record_id=ID, environment='sandbox', zoho_state='dirty')
        self.deposit(account)
        self.record['Client_Name'] = 'Jane Doe'
        self.assertEqual(self.write(account), 'retry')
        self.assertEqual(self.puts(MODULE), [])
        self.record['Client_Name'] = 'ZZ TEST Jane Doe'
        self.assertEqual(self.write(account), 'written')

    @override_settings(INVOICES_TEST_ONLY='on')
    def test_lookup_name_of_a_module_without_a_text_name(self):
        account = make_account(module='Notary_Services', record_id='6686316000033717002')
        self.crm.add('Notary_Services', id=account.record_id, Client_Name={'id': '1', 'name': 'ZZ TEST Jane Doe'})
        self.assertTrue(zoho_sync.record_allowed(CrmPort(), account))


class FailureTests(ZohoTestCase):
    def setUp(self):
        super().setUp()
        self.invoice = self.deposit()

    def test_blocked_until_the_metadata_knows_the_field(self):
        key = schema.CACHE_KEY.format(module=MODULE)
        fields = cache.get(key)
        cache.set(key, {name: meta for name, meta in fields.items() if name != 'Square_Amount_Paid'})

        self.assertEqual(self.write(), 'blocked')
        self.assertEqual(self.zoho_writes(), [])
        self.assertEqual(self.account.zoho_state, 'blocked')
        self.assertGreater(self.account.zoho_next_at, timezone.now() + timedelta(hours=5))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Square_Amount_Paid', mail.outbox[0].body)
        self.assertEqual(self.write(), 'blocked')
        self.assertEqual(len(mail.outbox), 1)   # once a day
        self.assertEqual(InvoiceAction.objects.filter(kind='zoho_blocked').count(), 1)

        cache.set(key, fields)
        self.assertEqual(self.write(), 'written')

    def test_no_metadata_blocks(self):
        cache.delete(schema.CACHE_KEY.format(module=MODULE))
        self.assertEqual(self.write(), 'blocked')

    def test_other_missing_fields_do_not_block(self):
        key = schema.CACHE_KEY.format(module=MODULE)
        cache.set(key, {name: meta for name, meta in cache.get(key).items() if name != 'Square_Next_Due'})
        self.assertEqual(self.write(), 'written')
        self.assertNotIn('Square_Next_Due', self.puts(MODULE)[0].json['data'][0])

    def test_backoff_and_alert_after_three(self):
        self.crm.fail[('PUT', MODULE)] = [FakeResponse(500, {}) for _ in range(4)]
        for attempt, delay in enumerate((30, 120, 600, 3600), 1):
            self.assertEqual(self.write(), 'retry')
            self.assertEqual((self.account.zoho_state, self.account.zoho_attempts, self.account.zoho_lease_until),
                             ('retry', attempt, None))
            self.assertAlmostEqual((self.account.zoho_next_at - timezone.now()).total_seconds(), delay, delta=5)
            self.assertEqual(len(mail.outbox), attempt >= 3)
        self.assertEqual(self.write(), 'written')
        self.assertEqual(self.account.zoho_attempts, 0)

    def test_circuit_open_is_not_a_failure_of_the_record(self):
        cache.set(zoho.CIRCUIT_KEY, time.time() + 60, 60)
        self.assertEqual(self.write(), 'retry')
        self.assertNoHttp()
        self.assertEqual((self.account.zoho_state, self.account.zoho_attempts), ('retry', 0))

    def test_deleted_record_is_off(self):
        for test_only, gone in (('off', 'PUT'), ('on', 'GET')):
            with self.subTest(test_only=test_only), override_settings(INVOICES_TEST_ONLY=test_only):
                OrderAccount.objects.update(zoho_state='dirty', written_hash='')
                self.crm.records[MODULE].clear()
                cache.delete(f'alert:billing_zoho_gone:{self.account.pk}')
                mail.outbox.clear()
                self.http.calls.clear()

                self.assertEqual(self.write(), 'off')
                self.assertEqual(self.http.calls[-1].method, gone)
                self.assertEqual(len(mail.outbox), 1)
                self.http.calls.clear()
                self.assertEqual(self.write(), 'off')   # no retry
                self.assertNoHttp()

    def test_404_is_off(self):
        self.crm.fail[('PUT', MODULE)] = [FakeResponse(404, {'code': 'INVALID_URL_PATTERN'})]
        self.assertEqual(self.write(), 'off')

    def test_one_run_at_a_time(self):
        lease = timezone.now() + timedelta(seconds=30)
        OrderAccount.objects.update(zoho_lease_until=lease)
        self.assertEqual(self.write(), 'retry')
        self.assertNoHttp()
        self.assertEqual((self.account.zoho_state, self.account.zoho_lease_until), ('dirty', lease))
        OrderAccount.objects.update(zoho_lease_until=timezone.now() - timedelta(seconds=1))   # the worker died
        self.assertEqual(self.write(), 'written')

    def test_a_change_while_writing_is_not_lost(self):
        update = CrmPort.update

        def change_meanwhile(port, *args, **kwargs):
            update(port, *args, **kwargs)
            self.pay(self.invoice)
            zoho_sync.mark_dirty([self.account])

        with patch.object(CrmPort, 'update', change_meanwhile):
            self.assertEqual(self.write(), 'written')
        self.assertEqual((self.account.zoho_state, self.account.zoho_lease_until), ('dirty', None))
        self.assertEqual(zoho_sync.claim_due(), [self.account.pk])
        self.assertEqual(self.write(), 'written')
        self.assertEqual(self.record['Square_Invoice_Status'], 'Paid in Full')

    def test_a_payment_at_every_point_of_a_write(self):
        """A second task meets the busy lease (or not). Zoho is right afterwards, or the account is due."""
        def paid_after(name):
            real, seen = getattr(zoho_sync, name), []

            def call(*args, **options):
                result = real(*args, **options)
                if not seen:
                    seen.append(1)
                    self.pay(self.invoice)
                    zoho_sync.mark_dirty([self.account])
                    zoho_sync.write_account(self.account.pk)
                return result
            return patch.object(zoho_sync, name, call)

        for name in ('_take_lease', '_load', 'record_allowed', '_guard'):
            with self.subTest(name), transaction.atomic():
                with paid_after(name):
                    self.write()
                self.account.refresh_from_db()
                if self.record.get('Square_Invoice_Status') != 'Paid in Full':
                    self.assertEqual((self.account.zoho_state, zoho_sync.claim_due()), ('dirty', [self.account.pk]))
                    self.write()
                self.assertEqual(self.record['Square_Invoice_Status'], 'Paid in Full')
                transaction.set_rollback(True)
            self.account.refresh_from_db()
            self.invoice.refresh_from_db()
            self.record.pop('Square_Invoice_Status', None)

    def test_an_older_rollup_never_ends_clean(self):
        """Another reader stored a newer rollup, without a mark."""
        update = CrmPort.update

        def change_meanwhile(port, *args, **kwargs):
            update(port, *args, **kwargs)
            self.pay(self.invoice)
            status.refresh_account(OrderAccount.objects.get(pk=self.account.pk))

        with patch.object(CrmPort, 'update', change_meanwhile):
            self.write()
        self.assertEqual(self.account.zoho_state, 'dirty')
        self.assertEqual(zoho_sync.claim_due(), [self.account.pk])

    def test_back_to_the_old_totals_after_a_lost_answer(self):
        """The write reached Zoho and its answer did not: the old totals are written, not taken as known."""
        self.write()
        manual = make_manual(self.account)
        real = CrmPort.update

        def lost(port, *args, **options):
            real(port, *args, **options)
            raise zoho.ZohoTransient('TIMEOUT')

        with patch.object(CrmPort, 'update', lost):
            self.assertEqual(self.write(), 'retry')
        self.assertEqual(self.crm.records[MODULE][ID]['Square_Invoiced_Total'], 1145.0)
        self.change(manual, account=None)
        zoho_sync.mark_dirty([self.account])
        self.assertEqual((self.write(), self.account.zoho_state), ('written', 'clean'))
        self.assertEqual(self.crm.records[MODULE][ID]['Square_Invoiced_Total'], 1045.0)

    def back_to_the_old_totals(self, answer) -> tuple:
        """A hand-made invoice is attached, its write ends with `answer`, and it is detached."""
        manual = make_manual(self.account)
        with patch.object(CrmPort, 'update', side_effect=answer):
            self.assertEqual(self.write(), 'retry')
        self.change(manual, account=None)
        zoho_sync.mark_dirty([self.account])
        self.http.calls.clear()
        return self.write(), self.account.zoho_state, len(self.zoho_writes())

    def test_back_to_the_old_totals_after_a_refusal(self):
        """Zoho surely wrote nothing, so there is nothing to write back."""
        refused = zoho.ZohoPermanent('locked', code='RECORD_LOCKED', http_status=400)
        for answer in (refused, zoho.CircuitOpen('open', code='CIRCUIT_OPEN')):
            with self.subTest(answer), transaction.atomic():
                self.change(self.invoice, account=None)   # a record that was never written
                self.assertEqual(self.back_to_the_old_totals(answer), ('clean', 'clean', 0))
                transaction.set_rollback(True)
            self.invoice.refresh_from_db()
        self.write()
        self.assertEqual(self.back_to_the_old_totals(refused), ('clean', 'clean', 0))

    def test_an_answer_that_proves_nothing_is_written_again(self):
        self.write()
        for answer in (zoho.ZohoPermanent('?', code='INVALID_JSON', http_status=200),
                       zoho.ZohoPermanent('?', code='HTTP_408', http_status=408),
                       zoho.ZohoTransient('?', code='HTTP_504', http_status=504)):
            with self.subTest(answer.code):
                self.assertEqual(self.back_to_the_old_totals(answer), ('written', 'clean', 1))
        lost = zoho.ZohoTransient('?', code='TIMEOUT')
        refused = zoho.ZohoPermanent('locked', code='RECORD_LOCKED', http_status=400)
        manual = make_manual(self.account)
        for answer in (lost, refused):   # what the first one did is still open
            with patch.object(CrmPort, 'update', side_effect=answer):
                self.write()
        self.change(manual, account=None)
        zoho_sync.mark_dirty([self.account])
        self.assertEqual(self.write(), 'written')

    def test_stuck_and_a_busy_lease(self):
        self.write()
        self.pay(self.invoice)
        OrderAccount.objects.update(zoho_state='stuck', zoho_lease_until=timezone.now() + timedelta(seconds=30))
        zoho_sync.mark_dirty([self.account])
        self.assertEqual(self.write(), 'retry')
        OrderAccount.objects.update(zoho_lease_until=None)
        self.assertEqual(zoho_sync.claim_due(), [self.account.pk])
        self.assertEqual(self.write(), 'written')


class CompareTests(ZohoTestCase):
    def setUp(self):
        super().setUp()
        self.invoice = self.deposit()
        self.assertEqual(self.write(), 'written')
        self.http.calls.clear()

    def compare(self):
        result = zoho_sync.compare_account(self.account.pk)
        self.account.refresh_from_db()
        return result

    def test_equal_after_normalising(self):
        self.record.update(Square_Invoiced_Total=1045, Square_Invoice_Number=' 000123 ',
                           Square_Invoices=self.record['Square_Invoices'] + '\r\n')
        self.assertEqual(self.compare(), 'clean')
        self.assertEqual(self.zoho_writes(), [])

    def test_none_equals_empty_text(self):
        self.change(self.invoice, account=None)
        self.write()
        self.http.calls.clear()
        self.record.update(Square_Invoice_Link='', Square_Invoices='')
        self.assertEqual(self.compare(), 'clean')

    def test_an_edit_in_zoho_is_written_back(self):
        self.record['Square_Amount_Paid'] = 1.0
        self.assertEqual(self.compare(), 'written')
        self.assertEqual(self.record['Square_Amount_Paid'], 522.5)
        self.assertEqual(self.compare(), 'clean')
        self.assertEqual(self.account.zoho_diff_count, 0)

    def test_the_same_difference_on_two_nights_is_stuck(self):
        cut = self.record['Square_Invoices'][:20]   # Zoho keeps less than we sent
        self.record['Square_Invoices'] = cut
        self.assertEqual(self.compare(), 'written')
        self.record['Square_Invoices'] = cut

        self.assertEqual(self.compare(), 'stuck')

        self.assertEqual(len(self.puts(MODULE)), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.account.zoho_state, 'stuck')
        self.assertEqual(self.compare(), 'stuck')
        self.assertEqual(self.write(), 'stuck')
        zoho_sync.mark_dirty([self.account])
        self.assertEqual(self.write(), 'stuck')
        self.assertEqual((len(self.puts(MODULE)), len(mail.outbox)), (1, 1))

        self.pay(self.invoice)   # the rollup changes
        self.assertEqual(self.write(), 'written')
        self.assertEqual((self.account.zoho_state, self.account.zoho_diff_count, self.account.zoho_diff_hash),
                         ('clean', 0, ''))

    def test_a_refused_write_back_is_stuck_the_next_night(self):
        self.crm.records[MODULE][ID]['Square_Amount_Paid'] = 1.0
        refused = zoho.ZohoPermanent('locked', code='RECORD_LOCKED', http_status=400)
        with patch.object(CrmPort, 'update', side_effect=refused):
            self.assertEqual(self.compare(), 'retry')
            zoho_sync.write_account(self.account.pk)   # the tick
            self.assertEqual(self.compare(), 'stuck')

    def test_a_write_back_that_was_not_made_is_made_later(self):
        self.crm.records[MODULE][ID]['Square_Amount_Paid'] = 1.0
        with patch.object(CrmPort, 'update', side_effect=zoho.CircuitOpen('open', code='CIRCUIT_OPEN')):
            self.assertEqual(self.compare(), 'retry')
        self.assertEqual(self.write(), 'written')
        self.assertEqual(self.crm.records[MODULE][ID]['Square_Amount_Paid'], 522.5)

    def test_oversize_ledger_is_never_cut_by_the_guard(self):
        for _ in range(60):
            self.deposit(is_extra=True)
        self.assertEqual(self.write(), 'written')
        ledger = self.record['Square_Invoices']
        self.assertLessEqual(len(ledger), 1900)
        self.assertRegex(ledger.split('\n')[-1], r'^\+\d+ older, see the panel$')
        self.http.calls.clear()
        self.assertEqual([self.compare(), self.compare()], ['clean', 'clean'])
        self.assertEqual(self.zoho_writes(), [])

    def test_not_clean_goes_the_normal_way(self):
        self.pay(self.invoice)
        self.assertEqual(self.compare(), 'written')
        self.assertEqual({call.method for call in self.http.calls}, {'PUT'})

    def test_closed_gate_zoho_down_deleted_and_untouched(self):
        with override_settings(INVOICES_MODE='dry_run'):
            self.assertEqual(self.compare(), 'retry')
        self.assertNoHttp()
        self.crm.fail[('GET', MODULE)] = [FakeResponse(500, {})]
        self.assertEqual(self.compare(), 'retry')
        self.assertEqual(self.account.zoho_state, 'clean')
        self.crm.records[MODULE].clear()
        self.assertEqual(self.compare(), 'off')
        untouched = make_account()
        self.http.calls.clear()
        self.assertEqual(zoho_sync.compare_account(untouched.pk), 'clean')
        self.assertNoHttp()


class QueueTests(ZohoTestCase):
    def test_mark_dirty_takes_the_parent_quote_and_queues_after_the_commit(self):
        OrderAccount.objects.update(parent_quote_id=QUOTE, zoho_state='clean')
        self.account.refresh_from_db()
        with patch('billing.tasks.zoho.sync_account.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    zoho_sync.mark_dirty([self.account])
                delay.assert_not_called()
        quote = OrderAccount.objects.get(module=QUOTES)
        self.assertEqual({call.args for call in delay.call_args_list}, {(self.account.pk,), (quote.pk,)})
        self.account.refresh_from_db()
        self.assertEqual((self.account.zoho_state, quote.zoho_state), ('dirty', 'dirty'))

    def test_off_is_not_queued_and_a_dead_broker_does_not_raise(self):
        OrderAccount.objects.update(zoho_state='off')
        with patch('billing.tasks.zoho.sync_account.delay', side_effect=OSError) as delay:
            with self.captureOnCommitCallbacks(execute=True):
                zoho_sync.mark_dirty([self.account])
            delay.assert_not_called()
            OrderAccount.objects.update(zoho_state='clean')
            with self.assertLogs('django.test', 'ERROR'), self.captureOnCommitCallbacks(execute=True):
                zoho_sync.mark_dirty([self.account])
            delay.assert_called_once()
        self.account.refresh_from_db()
        self.assertEqual(self.account.zoho_state, 'dirty')

    def test_nothing_is_queued_while_invoices_are_off(self):
        with override_settings(INVOICES_ENABLED=''), self.captureOnCommitCallbacks() as callbacks:
            zoho_sync.mark_dirty([self.account])
        self.assertEqual(callbacks, [])

    def test_claim_due(self):
        soon, past = timezone.now() + timedelta(minutes=5), timezone.now() - timedelta(minutes=5)
        due = [self.account.pk, make_account(zoho_state='retry', zoho_next_at=past).pk,
               make_account(zoho_state='blocked', zoho_next_at=past).pk]
        for fields in ({'zoho_state': 'retry', 'zoho_next_at': soon}, {'zoho_state': 'clean'}, {'zoho_state': 'off'},
                       {'zoho_state': 'stuck'}, {'zoho_state': 'dirty', 'zoho_lease_until': soon},
                       {'zoho_state': 'dirty', 'environment': 'sandbox'}):
            make_account(**fields)
        self.assertEqual(sorted(zoho_sync.claim_due()), due)
        self.assertEqual(zoho_sync.claim_due(), [])


class NoteTests(ZohoTestCase):
    def setUp(self):
        super().setUp()
        self.invoice = self.deposit()

    def sync(self):
        with patch('billing.slots.take', side_effect=lambda: contextlib.nullcontext(True)):
            return sync_account(self.account.pk)

    def contents(self):
        return [note['Note_Content'] for note in self.crm.notes[(MODULE, ID)]]

    def test_once_per_event(self):
        for _ in range(2):
            notes.note(self.invoice, 'Deposit Paid')
        self.assertNoHttp()   # it may run inside a transaction
        self.assertEqual(self.sync(), 'written')

        self.assertEqual(self.crm.note_titles(MODULE, ID), [f'DCMN · {self.invoice.ref} · Deposit Paid'])
        self.assertEqual(self.contents(), [
            '$522.50 paid of $1,045.00. Balance $522.50 due 2026-12-18. '
            f'https://api.test/billing/i/{self.invoice.ref}/ · by ab'])
        self.assertTrue(all(call.json['trigger'] == [] for call in self.zoho_writes()))
        notes.note(self.invoice, 'Deposit Paid')
        self.assertEqual(self.sync(), 'clean')
        InvoiceAction.objects.filter(kind='note_written').delete()   # a crash after the POST
        self.assertEqual(self.sync(), 'clean')
        self.assertEqual(len(self.contents()), 1)

    def test_two_partial_refunds_are_two_notes(self):
        for cents in (10000, 15000):
            self.change(self.invoice, refunded_cents=cents)
            notes.note(self.invoice, 'Partially Refunded')
            self.sync()
        self.assertEqual(self.crm.note_titles(MODULE, ID), [
            f'DCMN · {self.invoice.ref} · Partially Refunded $100.00',
            f'DCMN · {self.invoice.ref} · Partially Refunded $150.00'])

    def test_texts(self):
        self.change(self.invoice, extra_reason='a second set', return_code='scan_changed', delivery='link')
        for event in ('sent', 'returned', 'extra', 'attached', 'detached'):
            notes.note(self.invoice, event)
        self.sync()
        money = ('$522.50 paid of $1,045.00. Balance $522.50 due 2026-12-18. '
                 f'https://api.test/billing/i/{self.invoice.ref}/')
        self.assertEqual(self.crm.note_titles(MODULE, ID), [f'DCMN · {self.invoice.ref} · {words}' for words in (
            'Sent', 'Not sent', 'Extra charge confirmed', 'Attached', 'Detached')])
        self.assertEqual(self.contents(), [
            f'The invoice is ready. Square sent no email. {money} · by ab',
            'Nothing was sent. A new or changed invoice was found for this client.',
            f'Confirmed as an extra charge: a second set {money} · by ab',
            f'This invoice counts on this record now. {money}',
            f'This invoice does not count on this record any more. {money}'])

    def test_sent_shows_the_plan_before_the_first_read(self):
        plan = {'square_status': '', 'status': '', 'requests': [], 'paid_gross_cents': 0, 'paid_net_cents': 0,
                'balance_due_cents': 0, 'is_open': False, 'total_cents': 39000, 'deposit_cents': 19500,
                'balance_cents_planned': 19500, 'due_deposit': date(2026, 12, 6), 'due_balance': date(2026, 12, 17)}
        self.change(self.invoice, delivery='email', **plan)
        notes.note(self.invoice, 'sent')
        self.change(self.invoice, payment_plan='full', due_full=date(2026, 12, 11))
        notes.note(self.invoice, 'extra')
        self.sync()
        self.assertTrue(self.contents()[0].startswith(
            'Square emailed the invoice. $0.00 paid of $390.00. $195.00 due 2026-12-06, balance $195.00 due 2026-12-17. '))
        self.assertIn('$0.00 paid of $390.00. Balance $390.00 due 2026-12-11. ', self.contents()[1])

    def test_paid_in_full_has_no_balance(self):
        self.pay(self.invoice)
        notes.note(self.invoice, 'Paid in Full')
        self.sync()
        self.assertTrue(self.contents()[0].startswith('$1,045.00 paid of $1,045.00. https://'))

    def test_second_return_has_its_own_note(self):
        for generation in (1, 2):
            self.change(self.invoice, generation=generation, return_code='square:CARD_DECLINED')
            notes.note(self.invoice, 'returned')
            self.sync()
        self.assertEqual([title.rsplit(' · ')[-1] for title in self.crm.note_titles(MODULE, ID)],
                         ['Not sent', 'Not sent (2)'])
        self.assertEqual(self.contents()[1], 'Nothing was sent. Square refused the invoice.')

    def test_detached_note_goes_to_the_old_record(self):
        notes.note(self.invoice, 'detached')
        self.change(self.invoice, account=None)
        self.sync()
        self.assertEqual(len(self.contents()), 1)
        notes.note(self.invoice, 'Refunded')   # on no record
        self.assertEqual(InvoiceAction.objects.filter(kind='note_queued').count(), 1)

    def test_a_failed_note_is_tried_again(self):
        notes.note(self.invoice, 'sent')
        self.crm.fail[('POST', 'Notes')] = [FakeResponse(500, {})]
        self.assertEqual(self.sync(), 'written')
        self.account.refresh_from_db()
        self.assertEqual((self.account.zoho_state, self.contents()), ('retry', []))
        OrderAccount.objects.update(zoho_next_at=timezone.now())
        self.assertEqual(zoho_sync.claim_due(), [self.account.pk])
        self.assertEqual(self.sync(), 'clean')
        self.account.refresh_from_db()
        self.assertEqual((self.account.zoho_state, len(self.contents())), ('clean', 1))

    def test_one_run_at_a_time(self):
        notes.note(self.invoice, 'sent')
        lock = notes.LOCK_KEY.format(account_id=self.account.pk)
        cache.add(lock, 1, 60)
        self.sync()
        self.account.refresh_from_db()
        self.assertEqual((self.account.zoho_state, self.contents()), ('retry', []))
        cache.delete(lock)
        self.sync()
        self.assertEqual((len(self.contents()), cache.get(lock)), (1, None))

    def test_gates(self):
        self.sync()
        self.http.calls.clear()
        notes.note(self.invoice, 'sent')
        with override_settings(INVOICES_ZOHO_WRITEBACK='off'):
            self.sync()
        self.assertNoHttp()
        self.record['Client_Name'] = 'Jane Doe'
        with override_settings(INVOICES_TEST_ONLY='on'):
            self.sync()
        self.assertEqual(self.zoho_writes(), [])
        self.account.refresh_from_db()
        self.assertGreater(self.account.zoho_next_at, timezone.now() + timedelta(minutes=50))
        with override_settings(INVOICES_ENABLED=''):
            self.assertEqual(sync_account(self.account.pk), 'skipped')
        self.sync()
        self.assertEqual(len(self.contents()), 1)

    def test_old_notes_are_not_posted(self):
        notes.note(self.invoice, 'sent')
        InvoiceAction.objects.filter(kind='note_queued').update(created_at=timezone.now() - timedelta(days=8))
        self.sync()
        self.assertEqual(self.contents(), [])

    def test_outbox_holds_no_client_data(self):
        self.change(self.invoice, extra_reason='for Jane Doe')
        notes.note(self.invoice, 'extra')
        text = str(InvoiceAction.objects.get(kind='note_queued').data)
        for pii in ('Jane', 'jane.doe', '555'):
            self.assertNotIn(pii, text)

    def test_no_slot(self):
        with patch('billing.slots.take', side_effect=lambda: contextlib.nullcontext(False)), \
                patch('billing.tasks.zoho.sync_account.apply_async') as again:
            self.assertEqual(sync_account(self.account.pk), 'no_slot')
            again.assert_not_called()   # eager: the countdown would be ignored
            with override_settings(CELERY_TASK_ALWAYS_EAGER=False):
                self.assertEqual(sync_account(self.account.pk), 'no_slot')
            again.assert_called_once_with((self.account.pk,), countdown=5)
        self.assertNoHttp()

    def test_no_pii_in_logs(self):
        notes.note(self.invoice, 'sent')
        self.crm.fail[('PUT', MODULE)] = [FakeResponse(400, {'code': 'INVALID_DATA', 'message': 'jane.doe@example.com'})]
        with self.assertLogs('billing', 'DEBUG') as logs:
            self.sync()
            self.sync()
        for line in logs.output:
            self.assertNotRegex(line, r'(?i)jane|example\.com|555')


class PortTests(BillingTestCase):
    def create(self, **fields):
        return get_port().create_contact(**({'first_name': 'ZZ TEST', 'last_name': 'Doe', 'email': 'j@example.com'} | fields))

    def test_create_contact(self):
        contact_id, created = self.create(last_name='D' * 100)
        self.assertTrue(created)
        (post,) = self.zoho_writes()
        self.assertEqual(post.json, {'trigger': [], 'data': [
            {'First_Name': 'ZZ TEST', 'Last_Name': 'D' * 80, 'Email': 'j@example.com'}]})
        self.assertIn(contact_id, self.crm.records['Contacts'])

    def test_duplicate_returns_the_existing_contact_and_writes_nothing(self):
        duplicate = {'code': 'DUPLICATE_DATA', 'status': 'error', 'details': {'api_name': 'Email', 'id': '77'}}
        self.crm.fail[('POST', 'Contacts')] = [FakeResponse(400, {'data': [duplicate]})]
        self.assertEqual(self.create(), ('77', False))

        no_id = {**duplicate, 'details': {'api_name': 'Email'}}
        existing = self.crm.add('Contacts', Email='J@example.com')
        self.crm.fail[('POST', 'Contacts')] = [FakeResponse(400, {'data': [no_id]}) for _ in range(2)]
        with patch('billing.zoho_port.CrmPort.search', return_value=[{'id': '1', 'Email': 'xj@example.com'}, existing]):
            self.assertEqual(self.create(), (existing['id'], False))
        with self.assertRaises(zoho.ZohoTransient):
            self.create()
        self.assertEqual([call.method for call in self.zoho_writes()], ['POST'] * 3)

    def test_other_errors_are_raised(self):
        self.crm.fail[('POST', 'Contacts')] = [FakeResponse(400, {'data': [{'code': 'INVALID_DATA', 'details': {}}]})]
        with self.assertRaises(zoho.ZohoPermanent):
            self.create()

    def test_demo_needs_every_constant(self):
        with override_settings(**DEMO):
            self.assertIsInstance(get_port(), DemoCrm)
            for off in ({'SQUARE_FAKE_ALLOWED': False}, {'SQUARE_ENVIRONMENT': 'sandbox'}, {'BILLING_DEMO_CRM': 'True'}):
                with self.subTest(**off), override_settings(**off):
                    self.assertIsInstance(get_port(), CrmPort)
        self.assertIsInstance(get_port(), CrmPort)


@override_settings(**DEMO, INVOICES_TEST_ONLY='on')
class DemoTests(BillingTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch('billing.link.stable_url', side_effect=lambda invoice: f'https://api.test/{invoice.ref}/')
        patcher.start()
        self.addCleanup(patcher.stop)
        for module in sources.SOURCE_MAPS:   # no live metadata
            cache.delete(schema.CACHE_KEY.format(module=module))

    def test_ten_records_and_a_contact(self):
        records = DemoCrm().all_records()
        self.assertEqual(len([module for module, _ in records if module != 'Contacts']), 10)
        self.assertEqual({module for module, _ in records}, set(sources.SOURCE_MAPS))
        for module, record in records:
            source = sources.gate(module, record['id'])
            self.assertTrue(source.is_test)
            self.assertEqual(source.contact_id, '6686316000000900001')
            self.assertIn(source.email, ('zz.test@example.com', ''))
        self.assertNoHttp()

    def test_write_and_notes(self):
        module, record = next(row for row in DemoCrm().all_records() if row[0] == MODULE)
        account = sources.account_for(sources.gate(module, record['id']))
        invoice = make_published(account)
        notes.note(invoice, 'sent')
        with patch('billing.slots.take', side_effect=lambda: contextlib.nullcontext(True)):
            self.assertEqual(sync_account(account.pk), 'written')
        self.assertEqual(DemoCrm().get(module, record['id'])['Square_Balance_Due'], 100.0)
        self.assertEqual([row['Note_Title'] for row in DemoCrm().list_notes(module, record['id'])],
                         [f'DCMN · {invoice.ref} · Sent'])
        self.assertNoHttp()
        DemoCrm().reset()
        self.assertNotIn('Square_Balance_Due', DemoCrm().get(module, record['id']))

    def test_guard_search_and_contact(self):
        account = make_account(module='Deals')
        result = zoho_sync._guard(account, {'Square_Invoice_Status': 'Nonsense', 'Payment_Status': 'x',
                                            'Square_Amount_Paid': None, 'Square_Balance_Due': 1.0})
        self.assertEqual((result.payload, result.blocked),
                         ({'Square_Amount_Paid': None, 'Square_Balance_Due': 1.0}, ['Square_Invoice_Status']))
        port = DemoCrm()
        self.assertEqual(len(port.search('Apostille_Services', '(Client_Email:equals:ZZ.test@example.com)')), 2)
        self.assertEqual(port.create_contact(first_name='', last_name='X', email='zz.test@example.com'),
                         ('6686316000000900001', False))
        contact_id, created = port.create_contact(first_name='ZZ TEST', last_name='New', email='new@example.com')
        self.assertTrue(created)
        self.assertEqual(port.get('Contacts', contact_id)['Full_Name'], 'ZZ TEST New')
        with self.assertRaises(zoho.ZohoPermanent) as caught:
            port.update('Deals', '1', {})
        self.assertTrue(zoho_sync.record_gone(caught.exception))

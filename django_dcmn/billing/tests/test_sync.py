"""Square is the truth: snapshots, matching, strays, promotion, refunds (DESIGN §2.6, §4.2)."""

import datetime as dt
from dataclasses import asdict, replace
from unittest.mock import patch

from django.core import mail
from django.test import override_settings
from django.utils import timezone

from billing import states, status, sync
from billing.errors import ConfirmRefused
from billing.models import Invoice, InvoiceAction, OrderAccount, SquareCustomerLink
from billing.square.client import client as square_client
from billing.square.types import SquareError, SquareTransient
from billing.tests.engine_support import CONTACT, EMAIL, MODULE, PHONE, RECORD, EngineCase
from billing.tests.support import make_account, make_invoice, make_manual, make_published
from billing.types import CustomerChoice
from crm.models import ServiceSignal
from crm.testing import FakeResponse, make_quote_submission

STAGES = ('building', 'queued', 'sending', 'unknown', 'cleanup', 'discarded', 'dry_run')


def reader():
    return square_client('read')


class LifeTests(EngineCase):
    def zoho(self):
        return self.crm.records[MODULE][RECORD]

    def test_deposit_balance_refund(self):
        invoice = self.sent(plan='deposit', cents=104500)
        self.square.pay(invoice.square_invoice_id)
        self.sync(invoice)
        self.assertEqual((invoice.status, invoice.paid_net_cents, invoice.balance_due_cents),
                         ('Deposit Paid', 52250, 52250))
        self.assertEqual((self.zoho()['Square_Amount_Paid'], self.zoho()['Square_Balance_Due']), (522.5, 522.5))
        payment = self.square.pay(invoice.square_invoice_id)
        self.sync(invoice)
        self.assertEqual((invoice.status, invoice.is_open, invoice.closed_at is not None), ('Paid in Full', False, True))
        self.square.refund(payment, 10000)
        self.sync(invoice)
        self.assertEqual((invoice.status, invoice.refunded_cents, invoice.paid_net_cents),
                         ('Partially Refunded', 10000, 94500))
        self.square.refund(payment, 5000)
        self.sync(invoice)
        titles = self.crm.note_titles(MODULE, RECORD)
        self.assertEqual(sum('Partially Refunded' in title for title in titles), 2)   # the amount is in the title
        self.assertEqual(len(titles), len(set(titles)))
        self.assertEqual(self.zoho()['Square_Invoice_Status'], 'Partially Refunded')

    def test_nothing_changed_writes_nothing(self):
        invoice = self.sent()
        actions, puts = len(self.actions(invoice)), len(self.puts(MODULE))
        self.sync(invoice)
        self.assertEqual((len(self.actions(invoice)), len(self.puts(MODULE))), (actions, puts))

    def test_refund_with_a_tip(self):
        invoice = self.sent()
        payment = self.square.pay(invoice.square_invoice_id, tip_cents=1000)
        self.sync(invoice)
        self.assertEqual((invoice.paid_gross_cents, invoice.status), (10000, 'Paid in Full'))
        self.assertNotIn('mismatch', self.actions(invoice))
        self.square.refund(payment, 11000)
        self.sync(invoice)
        self.assertEqual((invoice.status, invoice.paid_net_cents), ('Refunded', 0))

    def test_pending_refund_seventy_days(self):
        invoice = self.sent()
        payment = self.square.pay(invoice.square_invoice_id)
        refund = self.square.refund(payment, 10000, status='PENDING')
        self.sync(invoice)
        self.assertEqual((invoice.status, invoice.refund_pending_cents, invoice.paid_net_cents),
                         ('Paid in Full', 10000, 10000))
        self.assertIn('refund pending $100.00', self.zoho()['Square_Invoices'])
        with self.later(days=70):
            self.square.finish_refund(refund)
            self.sync(invoice)
        self.assertEqual((invoice.status, invoice.refund_pending_cents, invoice.paid_net_cents), ('Refunded', 0, 0))

    def test_refund_of_a_canceled_deposit(self):
        invoice = self.sent(plan='deposit')
        payment = self.square.pay(invoice.square_invoice_id)
        self.square.cancel_in_dashboard(invoice.square_invoice_id)
        self.sync(invoice)
        self.assertEqual((invoice.status, invoice.paid_net_cents, status.is_dead(invoice)), ('Canceled', 5000, True))
        self.square.refund(payment, 5000)
        self.sync(invoice)
        self.assertEqual((invoice.status, invoice.paid_net_cents, status.is_dead(invoice)), ('Refunded', 0, True))
        self.assertEqual(self.zoho()['Square_Amount_Paid'], 0.0)

    def test_payment_pending_and_failed(self):
        invoice = self.sent()
        payment = self.square.pay(invoice.square_invoice_id, pending=True)
        self.sync(invoice)
        self.assertEqual((invoice.payment_pending, invoice.is_open, invoice.status), (True, True, 'Unpaid'))
        self.square.finish_payment(payment)
        self.sync(invoice)
        self.assertEqual((invoice.payment_pending, invoice.status), (False, 'Paid in Full'))

    def test_failed(self):
        invoice = self.sent()
        self.square.fail_invoice(invoice.square_invoice_id)
        self.sync(invoice)
        self.assertEqual((invoice.status, invoice.is_open), ('Failed', False))

    def test_unread_refund_and_mismatch(self):
        invoice = self.sent()
        payment = self.square.pay(invoice.square_invoice_id)
        refund = self.square.refund(payment, 4000)
        with self.square._world() as state:
            del state['refunds'][refund]
        self.sync(invoice)
        self.assertEqual((invoice.refunded_cents, invoice.status), (4000, 'Partially Refunded'))
        self.assertIn('mismatch', self.actions(invoice))
        self.assertTrue(any('need a look' in message.subject for message in mail.outbox))

    def test_unknown_word(self):
        invoice = self.sent()
        mail.outbox.clear()
        with self.square._world() as state:
            state['invoices'][invoice.square_invoice_id]['status'] = 'SOMETHING_NEW'
            state['invoices'][invoice.square_invoice_id]['version'] += 1
        for _ in range(2):
            self.sync(invoice)
        self.assertEqual((invoice.status, invoice.square_status, invoice.balance_due_cents, invoice.is_open),
                         ('Unpaid', 'SOMETHING_NEW', 10000, True))
        self.assertEqual(sum('new status word' in message.subject for message in mail.outbox), 1)
        with self.square._world() as state:
            state['invoices'][invoice.square_invoice_id]['status'] = 'UNPAID'
        self.square.pay(invoice.square_invoice_id)
        self.sync(invoice)
        self.assertEqual(invoice.status, 'Paid in Full')

    def test_dry_run_mirrors_and_writes_nothing(self):
        invoice = self.sent()
        self.square.pay(invoice.square_invoice_id)
        writes = len(self.zoho_writes())
        with override_settings(INVOICES_MODE='dry_run'):
            self.sync(invoice)
        self.assertEqual((invoice.status, len(self.zoho_writes())), ('Paid in Full', writes))
        account = OrderAccount.objects.get(pk=invoice.account_id)
        self.assertEqual(account.zoho_state, 'dirty')

    def test_zoho_down_is_not_our_problem(self):
        invoice = self.sent()
        self.square.pay(invoice.square_invoice_id)
        self.crm.fail[('PUT', MODULE)] = [FakeResponse(500)] * 3
        self.sync(invoice)
        self.assertEqual(invoice.status, 'Paid in Full')


class SnapshotTests(EngineCase):
    """Old answers never overwrite newer ones, also at the same version."""

    def facts(self, invoice, *, started, **fields):
        raw = reader().get_invoice(invoice.square_invoice_id)
        raw = replace(raw, **{name: value for name, value in fields.items() if name in ('status', 'version')})
        return status.SquareFacts(
            square_status=raw.status, version=raw.version, started_at=started, total_cents=10000,
            requests=tuple(asdict(item) for item in raw.requests), payments=(), refunds=(), number=raw.number,
            public_url=raw.public_url, title=raw.title, created_at=None, updated_at=None), raw

    def test_lower_version(self):
        invoice = self.sent()
        facts, raw = self.facts(invoice, started=timezone.now(), version=0, status='CANCELED')
        self.assertFalse(sync.apply_snapshot(invoice, facts, raw))
        self.assertEqual(invoice.square_status, 'UNPAID')

    def test_same_version_started_earlier(self):
        """A refund at the same version: the read that started later wins, whatever came first."""
        invoice = self.sent()
        self.square.pay(invoice.square_invoice_id)
        early, early_raw = self.facts(invoice, started=timezone.now() - dt.timedelta(seconds=5), status='UNPAID')
        self.sync(invoice)
        self.assertFalse(sync.apply_snapshot(invoice, early, early_raw))
        self.assertEqual(invoice.square_status, 'PAID')
        late, late_raw = self.facts(invoice, started=timezone.now(), status='REFUNDED')
        self.assertTrue(sync.apply_snapshot(invoice, late, late_raw))
        self.assertEqual(invoice.square_status, 'REFUNDED')

    def test_interleaved_syncs(self):
        """A slow sync that read before a payment ends after a fast one that read after it."""
        invoice = self.sent(plan='deposit')
        real, nested = self.square.request, []

        def request(op, *args, **options):
            answer = real(op, *args, **options)
            if op == 'get_order' and not nested:
                nested.append(1)
                self.square.pay(invoice.square_invoice_id)
                sync.sync_invoice(invoice.square_invoice_id, reason='fast')
            return answer

        with patch.object(self.square, 'request', request):
            self.sync(invoice)
        self.assertEqual((invoice.status, invoice.paid_gross_cents), ('Deposit Paid', 5000))

    def test_our_draft_keeps_the_version_of_the_job(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', 'connection')
        self.process(invoice)
        self.square.edit_draft(invoice.square_invoice_id, title='Other')
        self.sync(invoice)
        self.assertEqual((invoice.square_version, invoice.square_status, invoice.stage), (0, '', 'sending'))

    def test_second_open_is_extra(self):
        account = self.account()
        make_published(account)
        invoice = self.sent_anyway()
        self.assertTrue(invoice.is_extra)

    def sent_anyway(self):
        """Published in the dashboard while another open primary exists."""
        invoice = self.queued_on_a_free_record()
        self.square.publish_in_dashboard(invoice.square_invoice_id)
        return self.sync(invoice)

    def queued_on_a_free_record(self):
        customer = self.customer()
        order = square_client('write').create_order({'idempotency_key': 'o', 'order': {
            'location_id': 'L_DC', 'customer_id': customer, 'line_items': [
                {'uid': 'l1', 'name': 'x', 'quantity': '1', 'base_price_money': {'amount': 10000, 'currency': 'USD'}}]}})
        raw = square_client('write').create_invoice({'idempotency_key': 'i', 'invoice': {
            'location_id': 'L_DC', 'order_id': order.id, 'primary_recipient': {'customer_id': customer},
            'delivery_method': 'EMAIL', 'title': 'x', 'accepted_payment_methods': {'card': True},
            'payment_requests': [{'request_type': 'BALANCE', 'due_date': '2099-01-01'}]}})
        return make_invoice(self.account(), stage='sending', square_invoice_id=raw.id, square_order_id=order.id,
                            square_version=0)

    def test_constraint_hit_loses_no_money(self):
        """The check under the lock missed it: saved as an extra charge, audited, alerted."""
        invoice = self.queued_on_a_free_record()
        make_published(invoice.account)
        self.square.publish_in_dashboard(invoice.square_invoice_id)
        real = Invoice.objects.filter

        class Blind:
            def __init__(self, rows):
                self.rows = rows

            def exclude(self, **_):
                return self

            def exists(self):
                return False

        def filter_(*args, **options):
            return Blind(None) if set(options) >= {'account', 'is_open', 'is_extra'} else real(*args, **options)

        with patch.object(sync.Invoice.objects, 'filter', filter_):
            self.sync(invoice)
        self.assertEqual((invoice.is_extra, invoice.square_status), (True, 'UNPAID'))
        self.assertIn('mismatch', self.actions(invoice))
        self.assertIn('second open', ' '.join(str(message.body) for message in mail.outbox))


class PromotionTests(EngineCase):
    def test_from_every_stage(self):
        for stage in STAGES:
            with self.scratch(), self.subTest(stage):
                mail.outbox.clear()
                invoice = self.sent()
                Invoice.objects.filter(pk=invoice.pk).update(
                    stage=stage, square_status='', status='', is_open=False, snapshot_started_at=None)
                self.sync(invoice)
                self.assertEqual((invoice.stage, invoice.square_status, invoice.is_open), ('published', 'UNPAID', True))
                self.assertIn('promoted_by_sync', self.actions(invoice))
                self.assertEqual(any('Square shows it as sent' in message.subject for message in mail.outbox),
                                 stage != 'sending')
                self.assertEqual(invoice.lines.count(), 1)   # its frozen lines
                self.assertEqual(self.crm.records[MODULE][RECORD]['Square_Invoice_Status'], 'Unpaid')

    def test_a_draft_promotes_nothing(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', 'connection')
        self.process(invoice)
        self.sync(invoice)
        self.assertEqual(invoice.stage, 'sending')


class DeletedTests(EngineCase):
    def test_of_a_send(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', 'connection')
        self.process(invoice)
        with self.square._world():
            self.square._delete_invoice(invoice.square_invoice_id, {}, {})
        self.sync(invoice)
        self.assert_nothing_asks(invoice, 'draft_changed')

    def test_of_a_cleanup(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', '400:BAD_REQUEST')
        self.square.fail_next('delete_invoice', 'timeout', 'after')
        self.process(invoice)
        self.assertEqual(invoice.stage, 'cleanup')
        self.sync(invoice)
        self.assert_nothing_asks(invoice, 'square:BAD_REQUEST')

    def test_of_a_cleanup_that_is_faster(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', '400:BAD_REQUEST')
        self.square.fail_next('delete_invoice', 'timeout', 'after')
        self.process(invoice)
        square_id = invoice.square_invoice_id
        with patch.object(states, 'return_to_draft', side_effect=states.StageConflict):
            self.assertIsNotNone(sync.deleted(square_id))

    def test_of_a_mirror(self):
        square_id = self.hand_made(draft=True)
        mirror = sync.sync_invoice(square_id, reason='test')
        account = self.account()
        Invoice.objects.filter(pk=mirror.pk).update(account=account)
        with self.square._world():
            self.square._delete_invoice(square_id, {}, {})
        with self.captureOnCommitCallbacks(execute=True):
            sync.sync_invoice(square_id, reason='test')
        mirror.refresh_from_db()
        self.assertEqual((mirror.square_status, mirror.is_open, mirror.closed_at is not None), ('DELETED', False, True))
        self.assertEqual(sync.sync_invoice(square_id, reason='again').pk, mirror.pk)
        self.assertEqual(InvoiceAction.objects.filter(invoice=mirror, kind='status_changed').count(), 1)

    def test_of_a_sent_one(self):
        """It can not be deleted; our record of the money is kept."""
        invoice = make_published(self.account(), square_invoice_id='inv_9999')
        sync.sync_invoice('inv_9999', reason='test')
        invoice.refresh_from_db()
        self.assertEqual((invoice.stage, invoice.square_status, invoice.is_open), ('published', 'UNPAID', True))
        self.assertTrue(any('is not in Square' in message.subject for message in mail.outbox))

    def test_unknown_id(self):
        self.assertIsNone(sync.sync_invoice('inv_9999', reason='test'))
        self.assertIsNone(sync.deleted(''))

    def test_a_404_of_a_proxy_is_not_deleted(self):
        invoice = self.sent()
        self.square.fail_next('get_invoice', '404:')
        with self.assertRaises(SquareError):
            sync.sync_invoice(invoice.square_invoice_id, reason='test')
        invoice.refresh_from_db()
        self.assertEqual(invoice.square_status, 'UNPAID')


class MatchTests(EngineCase):
    def test_mirror(self):
        customer = self.customer(phone=PHONE)
        SquareCustomerLink.objects.create(environment='fake', party_key=f'zc:{CONTACT}', zoho_contact_id=CONTACT,
                                          origin='matched', square_customer_id=customer, state='active')
        square_id = self.hand_made(customer=customer)
        mirror = sync.sync_invoice(square_id, reason='test')
        self.assertEqual((mirror.source, mirror.stage, mirror.account, mirror.party_key, mirror.zoho_contact_id),
                         ('square_manual', 'imported', None, f'zc:{CONTACT}', CONTACT))
        self.assertEqual((mirror.total_cents, mirror.balance_due_cents, mirror.status, mirror.line_names),
                         (24900, 24900, 'Unpaid', ['Apostille by hand']))
        self.assertEqual((len(mirror.email_hash), len(mirror.phone_hash)), (64, 64))
        self.assertEqual((mirror.recipient_name, mirror.recipient_email, mirror.recipient_phone), ('', '', ''))
        self.assertNotIn(EMAIL, str(Invoice.objects.filter(pk=mirror.pk).values().get()))
        self.assertEqual(sync.sync_invoice(square_id, reason='again').pk, mirror.pk)
        self.assertEqual(Invoice.objects.count(), 1)

    def test_paid_and_refunded_by_hand(self):
        square_id = self.hand_made()
        payment = self.square.pay(square_id)
        self.square.refund(payment, 4900)
        mirror = sync.sync_invoice(square_id, reason='test')
        self.assertEqual((mirror.status, mirror.paid_net_cents, mirror.refunded_cents),
                         ('Partially Refunded', 20000, 4900))

    def test_two_workers_make_one_mirror(self):
        square_id = self.hand_made()
        raw = reader().get_invoice(square_id)
        first = sync._mirror(raw, None)
        self.assertEqual(sync._mirror(raw, None).pk, first.pk)

    def test_closed_long_ago_keeps_no_names(self):
        square_id = self.hand_made()
        self.square.pay(square_id)
        with self.square._world() as state:
            state['invoices'][square_id]['updated_at'] = '2025-01-01T00:00:00.000Z'
        self.assertEqual(sync.sync_invoice(square_id, reason='test').line_names, [])

    def test_foreign_metadata_is_hand_made(self):
        for value in ('', 'x', '00000000-0000-0000-0000-000000000000'):
            with self.scratch(), self.subTest(value):
                square_id = self.hand_made()
                with self.square._world() as state:
                    order = state['orders'][state['invoices'][square_id]['order_id']]
                    order['metadata'] = {'dcmn_invoice': value} if value else {}
                self.assertEqual(sync.sync_invoice(square_id, reason='test').source, 'square_manual')

    def test_without_an_order(self):
        square_id = self.hand_made()
        with self.square._world() as state:
            state['orders'].clear()
        mirror = sync.sync_invoice(square_id, reason='test')
        self.assertEqual((mirror.total_cents, mirror.line_names), (24900, []))

    def lost_answer(self):
        invoice = self.queued()
        self.square.fail_next('create_invoice', 'timeout', 'after')
        self.process(invoice)
        (square_id,) = self.world()['invoices']
        self.assertEqual(invoice.square_invoice_id, '')
        return invoice, square_id

    def test_webhook_before_the_answer(self):
        invoice, square_id = self.lost_answer()
        sync.sync_invoice(square_id, reason='invoice.created')
        invoice.refresh_from_db()
        self.assertEqual((invoice.square_invoice_id, invoice.stage, invoice.square_version), (square_id, 'sending', None))
        with self.later(seconds=20):
            self.process(invoice)
        self.assert_one_sent(invoice)

    def test_by_metadata(self):
        """Both answers were lost: the order says whose it is."""
        invoice, square_id = self.lost_answer()
        Invoice.objects.filter(pk=invoice.pk).update(square_order_id='')
        sync.sync_invoice(square_id, reason='invoice.created')
        invoice.refresh_from_db()
        self.assertEqual(invoice.square_invoice_id, square_id)
        self.assertTrue(invoice.square_order_id)

    def test_absorb(self):
        customer = self.customer()
        ids = [self.hand_made(customer=customer) for _ in range(3)]
        client = square_client('read')
        raws = [client.get_invoice(square_id) for square_id in ids]
        sync.absorb(raws + raws, client)
        self.assertEqual(Invoice.objects.filter(source='square_manual').count(), 3)
        self.square.calls.clear()
        sync.absorb(raws, client)
        self.assertEqual(self.ops(), [])   # nothing is new
        self.square.pay(ids[0])
        sync.absorb([client.get_invoice(ids[0])], client)
        self.assertEqual(Invoice.objects.get(square_invoice_id=ids[0]).status, 'Paid in Full')


class StrayTests(EngineCase):
    """A Square invoice of ours that our row does not wait for."""

    def stray(self, *, sent: bool, stage: str, generation: int = 1):
        invoice = self.queued()
        self.square.fail_next('create_invoice', 'timeout', 'after')
        self.process(invoice)
        (square_id,) = self.world()['invoices']
        if sent:
            self.square.publish_in_dashboard(square_id)
        values = {'stage': stage, 'square_order_id': '', 'generation': generation, 'lease_until': None}
        Invoice.objects.filter(pk=invoice.pk).update(**values)
        invoice.refresh_from_db()
        mail.outbox.clear()
        return invoice, square_id

    def test_draft_is_deleted(self):
        for stage, generation in (('building', 1), ('discarded', 1), ('queued', 2), ('building', 2)):
            with self.scratch(), self.subTest(stage=stage, generation=generation):
                invoice, square_id = self.stray(sent=False, stage=stage, generation=generation)
                self.assertIsNone(sync.sync_invoice(square_id, reason='test'))
                self.assertEqual(self.counts()[2], 0)
                invoice.refresh_from_db()
                self.assertEqual((invoice.stage, invoice.square_invoice_id), (stage, ''))
                self.assertTrue(any('stray invoice' in message.subject for message in mail.outbox))

    def test_draft_is_left_by_a_reader(self):
        invoice, square_id = self.stray(sent=False, stage='building')
        with override_settings(INVOICES_MODE='dry_run'):
            self.assertIsNone(sync.sync_invoice(square_id, reason='test'))
        self.assertEqual(self.counts()[2], 1)
        self.assertEqual(Invoice.objects.filter(source='square_manual').count(), 0)

    def test_draft_changed_meanwhile(self):
        _invoice, square_id = self.stray(sent=False, stage='building')
        self.square.fail_next('delete_invoice', '409:VERSION_MISMATCH')
        self.assertIsNone(sync.sync_invoice(square_id, reason='test'))
        self.assertIsNone(sync.sync_invoice(square_id, reason='test'))
        self.assertEqual(self.counts()[2], 0)

    def test_sent_one_of_this_generation_is_promoted(self):
        for stage in ('building', 'discarded'):
            with self.scratch(), self.subTest(stage):
                invoice, square_id = self.stray(sent=True, stage=stage)
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertEqual(sync.sync_invoice(square_id, reason='test').pk, invoice.pk)
                self.assert_one_sent(invoice)
                self.assertEqual(Invoice.objects.count(), 1)
                self.assertTrue(any('stray invoice' in message.subject for message in mail.outbox))

    def test_sent_one_of_an_older_generation_gets_its_own_row(self):
        for stage in ('building', 'queued'):
            with self.scratch(), self.subTest(stage):
                invoice, square_id = self.stray(sent=True, stage=stage, generation=2)
                with self.captureOnCommitCallbacks(execute=True):
                    row = sync.sync_invoice(square_id, reason='test')
                self.assertNotEqual(row.pk, invoice.pk)
                self.assertEqual((row.source, row.stage, row.account_id, row.is_extra, row.square_status, row.total_cents),
                                 ('dcmn', 'published', invoice.account_id, True, 'UNPAID', 10000))
                self.assertEqual(sync.sync_invoice(square_id, reason='again').pk, row.pk)
                invoice.refresh_from_db()
                self.assertEqual(invoice.stage, stage)
                self.assertEqual(self.crm.records[MODULE][RECORD]['Square_Balance_Due'], 100.0)

    def test_a_send_meets_the_stray_of_its_first_try(self):
        """The second try sees the real invoice of the first one and stops."""
        invoice, square_id = self.stray(sent=True, stage='building')
        choice = CustomerChoice(list(self.world()['customers'])[0])
        with self.assertRaises(ConfirmRefused):   # its own scan finds it: the draft is the sent invoice now
            self.draft(choice=choice, extra='A second copy')
        self.assert_one_sent(invoice)
        self.assertEqual(invoice.square_invoice_id, square_id)


class SignalTests(EngineCase):
    def paid(self, **settings):
        quote = make_quote_submission(zoho_record_id='6686316000033717016')
        self.crm.add('Get_A_Quote_Leads', id=quote.zoho_record_id, Client_Name='ZZ TEST Jane', Client_Email=EMAIL)
        self.record(RECORD, Quote_Request={'id': quote.zoho_record_id, 'name': 'Q'})
        with override_settings(**settings):
            invoice = self.sent()
            self.square.pay(invoice.square_invoice_id)
            with patch('billing.sync.crm_rules.evaluate') as evaluate:
                self.sync(invoice)
                self.sync(invoice)
        return evaluate

    def test_off_by_default(self):
        self.assertFalse(self.paid().called)
        self.assertEqual(ServiceSignal.objects.count(), 0)

    def test_on(self):
        evaluate = self.paid(INVOICES_EMIT_SIGNALS='on')
        signal = ServiceSignal.objects.get()
        self.assertEqual((signal.kind, evaluate.call_count), ('invoice_paid', 1))
        self.assertNotIn(EMAIL, str(signal.data))


class HelperTests(EngineCase):
    def test_public_host(self):
        for url, good in (('https://squareup.com/pay-invoice/x', True), ('https://app.squareup.com/x', True),
                          ('https://squareupsandbox.com/x', True), ('http://squareup.com/x', False),
                          ('https://squareup.com.evil.example/x', False), ('https://evilsquareup.com/x', False),
                          ('https://squareup.com@evil.example/', False), ('', False), ('https://[', False)):
            self.assertEqual(sync.public_host(url), good, url)

    def test_foreign_url_is_not_stored(self):
        invoice = self.sent()
        url = invoice.public_url
        with self.square._world() as state:
            state['invoices'][invoice.square_invoice_id] |= {'public_url': 'https://evil.example/', 'version': 9}
        self.sync(invoice)
        self.assertEqual(invoice.public_url, url)

    def test_moment_of(self):
        self.assertIsNone(sync.moment_of(''))
        self.assertIsNone(sync.moment_of('x'))
        self.assertIsNone(sync.moment_of('2026-99-99T00:00:00Z'))
        self.assertEqual(sync.moment_of('2026-12-01T00:00:00Z').year, 2026)

    def test_alert_daily(self):
        for _ in range(3):
            sync.alert_daily('kind', 'key', 's', 'b')
        self.assertEqual(len(mail.outbox), 1)

    def test_errors_go_up(self):
        invoice = self.sent()
        for op in ('get_invoice', 'get_order'):
            for _ in range(3):
                self.square.fail_next(op, 'timeout')
            with self.assertRaises(SquareTransient):
                sync.sync_invoice(invoice.square_invoice_id, reason='test')

    def test_rows_stay_in_their_environment(self):
        make_manual(square_invoice_id='inv_0001', environment='production')
        square_id = self.hand_made()
        self.assertEqual(square_id, 'inv_0001')
        self.assertEqual(sync.sync_invoice(square_id, reason='test').environment, 'fake')
        self.assertEqual(Invoice.objects.count(), 2)

    def test_account_of_another_record_is_not_touched(self):
        other = make_account()
        invoice = self.sent()
        self.assertNotEqual(invoice.account_id, other.pk)
        other.refresh_from_db()
        self.assertEqual(other.zoho_state, 'clean')

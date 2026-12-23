"""The jobs that heal: tick, reconcile, sweep, digest, purge (DESIGN §4.3, §2.1 retention)."""

import datetime as dt
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from billing import flags, rules, slots, sync
from billing.locations import CACHE_KEY
from billing.models import Invoice, InvoiceAction, InvoiceLine, OrderAccount, SquareCustomerLink, SquareEvent
from billing.square.client import client as square_client
from billing.square.types import SquareUnknown
from billing.tasks import nightly_sweep, process_invoice, purge_billing_pii, reconcile_invoices, tick
from billing.tasks import purge, reconcile as jobs
from billing.tests.engine_support import EMAIL, MODULE, RECORD, RECORD_2, EngineCase
from billing.tests.support import make_account, make_invoice, make_line, make_manual, make_published
from billing.types import CustomerChoice
from crm.testing import FakeResponse


def days_ago(days):
    return timezone.now() - dt.timedelta(days=days)


class JobCase(EngineCase):
    def run_job(self, job):
        with self.captureOnCommitCallbacks(execute=True):
            return job()

    def stale(self, **values):
        Invoice.objects.update(**({'last_synced_at': days_ago(1)} | values))

    def zoho(self, record_id=RECORD):
        return self.crm.records[MODULE][record_id]


class HealingTests(JobCase):
    def test_every_webhook_is_lost(self):
        """After reconcile and sweep Zoho equals Square."""
        invoice = self.sent(plan='deposit', cents=104500)
        choice = CustomerChoice(invoice.square_customer_id)
        self.record(RECORD_2)
        second = self.sent(RECORD_2, choice=choice, delivery='link')
        payment = self.square.pay(invoice.square_invoice_id)
        self.square.cancel_in_dashboard(second.square_invoice_id)
        manual = self.hand_made(customer=invoice.square_customer_id)
        self.square.emit(drop=())   # nothing is delivered
        self.stale()
        self.run_job(reconcile_invoices)
        invoice.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((invoice.status, second.status), ('Deposit Paid', 'Canceled'))
        self.assertEqual((self.zoho()['Square_Amount_Paid'], self.zoho()['Square_Balance_Due']), (522.5, 522.5))
        self.assertEqual(self.zoho(RECORD_2)['Square_Invoice_Status'], 'Canceled')

        # A closed one with a late refund, and one made by hand: the sweep.
        self.square.pay(invoice.square_invoice_id)
        self.stale()
        self.run_job(reconcile_invoices)
        self.square.refund(payment, 52250)
        self.stale(published_at=days_ago(3))
        self.run_job(nightly_sweep)
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.refunded_cents), ('Partially Refunded', 52250))
        self.assertEqual(self.zoho()['Square_Invoice_Status'], 'Partially Refunded')
        mirror = Invoice.objects.get(square_invoice_id=manual)
        self.assertEqual((mirror.source, mirror.status, mirror.last_synced_at is not None),
                         ('square_manual', 'Unpaid', True))

    def test_a_lost_field_in_zoho_is_written_again(self):
        self.sent()
        self.zoho()['Square_Balance_Due'] = 1.0
        self.run_job(nightly_sweep)
        self.assertEqual(self.zoho()['Square_Balance_Due'], 100.0)

    def test_zoho_write_that_failed(self):
        invoice = self.sent()
        self.square.pay(invoice.square_invoice_id)
        self.crm.fail[('PUT', MODULE)] = [FakeResponse(500)] * 9
        self.sync(invoice)
        self.assertEqual(self.zoho()['Square_Invoice_Status'], 'Unpaid')
        self.crm.fail.clear()
        with self.later(minutes=15):
            self.run_job(tick)
        self.assertEqual(self.zoho()['Square_Invoice_Status'], 'Paid in Full')

    def test_tick_reads_a_missing_link(self):
        invoice = self.sent()
        Invoice.objects.filter(pk=invoice.pk).update(public_url='', next_attempt_at=days_ago(1))
        self.run_job(tick)
        invoice.refresh_from_db()
        self.assertTrue(invoice.public_url)


class TickTests(JobCase):
    def test_flag_first(self):
        for job in (tick, reconcile_invoices, nightly_sweep, purge_billing_pii):
            with override_settings(INVOICES_ENABLED='off'), self.assertNumQueries(0):
                self.assertEqual(job(), 'skipped')

    def test_off(self):
        with override_settings(SQUARE_FAKE_ALLOWED=False):   # enabled, but the mode is off
            self.assertEqual((tick(), reconcile_invoices(), nightly_sweep()), ('off', 'off', 'off'))
        self.assertEqual(self.ops(), [])

    def test_flag_hash(self):
        cache.delete(flags.WORKER_HASH_KEY)
        tick()
        self.assertEqual(cache.get(flags.WORKER_HASH_KEY), flags.flag_hash())

    def test_mutex(self):
        for name, job in (('tick', tick), ('reconcile', reconcile_invoices), ('sweep', nightly_sweep)):
            cache.add(jobs.MUTEX_KEY.format(name=name), 1)
            self.assertEqual(job(), 'busy')
            cache.delete(jobs.MUTEX_KEY.format(name=name))

    def test_no_slot(self):
        with slots.take(), slots.take():
            self.assertEqual((tick(), reconcile_invoices(), nightly_sweep()), ('no_slot',) * 3)

    def test_old_drafts_are_discarded(self):
        draft = self.draft()
        with self.later(hours=23):
            tick()
        draft.refresh_from_db()
        self.assertEqual(draft.stage, 'building')
        with self.later(hours=25):
            tick()
        draft.refresh_from_db()
        self.assertEqual((draft.stage, draft.actions.last().data), ('discarded', {'code': 'stale'}))

    def test_what_is_due(self):
        rows = {stage: make_invoice(make_account(), stage=stage) for stage in (
            'queued', 'sending', 'cleanup', 'unknown', 'building', 'dry_run', 'discarded')}
        make_invoice(make_account(), stage='queued', environment='production')
        make_invoice(make_account(), stage='queued', lease_until=timezone.now() + dt.timedelta(seconds=60))
        make_invoice(make_account(), stage='queued', next_attempt_at=timezone.now() + dt.timedelta(seconds=60))
        make_published(next_attempt_at=None)
        link = make_published(next_attempt_at=timezone.now())
        with patch.object(jobs.process_invoice, 'delay') as process, patch.object(jobs.cleanup_invoice, 'delay') as clean:
            tick()
            tick()   # the rows are claimed
        self.assertEqual({call.args[0] for call in process.call_args_list},
                         {rows['queued'].pk, rows['sending'].pk, link.pk})
        self.assertEqual(process.call_count, 3)
        clean.assert_called_once_with(rows['cleanup'].pk)

    def test_batch(self):
        with patch.object(jobs, 'BATCH', 2), patch.object(jobs.process_invoice, 'delay') as process:
            for _ in range(3):
                make_invoice(make_account(), stage='queued')
            tick()
            self.assertEqual(process.call_count, 2)
            tick()
            self.assertEqual(process.call_count, 3)

    def test_reservations_and_square_down(self):
        SquareCustomerLink.objects.create(environment='fake', party_key='zc:1', zoho_contact_id='1', origin='created',
                                          state='creating', match_hash='x', body_sha256='y')
        SquareCustomerLink.objects.update(created_at=days_ago(1))
        for _ in range(3):
            self.square.fail_next('search_customers', 'timeout')
        with self.assertLogs('billing.tasks.reconcile', 'WARNING'):
            tick()
        self.assertEqual(SquareCustomerLink.objects.get().state, 'creating')
        tick()
        self.assertEqual(SquareCustomerLink.objects.get().state, 'gone')

    def test_tasks_give_the_slot_back(self):
        process_invoice(10 ** 6)
        with slots.take() as one, slots.take() as two:
            self.assertTrue(one and two)


class ReconcileTests(JobCase):
    def due(self):
        return set(jobs._stale_invoices().values_list('pk', flat=True))

    def test_which(self):
        now = timezone.now()
        fresh, old = now - dt.timedelta(minutes=5), now - dt.timedelta(minutes=31)
        expected = [
            make_published(last_synced_at=old), make_published(last_synced_at=None),
            make_published(is_open=False, published_at=now - dt.timedelta(hours=23),
                           last_synced_at=now - dt.timedelta(minutes=11)),
            make_published(is_open=False, refund_pending_cents=1, published_at=days_ago(400), last_synced_at=days_ago(2)),
            make_manual(make_account(), is_open=False, last_synced_at=None), make_manual(last_synced_at=old)]
        make_published(last_synced_at=fresh)
        make_published(is_open=False, published_at=days_ago(2), last_synced_at=days_ago(1))
        make_published(is_open=False, refund_pending_cents=1, published_at=days_ago(400),
                       last_synced_at=now - dt.timedelta(hours=23))
        make_published(environment='production', last_synced_at=old)
        make_manual(is_open=False, last_synced_at=None)
        make_invoice(make_account(), stage='sending', square_invoice_id='inv_x', is_open=True)
        self.assertEqual(self.due(), {row.pk for row in expected})

    def test_call_cap_and_cursor(self):
        """At most 40 calls in a run; the oldest first, so the next run goes on."""
        customer = self.customer()
        for number in range(30):
            self.hand_made(customer=customer, invoice_number=f'm{number}')
        client = square_client('read')
        sync.absorb(client.search_invoices(location_id='L_DC')[0], client)
        Invoice.objects.update(account=None, last_synced_at=days_ago(1))
        self.square.calls.clear()
        reconcile_invoices()
        self.assertLessEqual(len(self.square.calls), jobs.MAX_CALLS + 3)
        left = Invoice.objects.filter(last_synced_at__lt=timezone.now() - dt.timedelta(hours=1)).count()
        self.assertTrue(0 < left < 30)
        reconcile_invoices()
        self.assertEqual(Invoice.objects.filter(last_synced_at__lt=timezone.now() - dt.timedelta(hours=1)).count(), 0)

    def test_stops_on_429(self):
        for _ in range(3):
            self.sent_with_own_record()
        self.stale()
        self.square.calls.clear()
        self.square.fail_next('get_invoice', '429')
        self.square.fail_next('get_invoice', '429')
        self.square.fail_next('get_invoice', '429')
        with self.assertLogs('billing.tasks.reconcile', 'WARNING'):
            self.assertEqual(reconcile_invoices(), 'read 0')
        self.assertEqual(self.ops(), ['get_invoice'] * 3)

    def sent_with_own_record(self):
        number = Invoice.objects.count()
        record_id = f'66863160000337180{number:02}'
        self.record(record_id, contact='', Client_Email=f'c{number}@example.com', Phone_Number='')
        return self.sent(record_id, email=f'c{number}@example.com', phone='')

    def test_circuit(self):
        self.sent()
        self.stale()
        self.square.calls.clear()
        cache.set('billing:square:circuit', timezone.now().timestamp() + 60)
        self.assertEqual((reconcile_invoices(), self.ops()), ('read 0', []))

    def test_one_bad_invoice_does_not_block_the_line(self):
        first, second = self.sent_with_own_record(), self.sent_with_own_record()
        Invoice.objects.filter(pk=first.pk).update(last_synced_at=days_ago(2))
        Invoice.objects.filter(pk=second.pk).update(last_synced_at=days_ago(1))
        self.square.fail_next('get_invoice', '400:BAD_REQUEST')
        with self.assertLogs('billing.tasks.reconcile', 'WARNING'):
            self.assertEqual(reconcile_invoices(), 'read 2')
        self.assertEqual(self.due(), set())

    def test_unknown_is_not_read_while_the_circuit_is_open(self):
        make_invoice(self.account(), stage='unknown')
        cache.set('billing:square:circuit', timezone.now().timestamp() + 60)
        self.assertEqual(reconcile_invoices(), 'circuit')

    def test_attached_mirror_gets_its_exact_money(self):
        """The search of a scan has no payments; the first full read is within 10 minutes."""
        square_id = self.hand_made()
        payment = self.square.pay(square_id)
        self.square.refund(payment, 4900)
        client = square_client('read')
        sync.absorb([client.get_invoice(square_id)], client)
        with self.captureOnCommitCallbacks(execute=True):
            rules.attach(Invoice.objects.get(), self.account(), actor={'kind': 'staff'})
        self.run_job(reconcile_invoices)
        self.assertEqual((self.zoho()['Square_Amount_Paid'], self.zoho()['Square_Invoice_Status']),
                         (200.0, 'Partially Refunded'))


class SweepTests(JobCase):
    def test_finds_what_nobody_told_us(self):
        customer = self.customer()
        ids = [self.hand_made(customer=customer, location_id=place) for place in ('L_DC', 'L_VA')]
        self.assertEqual(self.run_job(nightly_sweep), 'done')
        self.assertEqual(set(Invoice.objects.values_list('square_invoice_id', flat=True)), set(ids))
        self.assertFalse(Invoice.objects.filter(last_synced_at=None).exists())
        self.assertIsNone(cache.get(jobs.SWEEP_KEY.format(environment='fake')))

    def test_180_days(self):
        customer = self.customer()
        old, new = self.hand_made(customer=customer), self.hand_made(customer=customer)
        with self.square._world() as state:
            state['invoices'][old] |= {'updated_at': '2025-01-01T00:00:00.000Z', '_sort': '2025-01-01T00:00:00.000Z'}
        nightly_sweep()
        self.assertEqual(list(Invoice.objects.values_list('square_invoice_id', flat=True)), [new])

    def test_continues_by_itself(self):
        customer = self.customer()
        for number in range(40):
            self.hand_made(customer=customer, invoice_number=f'm{number}')
        self.assertEqual(nightly_sweep(), 'more')
        self.assertLess(Invoice.objects.count(), 40)
        runs = 1
        while nightly_sweep() == 'more':
            runs += 1
            self.assertLess(runs, 20)
        self.assertEqual(Invoice.objects.filter(last_synced_at__isnull=False).count(), 40)
        with patch.object(jobs, '_sweep', return_value=10), patch.object(nightly_sweep, 'apply_async') as again, \
                override_settings(CELERY_TASK_ALWAYS_EAGER=False):
            nightly_sweep()
        again.assert_called_once_with(countdown=10)

    def test_unchanged_rows_are_not_read_again(self):
        self.hand_made()
        nightly_sweep()
        self.square.calls.clear()
        cache.clear()
        self.warm_zoho_token()
        nightly_sweep()
        self.assertNotIn('get_invoice', self.ops())

    def test_deleted_drafts_of_others(self):
        square_id = self.hand_made(draft=True)
        nightly_sweep()
        with self.square._world():
            self.square._delete_invoice(square_id, {}, {})
        with self.later(hours=24):
            nightly_sweep()
        self.assertEqual(Invoice.objects.get().square_status, 'DELETED')

    def test_our_send_is_left_alone(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', 'connection')
        self.process(invoice)
        nightly_sweep()
        invoice.refresh_from_db()
        self.assertEqual((invoice.stage, self.counts()[2]), ('sending', 1))

    def test_stray_is_removed(self):
        invoice = self.queued()
        self.square.fail_next('create_invoice', 'timeout', 'after')
        self.process(invoice)
        Invoice.objects.filter(pk=invoice.pk).update(stage='building', square_order_id='')
        nightly_sweep()
        self.assertEqual(self.counts()[2], 0)

    def test_square_down(self):
        with patch.object(self.square, 'request', side_effect=self._down), self.assertNoLogs(level='ERROR'):
            self.assertEqual(nightly_sweep(), 'more')
            state = cache.get(jobs.SWEEP_KEY.format(environment='fake'))
            self.assertEqual(state['failures'], 1)
            state['failures'] = jobs.SWEEP_FAILURES
            cache.set(jobs.SWEEP_KEY.format(environment='fake'), state)
            self.assertEqual(nightly_sweep(), 'done')   # Zoho and the digest still get their night
        self.assertTrue(any('did not finish' in message.subject for message in mail.outbox))

    @staticmethod
    def _down(op, *args, **options):
        raise SquareUnknown('TIMEOUT', op=op)

    def test_no_token_still_compares_zoho(self):
        self.sent()
        self.zoho()['Square_Balance_Due'] = 1.0
        self.square.fail_next('list_locations', '401')
        cache.delete(CACHE_KEY.format(environment='fake'))
        nightly_sweep()
        self.assertEqual(self.zoho()['Square_Balance_Due'], 100.0)

    def test_one_bad_invoice(self):
        customer = self.customer()
        for _ in range(2):
            self.hand_made(customer=customer)
        self.square.fail_next('get_invoice', '400:BAD_REQUEST')
        with self.assertLogs('billing.tasks.reconcile', 'WARNING'):
            self.assertEqual(nightly_sweep(), 'done')
        self.assertEqual(Invoice.objects.count(), 1)

    def test_one_bad_record_in_zoho(self):
        self.sent()
        with patch.object(jobs.zoho_sync, 'compare_account', side_effect=RuntimeError), \
                self.assertLogs('billing.tasks.reconcile', 'ERROR'):
            self.assertEqual(nightly_sweep(), 'done')


class DigestTests(JobCase):
    def test_sections(self):
        invoice = self.sent()
        self.square.pay(invoice.square_invoice_id)
        self.sync(invoice)
        yesterday = (timezone.now() - dt.timedelta(days=3)).date().isoformat()
        make_published(invoice_number='000777', requests=[
            {'type': 'BALANCE', 'due_date': yesterday, 'computed_cents': 10000, 'completed_cents': 0}])
        unknown = make_invoice(make_account(), stage='unknown')
        cleanup = make_invoice(make_account(), stage='cleanup')
        InvoiceAction.objects.create(kind='returned', invoice=cleanup, caller='system', data={'code': 'paused'})
        make_manual()
        SquareEvent.objects.create(event_id='evt-dead', environment='fake', event_type='invoice.updated', state='dead',
                                   error_code='TIMEOUT')
        blocked = make_account(zoho_state='blocked')
        text = jobs.digest_text()
        for part in (f'{invoice.ref} · $100.00 · Paid in Full', '#000777 · $100.00', unknown.ref, cleanup.ref, 'paused: 1',
                     'evt-dead: TIMEOUT', f'{blocked}: blocked', '100% of $100.00'):
            self.assertIn(part, text)
        self.assertNotIn(EMAIL, text)
        self.assertNotIn('Jane', text)

    def test_two_open_within_ten_minutes(self):
        now = timezone.now()
        first = make_published(square_created_at=now, email_hash='a' * 64)
        make_manual(square_created_at=now + dt.timedelta(minutes=9), email_hash='a' * 64, invoice_number='000999')
        make_manual(square_created_at=now + dt.timedelta(minutes=9), email_hash='b' * 64)
        make_manual(square_created_at=now + dt.timedelta(minutes=30), email_hash='a' * 64)
        (found,) = jobs._two_open(now - dt.timedelta(hours=24))
        self.assertIn(first.ref, found)
        self.assertIn('#000999', found)

    def test_empty_values_are_no_client(self):
        for _ in range(2):
            make_manual(square_created_at=timezone.now())
        self.assertEqual(jobs._two_open(days_ago(1)), [])

    def test_new_leads(self):
        self.sent()
        now = timezone.now().isoformat()
        self.crm.add('Leads', id='77', Email=EMAIL, Created_Time=now)
        self.crm.add('Leads', id='78', Email=EMAIL, Created_Time='2025-01-01T00:00:00+00:00')
        sent = Invoice.objects.filter(stage='published')
        (found,) = jobs._new_leads(sent, days_ago(1))
        self.assertIn('Lead 77', found)
        self.crm.fail[('GET', 'Leads')] = [FakeResponse(500)] * 5
        self.assertIn('not checked', jobs._new_leads(sent, days_ago(1))[0])

    def test_mail_once_a_day(self):
        mail.outbox.clear()
        with override_settings(INVOICES_NOTIFY_EMAILS='vlad@example.com'):
            jobs.send_digest()
            jobs.send_digest()
        (message,) = mail.outbox
        self.assertEqual(message.to, ['vlad@example.com'])
        with override_settings(INVOICES_NOTIFY_EMAILS='', OPS_ALERT_EMAILS=[], EMAIL_OFFICE_RECEIVER=[]):
            cache.clear()
            jobs.send_digest()

    def test_mail_that_fails_is_tried_again(self):
        with patch('billing.tasks.reconcile.EmailMessage.send', side_effect=OSError), self.assertLogs(level='ERROR'):
            jobs.send_digest()
        mail.outbox.clear()
        jobs.send_digest()
        self.assertEqual(len(mail.outbox), 1)

    def test_empty(self):
        self.assertIn('- none', jobs.digest_text())


class PurgeTests(JobCase):
    def closed(self, days, **fields):
        invoice = make_published(square_status='PAID', status='Paid in Full', is_open=False, closed_at=days_ago(days),
                                 recipient_phone='+12025550123', email_hash='e' * 64, **fields)
        make_line(invoice, note='for Jane')
        return invoice

    def test_closed_90_days(self):
        old, new = self.closed(91), self.closed(89)
        audit = InvoiceAction.objects.create(kind='send_confirmed', invoice=old, caller='panel', ip='10.0.0.1')
        InvoiceAction.objects.filter(pk=audit.pk).update(created_at=days_ago(95))
        self.assertEqual(purge_billing_pii(), 'cleared 1')
        old.refresh_from_db()
        self.assertEqual((old.recipient_name, old.recipient_email, old.recipient_phone), ('', '', ''))
        self.assertIsNotNone(old.pii_purged_at)
        self.assertEqual((old.email_hash, old.total_cents), ('e' * 64, 10000))   # hashes, ids and amounts stay
        self.assertEqual(InvoiceLine.objects.get(invoice=old).note, '')
        audit.refresh_from_db()
        self.assertIsNone(audit.ip)
        new.refresh_from_db()
        self.assertEqual(new.recipient_email, 'jane.doe@example.com')
        self.assertEqual(InvoiceLine.objects.get(invoice=new).note, 'for Jane')
        self.assertEqual(purge_billing_pii(), 'cleared 0')

    def test_abandoned_draft(self):
        rows = [make_invoice(stage='discarded', closed_at=days_ago(days)) for days in (3, 1)]
        dry = make_invoice(stage='dry_run', mode='dry_run', closed_at=days_ago(3))
        purge_billing_pii()
        for row in (*rows, dry):
            row.refresh_from_db()
        self.assertEqual([bool(row.recipient_email) for row in (*rows, dry)], [False, True, True])

    def test_open_is_kept(self):
        invoice = make_published(closed_at=days_ago(100))
        purge_billing_pii()
        invoice.refresh_from_db()
        self.assertTrue(invoice.recipient_email)

    def test_mirror_and_the_sweep_after_it(self):
        square_id = self.hand_made()
        self.square.pay(square_id)
        nightly_sweep()
        mirror = Invoice.objects.get()
        self.assertEqual(mirror.line_names, ['Apostille by hand'])
        Invoice.objects.filter(pk=mirror.pk).update(closed_at=days_ago(91))
        purge_billing_pii()
        payment = next(iter(self.world()['payments']))
        self.square.refund(payment, 100)
        cache.clear()
        self.warm_zoho_token()
        self.engine_setup_schema()
        nightly_sweep()
        mirror.refresh_from_db()
        self.assertEqual((mirror.line_names, mirror.refunded_cents), ([], 100))

    def test_our_purged_row_stays_clean_after_a_sync(self):
        invoice = self.sent()
        payment = self.square.pay(invoice.square_invoice_id)
        self.sync(invoice)
        Invoice.objects.filter(pk=invoice.pk).update(closed_at=days_ago(91))
        purge_billing_pii()
        self.square.refund(payment, 100)
        self.sync(invoice)
        self.assertEqual((invoice.recipient_name, invoice.recipient_email, invoice.refunded_cents), ('', '', 100))
        self.assertEqual(OrderAccount.objects.get(pk=invoice.account_id).refunded_cents, 100)

    def test_batches(self):
        for _ in range(3):
            self.closed(91)
        with patch.object(purge, 'BATCH', 2), patch.object(purge, 'BATCHES', 1):
            self.assertEqual(purge_billing_pii(), 'cleared 2')
        self.assertEqual(purge_billing_pii(), 'cleared 1')

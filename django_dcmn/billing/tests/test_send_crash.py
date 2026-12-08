"""The send job dies, times out or runs out of time at every boundary (DESIGN §2.4).

Whatever happens, the client gets one invoice or none, and our row says which.
"""

import datetime as dt
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.test import override_settings

from billing import customers, send
from billing.models import Invoice, InvoiceStep, SquareCustomerLink
from billing.square import fake
from billing.square.types import SquareUnknown
from billing.tasks import reconcile_invoices, tick
from billing.tests.engine_support import RECORD_2, EngineCase, Killed
from billing.types import CustomerChoice

STEPS = ('create_customer', 'create_order', 'create_invoice', 'publish_invoice')
READS = ('get_invoice', 'get_order', 'search_customers', 'search_invoices', 'list_locations')


class CrashCase(EngineCase):
    def dies(self, invoice, **how):
        with self.killed(**how), self.assertRaises(Killed):
            send.process(invoice.pk)
        invoice.refresh_from_db()

    def resume(self, invoice, *, minutes: float = 3, runs: int = 4) -> None:
        """The lease is over and the tick sends the job again."""
        for run in range(runs):
            for link in SquareCustomerLink.objects.all() if minutes >= 1 else ():   # the cache does not see later()
                cache.delete(customers.SENT_KEY.format(link_id=link.pk))
            with self.later(minutes=minutes + run):
                cache.delete('billing:square:circuit')
                cache.delete('billing:square:circuit:failures')
                (self.cleanup if invoice.stage == 'cleanup' else self.process)(invoice)
            if invoice.stage in ('published', 'building') and invoice.square_status:
                return


class KilledTests(CrashCase):
    def test_at_every_step(self):
        for op in STEPS:
            for when in ('before', 'after'):
                with self.scratch(), self.subTest(op=op, when=when):
                    invoice = self.queued()
                    self.dies(invoice, op=op, when=when)
                    self.assertEqual(send.process(invoice.pk), 'busy' if invoice.stage != 'published' else 'published')
                    self.resume(invoice)
                    self.assert_one_sent(invoice)
                    self.assertEqual(invoice.generation, 1)

    def test_at_every_call(self):
        """Every Square call of the happy path, reads too."""
        with self.scratch():
            invoice = self.queued()
            with self.killed() as seen:
                self.process(invoice)
            total = len(seen)
        self.assertGreater(total, 8)
        for call in range(1, total + 1):
            for when in ('before', 'after'):
                with self.scratch(), self.subTest(call=call, when=when):
                    invoice = self.queued()
                    self.dies(invoice, call=call, when=when)
                    self.resume(invoice)
                    self.assert_one_sent(invoice)

    def test_with_a_deposit_and_an_existing_profile(self):
        for op in STEPS[1:]:
            with self.scratch(), self.subTest(op):
                customer = self.customer()
                invoice = self.queued(plan='deposit', cents=104501, choice=CustomerChoice(customer))
                self.dies(invoice, op=op)
                self.resume(invoice)
                self.assert_one_sent(invoice)
                self.assertEqual([item['computed_cents'] for item in invoice.requests], [52251, 52250])

    def test_twice_in_a_row(self):
        invoice = self.queued()
        self.dies(invoice, op='create_order')
        with self.later(minutes=3), self.killed(op='create_invoice'), self.assertRaises(Killed):
            send.process(invoice.pk)
        self.resume(invoice, minutes=6)
        self.assert_one_sent(invoice)
        self.assertEqual(self.ops().count('create_order'), 2)   # the same key: the same order

    def test_between_the_answer_and_the_commit(self):
        """Square answered, the process died before our commit."""
        for name in ('order', 'invoice', 'publish'):
            with self.scratch(), self.subTest(name):
                invoice = self.queued()
                real = send._set

                def dying(step, **values):
                    if step.name == name and values.get('state') == 'ok':
                        raise Killed(name)
                    real(step, **values)

                with patch.object(send, '_set', dying), self.assertRaises(Killed):
                    send.process(invoice.pk)
                self.assertEqual(self.steps(invoice)[name], 'sent')
                self.resume(invoice)
                self.assert_one_sent(invoice)

    def test_in_the_cleanup(self):
        for op, when in (('get_invoice', 'before'), ('delete_invoice', 'before'), ('delete_invoice', 'after')):
            with self.scratch(), self.subTest(op=op, when=when):
                invoice = self.queued()
                self.square.fail_next('publish_invoice', '400:BAD_REQUEST')
                with self.later(seconds=0):
                    send.process(invoice.pk)   # the cleanup task is not run: no commit hook here
                invoice.refresh_from_db()
                self.assertEqual(invoice.stage, 'cleanup')
                with self.killed(op=op, when=when), self.assertRaises(Killed):
                    send.cleanup(invoice.pk)
                self.resume(invoice, runs=1)
                self.assert_nothing_asks(invoice, 'square:BAD_REQUEST')

    def test_window_over_while_dead(self):
        """Nobody gets a surprise invoice hours later."""
        for op in STEPS:
            for when in ('before', 'after'):
                with self.scratch(), self.subTest(op=op, when=when):
                    invoice = self.queued()
                    self.dies(invoice, op=op, when=when)
                    writes = [op_ for op_ in self.writes() if op_ in STEPS]
                    self.resume(invoice, minutes=40)
                    if (op, when) == ('publish_invoice', 'after'):
                        self.assert_one_sent(invoice)
                    else:
                        self.assert_nothing_asks(invoice, 'gave_up')
                    self.assertEqual([op_ for op_ in self.writes() if op_ in STEPS], writes)
                    self.assertNotIn('creating', [link[3] for link in self.links()])

    def test_a_crash_in_our_code(self):
        invoice = self.queued()
        with patch.object(send, '_compare_order', side_effect=RuntimeError('bug')), self.assertRaises(RuntimeError):
            send.process(invoice.pk)
        invoice.refresh_from_db()
        self.assertEqual((invoice.stage, invoice.lease_token, invoice.error_code), ('sending', '', 'crash'))
        with self.later(seconds=20):
            self.process(invoice)
        self.assert_one_sent(invoice)


class FaultTests(CrashCase):
    def test_every_write_every_fault(self):
        for op in STEPS:
            for kind in ('timeout', 'connection', '500', '429', '503:SERVICE_UNAVAILABLE'):
                for when in ('before', 'after'):
                    with self.scratch(), self.subTest(op=op, kind=kind, when=when):
                        invoice = self.queued()
                        self.square.fail_next(op, kind, when)
                        self.assertEqual(self.process(invoice), 'later')
                        self.assertEqual((invoice.stage, invoice.lease_token), ('sending', ''))
                        self.resume(invoice, minutes=0.2)
                        self.assert_one_sent(invoice)

    def test_step_states(self):
        for kind, when, state in (('timeout', 'before', 'unknown'), ('timeout', 'after', 'unknown'),
                                  ('connection', 'before', 'new'), ('429', 'before', 'new'),
                                  ('500', 'before', 'unknown')):
            with self.scratch(), self.subTest(kind=kind, when=when):
                invoice = self.queued()
                self.square.fail_next('create_order', kind, when)
                self.process(invoice)
                self.assertEqual(self.steps(invoice), {'order': state})

    def test_same_key_and_body_again(self):
        invoice = self.queued()
        for _ in range(3):
            self.square.fail_next('create_order', 'timeout', 'after')
        self.process(invoice)
        for minutes in (1, 3, 5):
            with self.later(minutes=minutes):
                cache.delete('billing:square:circuit')
                cache.delete('billing:square:circuit:failures')
                self.process(invoice)
        bodies = [call.json for call in self.square.calls if call.op == 'create_order']
        self.assertEqual(len(bodies), 4)
        self.assertTrue(all(body == bodies[0] for body in bodies))
        self.assert_one_sent(invoice)
        self.assertEqual(InvoiceStep.objects.get(invoice=invoice, name='order').attempts, 4)

    def test_publish_is_read_first(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', 'timeout', 'after')
        self.process(invoice)
        with self.later(seconds=20):
            self.process(invoice)
        self.assert_one_sent(invoice)
        self.assertEqual(self.ops().count('publish_invoice'), 1)

    def test_backoff(self):
        invoice, waits = self.queued(), []
        for attempt in range(6):
            with self.later(minutes=attempt * 4):
                cache.clear()
                self.warm_zoho_token()
                self.square.fail_next('create_order', '500')
                self.process(invoice)
                waits.append(round((invoice.next_attempt_at - send.timezone.now()).total_seconds()))
        self.assertEqual(waits, [5, 15, 60, 300, 600, 600])

    def test_reads_fail(self):
        for op in READS[:3]:
            with self.scratch(), self.subTest(op):
                invoice = self.queued()
                for _ in range(3):
                    self.square.fail_next(op, 'timeout')
                self.process(invoice)
                self.resume(invoice, minutes=0.5)
                self.assert_one_sent(invoice)

    def test_two_workers(self):
        invoice = self.queued()
        token = send._take_lease(invoice, ('queued', 'sending'))
        self.assertTrue(token)
        self.assertEqual(send.process(invoice.pk), 'busy')
        self.assertEqual(self.writes(), [])

    def test_lease_lost_in_the_middle(self):
        """A run that was too slow stops at its next write and leaves the row to the other one."""
        invoice = self.queued()
        real = self.square.request

        def request(op, *args, **options):
            answer = real(op, *args, **options)
            if op == 'create_order':
                Invoice.objects.filter(pk=invoice.pk).update(lease_token='other')
            return answer

        with patch.object(self.square, 'request', request):
            self.assertEqual(send.process(invoice.pk), 'conflict')
        invoice.refresh_from_db()
        self.assertEqual((invoice.stage, invoice.lease_token), ('sending', 'other'))
        self.assertNotIn('create_invoice', self.writes())
        self.resume(invoice)
        self.assert_one_sent(invoice)


class WindowTests(CrashCase):
    """30 minutes after the confirm only reads go on."""

    def test_nothing_in_square(self):
        invoice = self.queued()
        with self.later(minutes=31):
            self.assertEqual(self.process(invoice), 'building')
        self.assert_nothing_asks(invoice, 'gave_up')
        self.assertEqual(self.writes(), [])
        self.assertEqual(len(self.crm.note_titles('Apostille_Services', '6686316000033717001')), 1)

    def test_draft_in_square(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', '500')
        self.process(invoice)
        with self.later(minutes=31):
            self.process(invoice)
        self.assert_nothing_asks(invoice, 'gave_up')
        self.assertEqual(self.counts(), (1, 0, 0))

    def test_order_whose_answer_was_lost(self):
        """Found by the metadata of our generation; an order alone asks nobody for money."""
        invoice = self.queued()
        self.square.fail_next('create_order', 'timeout', 'after')
        self.process(invoice)
        with self.later(minutes=31):
            self.process(invoice)
        self.assert_nothing_asks(invoice, 'gave_up')
        self.assertEqual(self.ops().count('create_order'), 1)
        self.assertIn('search_orders', self.ops())

    def test_invoice_whose_answer_was_lost(self):
        invoice = self.queued()
        self.square.fail_next('create_invoice', 'timeout', 'after')
        self.process(invoice)
        with self.later(minutes=31):
            self.process(invoice)
        self.assert_nothing_asks(invoice, 'gave_up')
        self.assertEqual(self.ops().count('create_invoice'), 1)

    def test_square_is_down_then_unknown_then_resolved(self):
        cases = (('create_customer', 'building'), ('create_order', 'building'), ('create_invoice', 'cleanup'),
                 ('publish_invoice', 'published'))
        for op, end in cases:
            with self.scratch(), self.subTest(op):
                mail.outbox.clear()
                invoice = self.queued()
                self.square.fail_next(op, 'timeout', 'after')
                self.process(invoice)
                real = self.square.request

                def down(op_, *args, **options):
                    raise SquareUnknown('TIMEOUT', op=op_)

                self.square.request = down
                with self.later(minutes=31):
                    self.process(invoice)
                    self.assertEqual(invoice.stage, 'unknown')
                    self.assertTrue(any('not decided' in message.subject for message in mail.outbox))
                    # The record is blocked until it is known.
                    self.assertEqual(send.process(invoice.pk), 'busy')
                    self.assertEqual(send.resolve_unknown(invoice), 'unknown')
                del self.square.request
                self.assertEqual(self.square.request, real)
                with self.later(minutes=45):
                    cache.clear()
                    self.warm_zoho_token()
                    self.engine_setup_schema()
                    with self.captureOnCommitCallbacks(execute=True):
                        reconcile_invoices()
                    invoice.refresh_from_db()
                if end == 'published':
                    self.assert_one_sent(invoice)
                else:
                    self.assert_nothing_asks(invoice, 'gave_up')
                self.assertEqual(self.ops().count(op), 1)

    def test_resolver_waits_for_the_search(self):
        """A search shows a new object late: 2 minutes after the last try nothing is decided."""
        invoice = self.queued()
        self.square.fail_next('create_order', 'timeout')
        self.process(invoice)
        Invoice.objects.filter(pk=invoice.pk).update(stage='unknown')
        invoice.refresh_from_db()
        self.assertEqual(send.resolve_unknown(invoice), 'unknown')
        with self.later(minutes=3), self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(send.resolve_unknown(invoice), 'building')
        self.assertEqual(send.resolve_unknown(invoice), 'building')   # nothing to do

    def test_resolver_works_in_dry_run(self):
        invoice = self.queued()
        self.square.fail_next('create_invoice', 'timeout', 'after')
        self.process(invoice)
        Invoice.objects.filter(pk=invoice.pk).update(stage='unknown')
        invoice.refresh_from_db()
        with override_settings(INVOICES_MODE='dry_run'), self.later(minutes=3):
            self.assertEqual(send.resolve_unknown(invoice), 'cleanup')
            self.assertEqual(self.cleanup(invoice), 'cleanup')   # it waits for the mode
        self.assertEqual(self.cleanup(invoice), 'building')

    def test_alert_once_a_day(self):
        invoice = self.queued()
        self.square.fail_next('create_order', 'timeout')
        self.process(invoice)
        Invoice.objects.filter(pk=invoice.pk).update(stage='unknown')
        invoice.refresh_from_db()
        mail.outbox.clear()
        for _ in range(3):
            send.resolve_unknown(invoice)
        self.assertEqual(len(mail.outbox), 1)

    def test_mode_off_in_the_middle(self):
        invoice = self.queued()
        self.square.fail_next('create_invoice', 'timeout', 'after')
        self.process(invoice)
        with override_settings(INVOICES_MODE='dry_run'), self.later(minutes=3):
            self.process(invoice)
            self.assertEqual((invoice.stage, invoice.return_code), ('cleanup', 'mode_changed'))
        with self.later(minutes=5):
            self.cleanup(invoice)
        self.assert_nothing_asks(invoice, 'mode_changed')


class ReservationCrashTests(CrashCase):
    def test_lost_customer_is_used_after_the_window(self):
        invoice = self.queued()
        self.square.fail_next('create_customer', 'timeout', 'after')
        self.process(invoice)
        with self.later(minutes=31):
            self.process(invoice)
        self.assert_nothing_asks(invoice, 'gave_up')
        self.assertEqual(self.links(), [('zc:6686316000000900001', 'cus_0001', 'created', 'active', True)])

    def test_search_lag(self):
        """Too early to say: the reservation stays until the profile must be in the search."""
        self.square = fake.reset(search_lag_s=50)
        invoice = self.queued()
        self.square.fail_next('create_customer', 'timeout', 'after')
        self.process(invoice)
        link = SquareCustomerLink.objects.get()
        self.assertIsNone(customers.settle(link, send.square_client('read')))
        self.assertEqual(link.state, 'creating')
        with self.later(seconds=61):
            self.assertEqual(customers.settle(link, send.square_client('read')).id, 'cus_0001')

    def test_nothing_was_made(self):
        invoice = self.queued()
        self.square.fail_next('create_customer', 'timeout')
        self.process(invoice)
        cache.delete(customers.SENT_KEY.format(link_id=SquareCustomerLink.objects.get().pk))
        with self.later(minutes=31):
            self.process(invoice)
        self.assert_nothing_asks(invoice, 'gave_up')
        self.assertEqual([link[3] for link in self.links()], ['gone'])
        self.assertEqual(self.counts()[0], 0)

    def test_key_reused(self):
        invoice = self.queued()
        self.square.fail_next('create_customer', '400:IDEMPOTENCY_KEY_REUSED', 'after')
        self.process(invoice)
        with self.later(minutes=3):
            cache.clear()
            self.warm_zoho_token()
            self.process(invoice)
        self.assertEqual(self.counts()[0], 1)
        self.assertEqual(self.ops().count('create_customer'), 1)
        self.assertNotIn('creating', [link[3] for link in self.links()])

    def test_the_tick_settles_what_is_left(self):
        invoice = self.queued()
        self.square.fail_next('create_customer', 'timeout', 'after')
        self.process(invoice)
        Invoice.objects.filter(pk=invoice.pk).update(stage='building', lease_until=None)
        with self.later(minutes=5):
            tick()
        self.assertEqual([link[1:4] for link in self.links()], [('cus_0001', 'created', 'active')])

    def test_second_send_waits_for_the_reservation(self):
        self.square = fake.reset(search_lag_s=10 ** 6)
        first = self.queued()
        self.record(RECORD_2)
        second = self.queued(RECORD_2)
        self.square.fail_next('create_customer', 'timeout', 'after')
        self.process(first)
        self.assertEqual(self.process(second), 'later')
        self.assertEqual((second.stage, second.error_code), ('sending', 'wait'))
        with self.later(seconds=10):
            self.process(first)
        with self.later(seconds=20):
            self.process(second)
        self.assertEqual((first.stage, second.stage), ('published', 'published'))
        self.assertEqual(first.square_customer_id, second.square_customer_id)
        self.assertEqual(self.counts(), (1, 2, 2))
        self.assertEqual(self.ops().count('create_customer'), 2)   # one key


class TickTests(CrashCase):
    def test_crash_then_tick(self):
        """The lease ends and the tick brings the job back, without a person."""
        invoice = self.queued()
        self.dies(invoice, op='create_invoice')
        with self.later(seconds=60):
            tick()
            invoice.refresh_from_db()
            self.assertEqual(invoice.stage, 'sending')   # still leased
        with self.later(seconds=125), self.captureOnCommitCallbacks(execute=True):
            tick()
        self.assert_one_sent(invoice)

    def test_lost_task_then_tick(self):
        invoice = self.queued()
        with self.captureOnCommitCallbacks(execute=True):
            tick()
        invoice.refresh_from_db()
        self.assertEqual(invoice.stage, 'queued')   # the task of the confirm has 30 s
        with self.later(seconds=31), self.captureOnCommitCallbacks(execute=True):
            tick()
        self.assert_one_sent(invoice)

    def test_claim(self):
        invoice = self.queued()
        with self.later(seconds=31), patch('billing.tasks.reconcile.process_invoice.delay') as queued:
            tick()
            tick()
        queued.assert_called_once_with(invoice.pk)
        invoice.refresh_from_db()
        self.assertGreater(invoice.next_attempt_at, send.timezone.now() + dt.timedelta(minutes=4))

"""Applying webhook events: dispatch, refunds, order and replay, retries (DESIGN §4.2)."""

import datetime as dt
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from billing import events, rules
from billing.models import Invoice, SquareCustomerLink, SquareEvent
from billing.tasks import apply_square_event, tick
from billing.tests.engine_support import CONTACT, MODULE, RECORD, EngineCase
from billing.tests.test_webhook import webhook_settings


def make_event(event_type='invoice.updated', object_id='inv_0001', **fields) -> SquareEvent:
    number = SquareEvent.objects.count() + 1
    return SquareEvent.objects.create(**({
        'event_id': f'evt-{number}', 'environment': 'fake', 'event_type': event_type, 'object_id': object_id} | fields))


def well():
    for key in ('billing:square:circuit', 'billing:square:circuit:failures', 'billing:square:auth_failed'):
        cache.delete(key)


@webhook_settings
class EventCase(EngineCase):
    def apply(self, event):
        with self.captureOnCommitCallbacks(execute=True):
            result = events.apply(event)
        event.refresh_from_db()
        return result

    def life(self):
        """Every kind of event once; the Square status at the end."""
        invoice = self.sent(plan='deposit')
        self.square.pay(invoice.square_invoice_id)
        payment = self.square.pay(invoice.square_invoice_id)
        refund = self.square.refund(payment, 2500, status='PENDING')
        self.square.finish_refund(refund)
        return invoice

    def assert_end(self, invoice):
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.paid_gross_cents, invoice.refunded_cents, invoice.paid_net_cents),
                         ('Partially Refunded', 10000, 2500, 7500))
        zoho = self.crm.records[MODULE][RECORD]
        self.assertEqual((zoho['Square_Invoice_Status'], zoho['Square_Amount_Paid'], zoho['Square_Balance_Due']),
                         ('Partially Refunded', 75.0, 0.0))
        self.assertEqual(Invoice.objects.count(), 1)
        titles = self.crm.note_titles(MODULE, RECORD)
        self.assertEqual(len(titles), len(set(titles)))


class OrderTests(EventCase):
    def test_any_order_with_duplicates(self):
        for order in ('sent', 'reversed', 'random'):
            with self.scratch(), self.subTest(order):
                self.crm.notes.clear()
                invoice = self.life()
                self.deliver(self.square.emit(order=order, duplicate=True, seed=7))
                self.assert_end(invoice)
                self.assertFalse(SquareEvent.objects.exclude(state__in=('done', 'ignored')).exists())

    def test_replay_changes_nothing(self):
        invoice = self.life()
        self.deliver(self.square.emit())
        before = Invoice.objects.filter(pk=invoice.pk).values().get()
        actions = len(self.actions(invoice))
        for event in SquareEvent.objects.order_by('-pk'):
            self.assertIn(self.apply(event), ('done', 'ignored'))
        after = Invoice.objects.filter(pk=invoice.pk).values().get()
        for name in ('last_synced_at', 'snapshot_started_at', 'updated_at', 'public_url_at'):
            before.pop(name), after.pop(name)
        self.assertEqual(before, after)
        self.assertEqual(len(self.actions(invoice)), actions)

    def test_off_then_on(self):
        """A pause never loses a payment."""
        invoice = self.sent()
        self.square.emit()
        self.square.pay(invoice.square_invoice_id)
        with override_settings(INVOICES_ENABLED='off'):
            self.deliver(self.square.emit())
            self.assertEqual(apply_square_event(SquareEvent.objects.first().pk), 'skipped')
        self.assertEqual(set(SquareEvent.objects.values_list('state', flat=True)), {'new'})
        with self.captureOnCommitCallbacks(execute=True):
            tick()
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'Paid in Full')
        self.assertEqual(set(SquareEvent.objects.values_list('state', flat=True)), {'done'})

    def test_dry_run_applies_to_the_mirror(self):
        invoice = self.sent()
        self.square.emit()
        self.square.pay(invoice.square_invoice_id)
        writes = len(self.zoho_writes())
        with override_settings(INVOICES_MODE='dry_run'):
            self.deliver(self.square.emit())
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, len(self.zoho_writes())), ('Paid in Full', writes))

    def test_every_webhook_of_a_send(self):
        """They arrive during and after the send, also before the answer of CreateInvoice."""
        invoice = self.queued()
        real = self.square.request

        def request(op, *args, **options):
            answer = real(op, *args, **options)
            if op in ('create_customer', 'create_invoice', 'publish_invoice'):
                for item in self.square.emit():
                    self.client.generic('POST', '/api/square/webhook/', item.body, headers=item.headers,
                                        content_type='application/json')
                for event in SquareEvent.objects.filter(state='new'):
                    events.apply(event)
            return answer

        with patch.object(self.square, 'request', request):
            self.process(invoice)
        self.assert_one_sent(invoice)
        self.assertEqual(Invoice.objects.count(), 1)


class DispatchTests(EventCase):
    def test_unknown_types_are_ignored(self):
        for event_type in ('payment.updated', 'invoice.something', 'order.updated', 'customer.updated'):
            self.assertEqual(self.apply(make_event(event_type)), 'ignored')
        self.assertEqual(self.apply(make_event('invoice.updated', '')), 'ignored')
        self.assertEqual(self.ops(), [])

    def test_other_environment(self):
        event = make_event(environment='production')
        self.assertEqual((self.apply(event), event.error_code, self.ops()), ('ignored', 'environment', []))

    def test_unknown_hand_made_invoice(self):
        square_id = self.hand_made()
        self.assertEqual(self.apply(make_event('invoice.published', square_id)), 'done')
        self.assertEqual(Invoice.objects.get().source, 'square_manual')

    def test_deleted_mirror(self):
        square_id = self.hand_made(draft=True)
        self.deliver(self.square.emit())
        with self.square._world():
            self.square._delete_invoice(square_id, {}, {})
        self.deliver(self.square.emit())
        self.assertEqual(Invoice.objects.get().square_status, 'DELETED')

    def test_deleted_never_seen(self):
        self.assertEqual(self.apply(make_event('invoice.deleted', 'inv_9999')), 'done')
        self.assertEqual(Invoice.objects.count(), 0)

    def test_scheduled_charge_failed(self):
        invoice = self.sent()
        for _ in range(2):
            self.apply(make_event('invoice.scheduled_charge_failed', invoice.square_invoice_id))
        titles = self.crm.note_titles(MODULE, RECORD)
        self.assertEqual(sum('charge failed' in title for title in titles), 1)

    def test_customer_deleted(self):
        link = SquareCustomerLink.objects.create(environment='fake', party_key=f'zc:{CONTACT}', origin='matched',
                                                 square_customer_id='cus_1', state='active')
        self.apply(make_event('customer.deleted', 'cus_1'))
        link.refresh_from_db()
        self.assertEqual(link.state, 'gone')
        self.assertEqual(self.apply(make_event('customer.created', 'cus_2')), 'ignored')

    def test_merge(self):
        link = SquareCustomerLink.objects.create(environment='fake', party_key=f'zc:{CONTACT}', origin='matched',
                                                 square_customer_id='cus_1', state='active', is_primary=True)
        for event_type, object_id in (('customer.deleted', 'cus_1'), ('customer.created', 'cus_3')):
            self.apply(make_event(event_type, object_id, refs={'merge_from': ['cus_1'], 'merge_to': 'cus_3'}))
            link.refresh_from_db()
            self.assertEqual((link.state, link.merged_into), ('gone', 'cus_3'))
        # A late customer.deleted without the merge never wins over it.
        self.apply(make_event('customer.deleted', 'cus_1'))
        link.refresh_from_db()
        self.assertEqual(link.merged_into, 'cus_3')


class RefundTests(EventCase):
    def paid(self):
        invoice = self.sent()
        payment = self.square.pay(invoice.square_invoice_id)
        self.sync(invoice)
        self.square.emit()
        return invoice, payment

    def test_by_the_payment(self):
        invoice, payment = self.paid()
        self.square.refund(payment, 4000)
        (sent,) = [item for item in self.square.emit() if item.type == 'refund.created']
        self.deliver([sent])
        invoice.refresh_from_db()
        self.assertEqual(invoice.refunded_cents, 4000)
        # The order of a refund is its own return order, never the one of the invoice.
        self.assertNotEqual(SquareEvent.objects.get().refs['order_id'], invoice.square_order_id)

    def test_by_the_return_order(self):
        invoice, payment = self.paid()
        refund = self.square.refund(payment, 4000)
        back = self.world()['refunds'][refund]['order_id']
        for refs in ({'order_id': back}, {'order_id': back, 'payment_id': 'pay_9999'}):
            self.assertEqual(self.apply(make_event('refund.updated', refund, refs=refs)), 'done')
        invoice.refresh_from_db()
        self.assertEqual(invoice.refunded_cents, 4000)

    def test_not_ours(self):
        for refs in ({}, {'payment_id': 'pay_9999'}, {'order_id': 'ord_9999'}):
            self.assertEqual(self.apply(make_event('refund.created', 'ref_1', refs=refs)), 'ignored')

    def test_square_down(self):
        _invoice, payment = self.paid()
        for _ in range(3):
            self.square.fail_next('get_payment', 'timeout')
        self.assertEqual(self.apply(make_event('refund.created', 'x', refs={'payment_id': payment})), 'retry')

    def test_pending_completed_after_70_days_by_webhook(self):
        invoice, payment = self.paid()
        refund = self.square.refund(payment, 10000, status='PENDING')
        self.deliver(self.square.emit())
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.refund_pending_cents), ('Paid in Full', 10000))
        with self.later(days=70):
            self.square.finish_refund(refund)
            self.deliver([item for item in self.square.emit() if item.type == 'refund.updated'])
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.refund_pending_cents), ('Refunded', 0))


class RetryTests(EventCase):
    def fail(self, event, kind='timeout'):
        for _ in range(3):
            self.square.fail_next('get_invoice', kind)
        result = self.apply(event)
        with self.square._world() as state:
            state['faults'] = []
        well()
        return result

    def test_delays_then_dead(self):
        event, delays = make_event(), []
        for _ in range(6):
            self.assertEqual(self.fail(event), 'retry')
            delays.append(round((event.next_at - timezone.now()).total_seconds()))
        self.assertEqual([delay // 10 * 10 for delay in [value + 5 for value in delays]],
                         [30, 120, 600, 1800, 3600, 14400])
        self.assertEqual((event.attempts, event.error_code, event.lease_until), (6, 'TIMEOUT', None))
        with self.later(days=3, hours=1):
            self.assertEqual(self.fail(event), 'dead')
        self.assertTrue(any('could not be applied' in message.subject for message in mail.outbox))
        self.assertEqual(apply_square_event(event.pk), 'skipped')

    def test_replay_after_dead(self):
        invoice = self.sent()
        self.square.pay(invoice.square_invoice_id)
        event = make_event('invoice.payment_made', invoice.square_invoice_id, state='dead', attempts=20)
        with self.captureOnCommitCallbacks(execute=True):
            call_command('billing_replay', '--event', event.event_id, verbosity=0)
        event.refresh_from_db()
        invoice.refresh_from_db()
        self.assertEqual((event.state, invoice.status), ('done', 'Paid in Full'))

    def test_permanent_errors_are_tried_again_too(self):
        self.assertEqual(self.fail(make_event(), '400:BAD_REQUEST'), 'retry')

    def test_our_bug(self):
        with patch.object(events, '_dispatch', side_effect=KeyError('x')), self.assertLogs('billing.events', 'ERROR'):
            event = make_event()
            self.assertEqual((self.apply(event), event.error_code), ('retry', 'KeyError'))

    def test_open_circuit_costs_no_attempt(self):
        cache.set('billing:square:circuit', timezone.now().timestamp() + 60)
        event = make_event()
        self.assertEqual((self.apply(event), event.attempts), ('retry', 0))

    def test_lease(self):
        event = make_event(lease_until=timezone.now() + dt.timedelta(seconds=60), state='working')
        self.assertEqual((self.apply(event), self.ops()), ('busy', []))
        with self.later(seconds=61):
            self.assertEqual(self.apply(event), 'done')

    def test_worker_died(self):
        """`working` with a lease that is over: the tick takes it."""
        event = make_event(lease_until=timezone.now() - dt.timedelta(seconds=1), state='working')
        tick()
        event.refresh_from_db()
        self.assertEqual(event.state, 'done')

    def test_tick_claims(self):
        event = make_event(state='retry', next_at=timezone.now() - dt.timedelta(seconds=1))
        make_event(state='retry', next_at=timezone.now() + dt.timedelta(seconds=60))
        make_event(state='done')
        make_event(environment='production')
        with patch('billing.tasks.reconcile.apply_square_event.delay') as queued:
            tick()
            tick()
        queued.assert_called_once_with(event.pk)

    def test_broker_down_in_the_tick(self):
        make_event()
        with patch('billing.tasks.reconcile.apply_square_event.delay', side_effect=OSError), \
                self.assertLogs('billing.tasks.reconcile', 'ERROR'):
            tick()

    def test_task_flags(self):
        event = make_event()
        with override_settings(INVOICES_ENABLED='off'), self.assertNumQueries(0):
            self.assertEqual(apply_square_event(event.pk), 'skipped')
        self.assertEqual(apply_square_event(10 ** 6), 'skipped')

    def test_attached_hand_made_invoice_reaches_zoho(self):
        square_id = self.hand_made()
        self.deliver(self.square.emit())
        account = self.account()
        with self.captureOnCommitCallbacks(execute=True):
            rules.attach(Invoice.objects.get(), account, actor={'kind': 'staff'})
        self.square.pay(square_id)
        self.deliver(self.square.emit())
        self.assertEqual(self.crm.records[MODULE][RECORD]['Square_Amount_Paid'], 249.0)

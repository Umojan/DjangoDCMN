"""Races between two people, two workers, or both (DESIGN §2.5). They need the row locks of Postgres:

    TEST_POSTGRES_URL=postgres://… DJANGO_SETTINGS_MODULE=django_dcmn.settings_test \
        ../.venv/bin/python manage.py test billing --tag=postgres
"""

import threading
import time
from dataclasses import replace
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection, transaction
from django.test import tag
from django.utils import timezone

from billing import customers, locks, rules, send, sync
from billing.errors import ConfirmRefused
from billing.models import Invoice, SquareCustomerLink
from billing.square import fake
from billing.square.client import client as square_client
from billing.status import SquareFacts
from billing.tests.engine_support import (
    CONTACT, EMAIL, MODULE, NAME, OTHER_CONTACT, PHONE, RECORD, RECORD_2, EngineFixtures,
)
from billing.tests.support import BillingTransactionTestCase, make_manual, make_published, make_user
from billing.types import CustomerChoice

QUOTE = '6686316000033717016'
SLOW_S = 0.4   # time inside the locked part, so that the other one surely reaches the lock


@tag('postgres')
@skipUnless(connection.vendor == 'postgresql', 'row locks need Postgres (TEST_POSTGRES_URL)')
class RaceCase(EngineFixtures, BillingTransactionTestCase):
    def setUp(self):
        super().setUp()
        self.engine_fixtures()
        self.other = make_user('agent', username='CD')

    def confirm(self, draft, *, nonce='', user=None):
        user = user or draft.owner
        return send.confirm(draft, rev=draft.revision, role='manager', nonce=nonce or f'n{draft.pk}',
                            actor={'kind': 'staff', 'staff_user_id': user.pk, 'login': user.username})

    def queued(self, *args, **options):
        draft = self.draft(*args, **options)
        with patch.object(send, '_queue'):
            self.confirm(draft)
        draft.refresh_from_db()
        return draft

    def race(self, *calls):
        """Runs them at once, each on its own connection; results or exceptions in the order of `calls`."""
        barrier, results = threading.Barrier(len(calls)), [None] * len(calls)

        def run(index, call):
            try:
                barrier.wait(10)
                results[index] = call()
            except Exception as exc:
                results[index] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=item) for item in enumerate(calls)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
            self.assertFalse(thread.is_alive(), 'a deadlock, or it never ended')
        return results

    def new_world(self):
        self.square = fake.reset()
        SquareCustomerLink.objects.all().delete()
        Invoice.objects.update(stage='discarded', is_open=False, square_status='DELETED', square_invoice_id='',
                               square_order_id='')

    def confirms(self, *drafts):
        """Codes of confirms at once: both pass the checks before the locks, one waits at the lock."""
        real = send._frozen

        def slow(*args, **options):
            time.sleep(SLOW_S)
            return real(*args, **options)

        with patch.object(send, '_queue'), patch.object(send, '_frozen', slow):
            results = self.race(*(lambda draft=draft: self.confirm(draft) for draft in drafts))
        for result in results:
            self.assertIsInstance(result, (Invoice, ConfirmRefused), repr(result))
        return sorted(result.code if isinstance(result, ConfirmRefused) else result.stage for result in results)


class ConfirmRaceTests(RaceCase):
    def test_same_order(self):
        self.assertEqual(self.confirms(self.draft(), self.draft(user=self.other)), ['in_flight', 'queued'])
        self.assertEqual(Invoice.objects.filter(stage='queued').count(), 1)

    def test_same_order_five_people(self):
        drafts = [self.draft(user=make_user()) for _ in range(5)]
        self.assertEqual(self.confirms(*drafts), ['in_flight'] * 4 + ['queued'])

    def quote(self):
        self.crm.add('Get_A_Quote_Leads', id=QUOTE, Client_Name=NAME, Client_Email=EMAIL, Client_Phone=PHONE,
                     Name_of_Client={'id': CONTACT, 'name': NAME})

    def test_quote_and_its_child(self):
        self.quote()
        self.record(RECORD, Quote_Request={'id': QUOTE, 'name': 'Q'})
        drafts = self.draft(), self.draft(QUOTE, module='Get_A_Quote_Leads', user=self.other)
        self.assertEqual(self.confirms(*drafts), ['in_flight', 'queued'])

    def test_quote_and_an_order_of_the_copy_rules(self):
        """No lookup between them: the contact and the email hold them together."""
        self.quote()
        drafts = self.draft(), self.draft(QUOTE, module='Get_A_Quote_Leads', user=self.other)
        self.assertEqual(self.confirms(*drafts), ['in_flight', 'queued'])

    def test_contact_and_order(self):
        self.crm.add('Contacts', id=CONTACT, Full_Name=NAME, Email=EMAIL, Phone=PHONE)
        for _ in range(3):
            drafts = self.draft(), self.draft(CONTACT, module='Contacts', user=self.other)
            self.assertEqual(self.confirms(*drafts), ['in_flight', 'queued'])
            Invoice.objects.filter(stage='queued').update(stage='discarded')

    def test_contact_then_order_and_order_then_contact(self):
        self.crm.add('Contacts', id=CONTACT, Full_Name=NAME, Email=EMAIL, Phone=PHONE)
        for first, second in (((RECORD, MODULE), (CONTACT, 'Contacts')), ((CONTACT, 'Contacts'), (RECORD, MODULE))):
            mine = self.draft(first[0], module=first[1])
            theirs = self.draft(second[0], module=second[1], user=self.other)
            with patch.object(send, '_queue'):
                self.confirm(mine)
                with self.assertRaises(ConfirmRefused) as caught:
                    self.confirm(theirs)
            self.assertEqual(caught.exception.code, 'in_flight')
            Invoice.objects.filter(stage__in=('queued', 'building')).update(stage='discarded')

    def test_two_orders_of_one_client_are_free(self):
        self.record(RECORD_2)
        self.assertEqual(self.confirms(self.draft(), self.draft(RECORD_2, user=self.other)), ['queued', 'queued'])

    def test_double_click(self):
        draft = self.draft()
        twin = Invoice.objects.get(pk=draft.pk)
        real = send._frozen

        def slow(*args, **options):
            time.sleep(SLOW_S)
            return real(*args, **options)

        with patch.object(send, '_queue') as queue, patch.object(send, '_frozen', slow):
            results = self.race(lambda: self.confirm(draft, nonce='once'), lambda: self.confirm(twin, nonce='once'))
        self.assertEqual([result.stage for result in results if isinstance(result, Invoice)][0], 'queued')
        for result in results:
            self.assertTrue(isinstance(result, Invoice) or result.code in ('stale_draft', 'nonce_used'), repr(result))
        self.assertEqual(queue.call_count, 1)
        draft.refresh_from_db()
        self.assertEqual((draft.stage, draft.generation), ('queued', 1))
        self.assertEqual(self.confirm(draft, nonce='once').pk, draft.pk)   # the browser asks again

    def test_one_nonce_for_two_drafts(self):
        self.record(RECORD_2, contact=OTHER_CONTACT, Client_Email='x@example.com')
        drafts = self.draft(), self.draft(RECORD_2, email='x@example.com', phone='', user=self.other)
        with patch.object(send, '_queue'):
            results = self.race(*(lambda draft=draft: self.confirm(draft, nonce='same') for draft in drafts))
        codes = sorted(result.code if isinstance(result, ConfirmRefused) else result.stage for result in results)
        self.assertEqual(codes, ['nonce_used', 'queued'])

    def test_confirm_and_attach(self):
        """Both take the key locks first: no deadlock, and an attached open invoice is never overlooked."""
        for _ in range(3):
            draft = self.draft()
            manual = make_manual()
            with patch.object(send, '_queue'):
                confirmed, attached = self.race(
                    lambda: self.confirm(draft),
                    lambda: rules.attach(manual, draft.account, actor={'kind': 'staff'}))
            self.assertIsNone(attached)
            self.assertTrue(isinstance(confirmed, Invoice) or confirmed.code in ('scan_changed', 'need_extra'),
                            repr(confirmed))
            if isinstance(confirmed, Invoice):   # it was first: the precheck of the worker sees the attached one
                self.assertNotEqual(send.scan.view_for(draft, send.square_client('read')).fingerprint,
                                    confirmed.fingerprint)
            Invoice.objects.filter(pk=draft.pk).update(stage='discarded')
            Invoice.objects.filter(pk=manual.pk).update(account=None, square_status='DELETED', is_open=False)

    def test_locks_never_deadlock(self):
        keys = [f'em:{number}' for number in range(6)]

        def take(order):
            for _ in range(10):
                with transaction.atomic():
                    locks.hold(order)

        results = self.race(*(lambda order=order: take(order) for order in (
            keys, keys[::-1], keys[2:] + keys[:2], keys[3:], keys[:4])))
        self.assertEqual(results, [None] * 5)


class WorkerRaceTests(RaceCase):
    def test_two_workers_one_lease(self):
        for _ in range(3):
            invoice = self.queued()
            results = self.race(*[lambda: send.process(invoice.pk)] * 3)
            self.assertIn('published', results)
            self.assertEqual(sorted(set(results) - {'published'}), ['busy'] if 'busy' in results else [], results)
            self.assert_one_sent(invoice)
            self.new_world()

    def test_two_sends_new_client(self):
        """One reservation, one profile, also when Square's search is slow."""
        self.square = fake.reset(search_lag_s=10 ** 6)
        self.record(RECORD_2)
        first, second = self.queued(), self.queued(RECORD_2, user=self.other)
        results = self.race(lambda: send.process(first.pk), lambda: send.process(second.pk))
        self.assertEqual(set(results) - {'published', 'later'}, set(), results)
        for invoice in (first, second):
            invoice.refresh_from_db()
            if invoice.stage != 'published':
                send.process(invoice.pk)
                invoice.refresh_from_db()
            self.assertEqual(invoice.stage, 'published')
        self.assertEqual(first.square_customer_id, second.square_customer_id)
        self.assertEqual(self.counts()[0], 1)
        self.assertEqual(SquareCustomerLink.objects.filter(state='active').count(), 1)

    def test_two_sends_of_one_email_and_two_contacts(self):
        self.square = fake.reset(search_lag_s=10 ** 6)
        self.record(RECORD_2, contact=OTHER_CONTACT)
        first, second = self.queued(), self.queued(RECORD_2, user=self.other)
        self.race(lambda: send.process(first.pk), lambda: send.process(second.pk))
        for invoice in (first, second):
            send.process(invoice.pk)
            invoice.refresh_from_db()
        self.assertEqual(self.counts()[0], 1)
        sent, back = sorted((first, second), key=lambda invoice: invoice.stage, reverse=True)
        self.assertEqual((sent.stage, back.stage, back.return_code), ('published', 'building', 'customer_changed'))
        self.assertEqual([link.party_key for link in SquareCustomerLink.objects.all()], [sent.party_key])

    def test_two_contacts_pick_one_profile(self):
        """Both read that the profile is free: the lock of the profile lets one of them bind it."""
        one = self.customer()
        self.record(RECORD_2, contact=OTHER_CONTACT)
        first, second = (self.queued(record, user=user, choice=CustomerChoice(one))
                         for record, user in ((RECORD, self.user), (RECORD_2, self.other)))
        real = customers.other_parties

        def slow(*args):
            found = real(*args)
            time.sleep(SLOW_S)
            return found

        with patch.object(customers, 'other_parties', slow):
            results = self.race(*(lambda invoice=invoice: customers.resolve(invoice, square_client('write')).id
                                  for invoice in (first, second)))
        self.assertEqual(sorted(getattr(result, 'code', result) for result in results), [one, 'customer_changed'])
        self.assertEqual(SquareCustomerLink.objects.count(), 1)

    def test_a_profile_whose_create_answer_is_slow(self):
        """A picked profile that another client's CreateCustomer is making is not bound: the second send waits."""
        self.record(RECORD_2, contact=OTHER_CONTACT)
        first, results = self.queued(), {}
        real, made, go = self.square.request, threading.Event(), threading.Event()

        def request(op, *args, **options):
            answer = real(op, *args, **options)
            if op == 'create_customer':
                made.set()
                go.wait(20)
            return answer

        def run():
            try:
                results['first'] = send.process(first.pk)
            finally:
                connection.close()

        with patch.object(self.square, 'request', request):
            thread = threading.Thread(target=run)
            thread.start()
            try:
                self.assertTrue(made.wait(20))
                second = self.queued(RECORD_2, user=self.other,
                                     choice=CustomerChoice(next(iter(self.world()['customers']))))
                results['second'] = send.process(second.pk)
            finally:
                go.set()
                thread.join(30)
        self.assertEqual(results, {'first': 'published', 'second': 'later'})
        send.process(second.pk)
        second.refresh_from_db()
        self.assertEqual((second.return_code, SquareCustomerLink.objects.count()), ('customer_changed', 1))

    def test_worker_and_cleanup_of_one_row(self):
        invoice = self.queued()
        self.square.fail_next('publish_invoice', '400:BAD_REQUEST')
        with patch.object(send, '_queue_cleanup'):
            send.process(invoice.pk)
        results = self.race(*[lambda: send.cleanup(invoice.pk)] * 3)
        self.assertIn('building', results)
        self.assertEqual(set(results) - {'building', 'busy', 'skipped'}, set(), results)
        self.assert_nothing_asks(invoice, 'square:BAD_REQUEST')

    def test_publish_and_webhook(self):
        """The sync of a webhook promotes the row while the worker moves it."""
        for _ in range(3):
            invoice = self.queued()
            real = self.square.request
            published = threading.Event()

            def request(op, *args, **options):
                answer = real(op, *args, **options)
                if op == 'publish_invoice':
                    published.set()
                return answer

            def webhook():
                published.wait(10)
                square_id = Invoice.objects.get(pk=invoice.pk).square_invoice_id
                return sync.sync_invoice(square_id, reason='invoice.published').stage

            with patch.object(self.square, 'request', request):
                results = self.race(lambda: send.process(invoice.pk), webhook)
            self.assertEqual(results, ['published', 'published'])
            self.assert_one_sent(invoice)
            self.new_world()

    def test_cancel_and_payment_event(self):
        invoice = self.queued()
        send.process(invoice.pk)
        invoice.refresh_from_db()
        results = self.race(
            lambda: send.cancel(invoice, seen_version=invoice.square_version, seen_status='UNPAID', seen_paid_cents=0,
                                reason='x', actor={'kind': 'staff'}).pk,
            lambda: sync.sync_invoice(invoice.square_invoice_id, reason='webhook').pk)
        self.assertEqual(results, [invoice.pk, invoice.pk])
        sync.sync_invoice(invoice.square_invoice_id, reason='reconcile')
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'Canceled')


class SyncRaceTests(RaceCase):
    def facts(self, invoice, word, started):
        raw = replace(send.square_client('read').get_invoice(invoice.square_invoice_id), status=word)
        return SquareFacts(square_status=word, version=raw.version, started_at=started, total_cents=10000,
                           requests=tuple(vars(item) for item in raw.requests), payments=(), refunds=(),
                           number=raw.number, public_url='', title='', created_at=None, updated_at=None), raw

    def test_two_syncs_at_the_same_version(self):
        """The one that started later wins, whichever comes to the row first."""
        invoice = self.queued()
        send.process(invoice.pk)
        invoice.refresh_from_db()
        for number in range(6):
            base = timezone.now() + timedelta(minutes=number)
            early = self.facts(invoice, 'UNPAID', base)
            late = self.facts(invoice, 'PAID', base + timedelta(seconds=1))
            calls = [lambda: sync.apply_snapshot(Invoice.objects.get(pk=invoice.pk), *early),
                     lambda: sync.apply_snapshot(Invoice.objects.get(pk=invoice.pk), *late)]
            results = self.race(*(calls if number % 2 else calls[::-1]))
            self.assertFalse([result for result in results if isinstance(result, Exception)], results)
            invoice.refresh_from_db()
            self.assertEqual(invoice.square_status, 'PAID')

    def test_two_mirrors(self):
        square_id = self.hand_made()
        results = self.race(*[lambda: sync.sync_invoice(square_id, reason='x').pk] * 4)
        self.assertEqual(len(set(results)), 1, results)
        self.assertEqual(Invoice.objects.count(), 1)

    def test_second_open_on_one_record(self):
        """Two invoices of ours become open at once: no one is lost, one is an extra charge."""
        account = self.account()
        rows = []
        for _ in range(2):
            square_id = self.hand_made()
            order_id = self.in_square(square_id)['order_id']
            rows.append(make_published(account, square_invoice_id=square_id, square_order_id=order_id, is_open=False,
                                       square_status='', status='', square_version=0))
        results = self.race(*(lambda row=row: sync.sync_invoice(row.square_invoice_id, reason='x').pk for row in rows))
        self.assertEqual(sorted(results), sorted(row.pk for row in rows), results)
        self.assertEqual(sorted(Invoice.objects.filter(account=account).values_list('is_open', 'is_extra')),
                         [(True, False), (True, True)])

    def test_two_merges(self):
        for customer_id in ('cus_a', 'cus_b'):
            SquareCustomerLink.objects.create(environment='fake', party_key=f'zc:{CONTACT}', origin='matched',
                                              square_customer_id=customer_id, state='active')
        results = self.race(*[lambda: customers.apply_merge(['cus_a', 'cus_b'], 'cus_c')] * 4)
        self.assertEqual(results, [None] * 4)
        self.assertEqual(SquareCustomerLink.objects.filter(square_customer_id='cus_c').count(), 1)

    def test_primary_links_of_one_party(self):
        self.race(*(lambda name=name: customers._save_link(f'zc:{CONTACT}', '', name, origin='matched')
                    for name in ('cus_a', 'cus_b', 'cus_c')))
        self.assertEqual(SquareCustomerLink.objects.filter(is_primary=True).count(), 1)
        self.assertEqual(SquareCustomerLink.objects.count(), 3)

    def test_account_made_at_once(self):
        results = self.race(*[lambda: self.account().pk] * 4)
        self.assertEqual(len(set(results)), 1, results)

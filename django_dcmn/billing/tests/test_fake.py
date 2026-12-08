"""FakeSquare keeps the rules of the Square API that the app depends on (DESIGN §3.6, 01-square-api.md)."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings

from billing.square import fake, signature, transport
from billing.square.client import client
from billing.square.fake import Refused, usd
from billing.square.types import (SquareAuth, SquareConflict, SquareError, SquarePermanent, SquareTransient,
                                  SquareUnknown)
from billing.tests.support import BillingTestCase

NOW = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
HOOK = {'key': b'hook', 'url': 'https://example.com/api/square/webhook/'}


class FakeCase(BillingTestCase):
    def setUp(self):
        super().setUp()
        self.square = fake.reset(clock=lambda: NOW)
        self.api = client('write')

    def customer(self, **fields):
        return self.api.create_customer({'given_name': 'ZZ TEST', 'email_address': 'jane@example.com'} | fields)

    def order(self, customer_id='', *, key='', **fields):
        return self.api.create_order({'idempotency_key': key, 'order': {
            'location_id': 'L_DC', 'customer_id': customer_id, 'state': 'OPEN', 'line_items': [
                {'uid': 'l1', 'name': 'Apostille Service', 'quantity': '2', 'base_price_money': usd(5000)}]} | fields})

    def body(self, order, customer_id='', *, deposit=0, key='', **fields):
        requests = [{'request_type': 'BALANCE', 'due_date': '2026-12-18', 'tipping_enabled': False}]
        if deposit:
            requests.insert(0, {'request_type': 'DEPOSIT', 'due_date': '2026-12-07',
                                'fixed_amount_requested_money': usd(deposit)})
        return {'idempotency_key': key, 'invoice': {
            'location_id': 'L_DC', 'order_id': order.id, 'delivery_method': 'EMAIL', 'title': 'Apostille Service',
            'primary_recipient': {'customer_id': customer_id} if customer_id else None,
            'accepted_payment_methods': {'card': True}, 'payment_requests': requests} | fields}

    def draft(self, *, deposit=0, customer=None, **fields):
        customer = customer or self.customer()
        return self.api.create_invoice(self.body(self.order(customer.id), customer.id, deposit=deposit, **fields))

    def published(self, *, deposit=0, customer=None, **fields):
        draft = self.draft(deposit=deposit, customer=customer, **fields)
        return self.api.publish_invoice(draft.id, version=draft.version, key='')

    def read(self, invoice):
        return self.api.get_invoice(invoice.id)

    def assertRefused(self, code, call, *args, **kwargs):
        with self.assertRaises(SquareError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)


class CustomerTests(FakeCase):
    def test_create_does_not_dedupe_and_search_is_exact(self):
        first, second = self.customer(phone_number='+12025550100'), self.customer(reference_id='77')
        self.assertEqual((first.id, second.id, first.version), ('cus_0001', 'cus_0002', 0))
        self.assertEqual(self.api.search_customers(email='jane@example.com'), [first, second])
        self.assertEqual(self.api.search_customers(email='JANE@example.com'), [])
        self.assertEqual(self.api.search_customers(email='jane@example'), [])
        self.assertEqual(self.api.search_customers(reference_id='77'), [second])
        self.assertEqual(self.api.search_customers(email='jane@example.com', phone='+12025550100'), [first])
        self.assertEqual(self.api.search_customers(email='x@example.com', phone='+12025550100'), [])   # AND

    def test_phone_matches_other_spellings(self):
        made = self.square.make_customer(given_name='A', phone_number='2025550100')
        self.assertEqual([c.id for c in self.api.search_customers(phone='+12025550100')], [made])

    def test_pages(self):
        for number in range(205):
            self.square.make_customer(given_name=f'A{number}', email_address='many@example.com')
        self.assertEqual(len(self.api.search_customers(email='many@example.com')), 205)
        self.assertEqual(len([c for c in self.square.calls if c.op == 'search_customers']), 3)

    def test_values(self):
        for fields, code in (({'email_address': 'nope'}, 'INVALID_EMAIL_ADDRESS'),
                             ({'phone_number': '12'}, 'INVALID_PHONE_NUMBER'),
                             ({'given_name': 'x' * 301}, 'VALUE_TOO_LONG'),
                             ({'reference_id': 'x' * 101}, 'VALUE_TOO_LONG')):
            with self.subTest(fields):
                self.assertRefused(code, self.customer, **fields)
        self.assertRefused('BAD_REQUEST', self.api.create_customer, {'reference_id': '1'})

    def test_update_needs_the_version(self):
        made = self.customer()
        changed = self.api.update_customer(made.id, {'version': 0, 'phone_number': '+12025550100'})
        self.assertEqual((changed.version, changed.phone, changed.email), (1, '+12025550100', 'jane@example.com'))
        with self.assertRaises(SquareConflict) as caught:
            self.api.update_customer(made.id, {'version': 0, 'phone_number': '+12025550199'})
        self.assertEqual((caught.exception.code, caught.exception.http_status), ('CONFLICT', 409))

    def test_merge(self):
        a, b = self.customer(reference_id='77'), self.customer(phone_number='+12025550100')
        invoice = self.published(customer=b)
        merged = self.square.merge_customers(a.id, b.id)
        self.assertIsNone(self.api.get_customer(a.id))
        self.assertIsNone(self.api.get_customer(b.id))
        new = self.api.get_customer(merged)
        self.assertEqual((new.reference_id, new.phone), ('77', '+12025550100'))
        self.assertEqual(self.read(invoice).customer_id, merged)
        found, _ = self.api.search_invoices(location_id='L_DC', customer_id=merged)
        self.assertEqual([i.id for i in found], [invoice.id])
        self.assertEqual(self.api.search_orders(customer_id=merged, location_id='L_DC'), [])
        self.assertEqual(len(self.api.search_orders(customer_id=b.id, location_id='L_DC')), 1)
        events = [json.loads(hook.body) for hook in self.square.emit(**HOOK)
                  if hook.type.startswith('customer.') and b'"merge"' in hook.body]
        self.assertEqual([(e['type'], e['data']['id']) for e in events],
                         [('customer.created', merged), ('customer.deleted', a.id), ('customer.deleted', b.id)])
        for event in events:
            self.assertEqual(event['data']['object']['event_context']['merge'],
                             {'from_customer_ids': [a.id, b.id], 'to_customer_id': merged})


class OrderTests(FakeCase):
    def test_amounts_are_computed(self):
        order = self.order(line_items=[
            {'uid': 'l1', 'name': 'A', 'quantity': '2', 'base_price_money': usd(12500),
             'applied_discounts': [{'discount_uid': 'd1'}]},
            {'uid': 'l2', 'name': 'Government fee', 'quantity': '99', 'base_price_money': usd(800)}],
            discounts=[{'uid': 'd1', 'name': 'Follow-up 10%', 'type': 'FIXED_AMOUNT', 'scope': 'LINE_ITEM',
                        'amount_money': usd(2500)}])
        self.assertEqual(order.total_cents, 22500 + 79200)
        self.assertEqual([(l.uid, l.quantity, l.unit_cents, l.discount_cents, l.total_cents) for l in order.lines],
                         [('l1', '2', 12500, 2500, 22500), ('l2', '99', 800, 0, 79200)])
        self.assertEqual((order.state, order.version), ('OPEN', 0))

    def test_bankers_rounding_and_a_discount_never_below_zero(self):
        def line(cents, **discount):
            return self.api.calculate_order({'location_id': 'L_DC', 'line_items': [
                {'name': 'A', 'quantity': '1', 'base_price_money': usd(cents),
                 'applied_discounts': [{'discount_uid': 'd'}]}],
                'discounts': [{'uid': 'd', 'name': 'D', 'scope': 'LINE_ITEM'} | discount]}).lines[0]

        half = {'type': 'FIXED_PERCENTAGE', 'percentage': '50'}
        self.assertEqual([line(cents, **half).discount_cents for cents in (1, 3, 5, 101)], [0, 2, 2, 50])
        self.assertEqual(line(100, type='FIXED_AMOUNT', amount_money=usd(500)).total_cents, 0)

    def test_calculate_creates_nothing(self):
        self.api.calculate_order({'location_id': 'L_DC', 'line_items': [
            {'name': 'A', 'quantity': '1', 'base_price_money': usd(100)}]})
        self.assertEqual(self.square.store.load()['orders'], {})

    def test_values(self):
        line = {'name': 'A', 'quantity': '1', 'base_price_money': usd(100)}
        for fields in ({'location_id': 'L_OLD'}, {'location_id': 'L_X'}, {'reference_id': 'x' * 41}, {'line_items': []},
                       {'metadata': {'bad key': 'x'}}, {'metadata': {'k': ''}},
                       {'metadata': {str(n): 'x' for n in range(11)}},
                       {'line_items': [line | {'quantity': 1}]}, {'line_items': [line | {'quantity': '1.5'}]},
                       {'line_items': [line | {'quantity': '0'}]}, {'line_items': [line | {'name': 'x' * 513}]},
                       {'line_items': [line | {'base_price_money': {'amount': 1.5, 'currency': 'USD'}}]},
                       {'line_items': [line | {'base_price_money': {'amount': '100', 'currency': 'USD'}}]},
                       {'line_items': [line | {'uid': 'l'}, line | {'uid': 'l'}]}, {'state': 'COMPLETED'},
                       {'line_items': [line | {'applied_discounts': [{'discount_uid': 'x'}]}]},
                       {'discounts': [{'uid': 'd', 'name': 'D', 'type': 'FIXED_AMOUNT', 'amount_money': usd(1)}]}):
            with self.subTest(fields), self.assertRaises(SquarePermanent):
                self.order(**fields)

    def test_reads(self):
        a, b = self.order('cus_1', metadata={'dcmn_invoice': 'x'}), self.order('cus_2')
        self.assertEqual(self.api.get_order(a.id).metadata, {'dcmn_invoice': 'x'})
        self.assertEqual([o.id for o in self.api.batch_orders([b.id, 'ord_9', a.id])], [b.id, a.id])
        self.assertEqual([o.id for o in self.api.search_orders(customer_id='cus_1', location_id='L_DC')], [a.id])
        self.assertEqual(self.api.search_orders(customer_id='cus_1', location_id='L_VA'), [])

    def test_cancel(self):
        order = self.order()
        with self.assertRaises(SquareConflict):
            self.api.cancel_order(order.id, version=9, location_id='L_DC', key='k1')
        self.api.cancel_order(order.id, version=order.version, location_id='L_DC', key='k2')
        self.api.cancel_order(order.id, version=order.version, location_id='L_DC', key='k2')   # the first answer
        self.assertEqual(self.api.get_order(order.id).state, 'CANCELED')
        self.assertRefused('BAD_REQUEST', self.api.cancel_order, order.id, version=1, location_id='L_DC', key='k3')
        billed = self.draft()
        self.assertRefused('BAD_REQUEST', self.api.cancel_order, billed.order_id, version=0, location_id='L_DC',
                           key='k4')


class IdempotencyTests(FakeCase):
    def test_same_key(self):
        first = self.customer(idempotency_key='k')
        self.assertEqual(self.customer(idempotency_key='k'), first)
        self.assertRefused('IDEMPOTENCY_KEY_REUSED', self.customer, idempotency_key='k', given_name='Other')
        self.assertRefused('IDEMPOTENCY_KEY_REUSED', self.order, key='k')   # another endpoint
        self.assertEqual(len(self.api.search_customers(email='jane@example.com')), 1)
        order = self.order(key='o')
        self.assertEqual(self.order(key='o'), order)
        body = self.body(order, first.id, key='i')
        invoice = self.api.create_invoice(body)
        self.assertEqual(self.api.create_invoice(body), invoice)
        shown = self.api.publish_invoice(invoice.id, version=0, key='p')
        self.assertEqual(self.api.publish_invoice(invoice.id, version=0, key='p'), shown)
        self.assertRefused('IDEMPOTENCY_KEY_REUSED', self.api.publish_invoice, invoice.id, version=1, key='p')
        self.assertEqual(len(self.square.store.load()['invoices']), 1)

    def test_without_a_key_every_call_is_new(self):
        self.assertNotEqual(self.order(), self.order())

    def test_a_refused_call_does_not_use_up_its_key(self):
        self.assertRefused('INVALID_EMAIL_ADDRESS', self.customer, idempotency_key='k', email_address='nope')
        self.customer(idempotency_key='k')

    def test_lengths(self):
        order, customer = self.order(key='x' * 192), self.customer()
        self.assertRefused('VALUE_TOO_LONG', self.order, key='x' * 193)
        self.assertRefused('VALUE_TOO_LONG', self.api.create_invoice, self.body(order, customer.id, key='x' * 129))
        invoice = self.api.create_invoice(self.body(order, customer.id, key='x' * 128))
        self.assertRefused('VALUE_TOO_LONG', self.api.publish_invoice, invoice.id, version=0, key='y' * 129)
        self.assertRefused('VALUE_TOO_LONG', client('ops').create_subscription, {
            'idempotency_key': 'x' * 46, 'subscription': {'name': 'n', 'event_types': ['a'], 'notification_url': 'u'}})


class DraftTests(FakeCase):
    def test_a_draft(self):
        customer = self.customer(family_name='Doe', phone_number='+12025550100')
        invoice = self.draft(customer=customer, deposit=3333)
        self.assertEqual((invoice.id, invoice.version, invoice.status, invoice.number, invoice.public_url),
                         ('inv_0001', 0, 'DRAFT', '000001', ''))
        self.assertEqual((invoice.customer_id, invoice.recipient_name, invoice.recipient_email,
                          invoice.recipient_phone),
                         (customer.id, 'ZZ TEST Doe', 'jane@example.com', '+12025550100'))
        self.assertEqual([(r.type, r.due_date, r.computed_cents, r.completed_cents) for r in invoice.requests],
                         [('DEPOSIT', '2026-12-07', 3333, 0), ('BALANCE', '2026-12-18', 6667, 0)])
        self.assertEqual(invoice.timezone, 'America/New_York')
        self.assertEqual({name for name, on in invoice.methods.items() if on}, {'card'})

    def test_percentage_is_bankers_rounded(self):
        customer = self.customer()
        order = self.order(line_items=[{'name': 'A', 'quantity': '1', 'base_price_money': usd(10001)}])
        body = self.body(order, customer.id, deposit=1)
        del body['invoice']['payment_requests'][0]['fixed_amount_requested_money']
        body['invoice']['payment_requests'][0]['percentage_requested'] = '50'
        self.assertEqual([r.computed_cents for r in self.api.create_invoice(body).requests], [5000, 5001])

    def test_one_invoice_per_open_order(self):
        invoice = self.draft()
        order = self.api.get_order(invoice.order_id)
        self.assertRefused('BAD_REQUEST', self.api.create_invoice, self.body(order, invoice.customer_id))
        for state in ('DRAFT', 'CANCELED'):
            other = self.order(state='DRAFT' if state == 'DRAFT' else 'OPEN')
            if state == 'CANCELED':
                self.api.cancel_order(other.id, version=0, location_id='L_DC', key='c')
            self.assertRefused('BAD_REQUEST', self.api.create_invoice, self.body(other, invoice.customer_id))

    def test_values(self):
        customer = self.customer()
        balance = {'request_type': 'BALANCE', 'due_date': '2026-12-18'}
        deposit = {'request_type': 'DEPOSIT', 'due_date': '2026-12-07', 'fixed_amount_requested_money': usd(100)}
        for fields in ({'location_id': 'L_VA'}, {'delivery_method': 'SMS'}, {'accepted_payment_methods': {}},
                       {'accepted_payment_methods': {'card': False}}, {'title': ''}, {'title': 'x' * 256},
                       {'payment_requests': []}, {'payment_requests': [deposit]},
                       {'payment_requests': [balance, deposit]},
                       {'payment_requests': [balance, balance]}, {'payment_requests': [balance | {'due_date': 'soon'}]},
                       {'payment_requests': [{'request_type': 'BALANCE'}]},
                       {'payment_requests': [balance | {'fixed_amount_requested_money': usd(10000)}]},
                       {'payment_requests': [deposit | {'percentage_requested': '50'}, balance]},
                       {'payment_requests': [deposit | {'fixed_amount_requested_money': usd(10000)}, balance]},
                       {'payment_requests': [balance | {'automatic_payment_source': 'CARD_ON_FILE'}]},
                       {'payment_requests': [deposit, balance],
                        'accepted_payment_methods': {'card': True, 'buy_now_pay_later': True}},
                       {'primary_recipient': {'customer_id': 'cus_9'}}):
            with self.subTest(fields), self.assertRaises(SquarePermanent):
                self.draft(customer=customer, **fields)
        self.draft(customer=customer, accepted_payment_methods={'buy_now_pay_later': True})
        self.draft(customer=customer, invoice_number='A-1')
        self.assertRefused('BAD_REQUEST', self.draft, customer=customer, invoice_number='A-1')
        nobody = self.customer(email_address='', family_name='X')
        self.assertRefused('BAD_REQUEST', self.draft, customer=nobody)

    def test_tipping_only_on_the_last_request(self):
        requests = [{'request_type': 'DEPOSIT', 'due_date': '2026-12-07', 'tipping_enabled': False,
                     'fixed_amount_requested_money': usd(100)}, {'request_type': 'BALANCE', 'due_date': '2026-12-18'}]
        with self.assertRaises(SquarePermanent) as caught:
            self.draft(payment_requests=requests)
        self.assertEqual(caught.exception.field, 'invoice.payment_requests[0].tipping_enabled')

    def test_what_needs_a_plan(self):
        item = {'request_type': 'INSTALLMENT', 'due_date': '2026-12-18'}
        for fields in ({'custom_fields': [{'label': 'a', 'value': 'b'}]}, {'payment_requests': [item, item]}):
            with self.assertRaises(SquarePermanent) as caught:
                self.draft(**fields)
            self.assertEqual((caught.exception.http_status, caught.exception.code),
                             (403, 'MERCHANT_SUBSCRIPTION_NOT_FOUND'))

    def test_the_recipient_is_a_snapshot(self):
        invoice = self.draft()
        self.square.edit_customer(invoice.customer_id, email_address='new@example.com')
        self.assertEqual(self.read(invoice).recipient_email, 'jane@example.com')
        self.square.edit_draft(invoice.id, customer_id=invoice.customer_id)
        self.assertEqual((self.read(invoice).recipient_email, self.read(invoice).version), ('new@example.com', 1))

    def test_delete(self):
        invoice = self.draft()
        with self.assertRaises(SquareConflict):
            self.api.delete_invoice(invoice.id, version=5)
        self.api.delete_invoice(invoice.id, version=0)
        self.assertIsNone(self.read(invoice))
        self.assertEqual(self.api.search_invoices(location_id='L_DC')[0], [])
        self.assertEqual(self.api.get_order(invoice.order_id).state, 'CANCELED')
        self.assertRefused('NOT_FOUND', self.api.delete_invoice, invoice.id, version=0)
        shown = self.published()
        self.assertRefused('BAD_REQUEST', self.api.delete_invoice, shown.id, version=shown.version)

    def test_edits_by_somebody_else(self):
        invoice = self.draft(deposit=5000)
        self.square.edit_draft(invoice.id, title='Other')
        self.assertEqual((self.read(invoice).title, self.read(invoice).version), ('Other', 1))
        self.square.edit_draft(invoice.id, lines=[('Other', 1, 10000)])   # the same total
        self.assertEqual(self.api.get_order(invoice.order_id).lines[0].name, 'Other')
        self.assertEqual([r.computed_cents for r in self.read(invoice).requests], [5000, 5000])
        self.square.edit_draft(invoice.id, lines=[('Other', 1, 12000)])
        self.assertEqual([r.computed_cents for r in self.read(invoice).requests], [5000, 7000])
        self.assertEqual([r.uid for r in self.read(invoice).requests], [r.uid for r in invoice.requests])
        with self.assertRaises(SquareConflict):
            self.api.publish_invoice(invoice.id, version=0, key='p')


class PublishTests(FakeCase):
    def test_publish(self):
        invoice = self.published()
        self.assertEqual((invoice.version, invoice.status), (1, 'UNPAID'))
        self.assertEqual(invoice.public_url, 'https://squareupsandbox.com/pay-invoice/inv_0001')
        self.assertRefused('BAD_REQUEST', self.api.publish_invoice, invoice.id, version=1, key='again')

    def test_version(self):
        draft = self.draft()
        with self.assertRaises(SquareConflict) as caught:
            self.api.publish_invoice(draft.id, version=1, key='p')
        self.assertEqual((caught.exception.code, caught.exception.http_status), ('VERSION_MISMATCH', 409))

    def test_email_needs_an_email(self):
        customer = self.customer(email_address='', phone_number='+12025550100')
        draft = self.draft(customer=customer)
        self.assertRefused('BAD_REQUEST', self.api.publish_invoice, draft.id, version=0, key='p')
        self.assertEqual(self.published(customer=customer, delivery_method='SHARE_MANUALLY').status, 'UNPAID')

    def test_a_recipient_is_needed(self):
        draft = self.api.create_invoice(self.body(self.order()))
        self.assertRefused('BAD_REQUEST', self.api.publish_invoice, draft.id, version=0, key='p')

    def test_a_due_date_of_yesterday_in_the_office(self):
        draft = self.draft(payment_requests=[{'request_type': 'BALANCE', 'due_date': '2026-12-04'}])
        self.square.advance(hours=13)   # 04:00 UTC, still 23:00 of the 4th in New York
        self.api.publish_invoice(draft.id, version=0, key='p')
        late = self.draft(payment_requests=[{'request_type': 'BALANCE', 'due_date': '2026-12-04'}])
        self.square.advance(hours=1)
        self.assertRefused('BAD_REQUEST', self.api.publish_invoice, late.id, version=0, key='q')

    def test_the_link_may_come_later(self):
        self.square.url_delay_s = 10
        invoice = self.published()
        self.assertEqual((invoice.status, invoice.public_url, self.read(invoice).public_url), ('UNPAID', '', ''))
        self.square.advance(seconds=10)
        self.assertNotEqual(self.read(invoice).public_url, '')

    def test_scheduled(self):
        invoice = self.published(scheduled_at='2026-12-10T15:00:00.000Z')
        self.assertEqual((invoice.status, invoice.public_url), ('SCHEDULED', ''))
        self.assertEqual(self.api.cancel_invoice(invoice.id, version=1).status, 'CANCELED')

    def test_published_in_the_dashboard(self):
        draft = self.draft()
        self.square.publish_in_dashboard(draft.id)
        self.assertEqual(self.read(draft).status, 'UNPAID')
        with self.assertRaises(SquareConflict):
            self.api.publish_invoice(draft.id, version=0, key='p')


class SearchTests(FakeCase):
    def test_one_location_one_customer(self):
        mine, other = self.published(), self.published(customer=self.customer(given_name='B'))
        found, _ = self.api.search_invoices(location_id='L_DC', customer_id=mine.customer_id)
        self.assertEqual([i.id for i in found], [mine.id])
        self.assertEqual(self.api.search_invoices(location_id='L_VA')[0], [])
        manual = self.square.make_manual(mine.customer_id, location_id='L_VA')
        self.assertEqual([i.id for i in self.api.search_invoices(location_id='L_VA', customer_id=mine.customer_id)[0]],
                         [manual])
        for filters in ({}, {'location_ids': ['L_DC', 'L_VA']},
                        {'location_ids': ['L_DC'], 'order_ids': [other.order_id]},
                        {'location_ids': ['L_DC'], 'customer_ids': ['a', 'b']}):
            status, _ = self.square.handle('POST', '/v2/invoices/search', json={'query': {'filter': filters}})
            self.assertEqual(status, 400)
        for limit, wanted in ((200, 200), (201, 400), (0, 400)):
            status, _ = self.square.handle('POST', '/v2/invoices/search', json={
                'query': {'filter': {'location_ids': ['L_DC']}}, 'limit': limit})
            self.assertEqual(status, wanted)

    def test_newest_first_by_publish_date(self):
        old_draft = self.draft()
        self.square.advance(days=1)
        second = self.published()
        self.assertEqual([i.id for i in self.api.search_invoices(location_id='L_DC')[0]], [second.id, old_draft.id])
        self.square.advance(days=1)
        self.api.publish_invoice(old_draft.id, version=0, key='p')
        self.assertEqual([i.id for i in self.api.search_invoices(location_id='L_DC')[0]], [old_draft.id, second.id])
        since = self.square.now() - timedelta(hours=1)
        self.assertEqual([i.id for i in self.api.search_invoices(location_id='L_DC', stop_before=since)[0]],
                         [old_draft.id])

    def test_cursor(self):
        made = [self.square.make_manual(self.customer().id) for _ in range(5)]
        seen, cursor, pages = [], '', 0
        while True:
            found, cursor = self.api.search_invoices(location_id='L_DC', limit=2, cursor=cursor)
            seen, pages = seen + [i.id for i in found], pages + 1
            if not cursor:
                break
        self.assertEqual((seen, pages), (made[::-1], 3))
        self.assertRefused('INVALID_CURSOR', self.api.search_invoices, location_id='L_DC', limit=2, cursor='nope')


class MoneyTests(FakeCase):
    def test_deposit_then_balance(self):
        invoice = self.published(deposit=5000)
        first = self.square.pay(invoice.id)
        half = self.read(invoice)
        self.assertEqual((half.status, [r.completed_cents for r in half.requests], half.version),
                         ('PARTIALLY_PAID', [5000, 0], 2))
        second = self.square.pay(invoice.id)
        paid, order = self.read(invoice), self.api.get_order(invoice.order_id)
        self.assertEqual((paid.status, [r.completed_cents for r in paid.requests]), ('PAID', [5000, 5000]))
        self.assertEqual((order.state, order.payment_ids), ('COMPLETED', (first, second)))
        payment = self.api.get_payment(first)
        self.assertEqual((payment.status, payment.amount_cents, payment.refunded_cents, payment.order_id),
                         ('COMPLETED', 5000, 0, invoice.order_id))
        with self.assertRaises(Refused):
            self.square.pay(invoice.id)

    def test_a_part_of_the_deposit_and_a_tip(self):
        invoice = self.published(deposit=5000)
        payment = self.square.pay(invoice.id, 1000, tip_cents=200)
        shown = self.read(invoice)
        self.assertEqual((shown.status, [r.completed_cents for r in shown.requests]), ('PARTIALLY_PAID', [1000, 0]))
        read = self.api.get_payment(payment)
        self.assertEqual((read.amount_cents, read.total_cents), (1000, 1200))
        with self.assertRaises(Refused):
            self.square.pay(invoice.id, 9001)

    def test_a_pending_payment(self):
        for status, wanted in (('COMPLETED', 'PAID'), ('FAILED', 'UNPAID')):
            invoice = self.published()
            payment = self.square.pay(invoice.id, pending=True)
            pending = self.read(invoice)
            self.assertEqual((pending.status, self.api.get_payment(payment).status), ('PAYMENT_PENDING', 'PENDING'))
            self.assertRefused('BAD_REQUEST', self.api.cancel_invoice, invoice.id, version=pending.version)
            self.square.finish_payment(payment, status)
            self.assertEqual(self.read(invoice).status, wanted)

    def test_cancel_of_an_unpaid_one(self):
        invoice = self.published()
        with self.assertRaises(SquareConflict):
            self.api.cancel_invoice(invoice.id, version=0)
        self.assertEqual(self.api.cancel_invoice(invoice.id, version=1).status, 'CANCELED')
        self.assertEqual(self.api.get_order(invoice.order_id).state, 'CANCELED')
        self.assertRefused('BAD_REQUEST', self.api.cancel_invoice, invoice.id, version=2)
        self.assertRefused('BAD_REQUEST', self.api.cancel_invoice, self.draft().id, version=0)

    def test_cancel_and_refund_of_a_deposit(self):
        invoice = self.published(deposit=5000)
        payment = self.square.pay(invoice.id)
        with self.assertRaises(Refused):
            self.square.refund(payment, 5000)
        self.square.cancel_in_dashboard(invoice.id)
        order = self.api.get_order(invoice.order_id)
        self.assertEqual((order.state, order.total_cents, [l.total_cents for l in order.lines], order.payment_ids),
                         ('COMPLETED', 5000, [5000], (payment,)))
        self.assertEqual(self.read(invoice).status, 'CANCELED')
        self.square.refund(payment, 2000)
        self.assertEqual(self.read(invoice).status, 'PARTIALLY_REFUNDED')
        self.square.refund(payment, 3000)
        self.assertEqual(self.read(invoice).status, 'REFUNDED')

    def test_a_refund(self):
        invoice = self.published()
        payment = self.square.pay(invoice.id, tip_cents=100)
        refund = self.api.get_refund(self.square.refund(payment, 4000))
        shown = self.read(invoice)
        self.assertEqual((shown.status, shown.requests[0].completed_cents), ('PARTIALLY_REFUNDED', 10000))
        self.assertNotEqual(refund.order_id, invoice.order_id)
        self.assertEqual(self.api.get_order(refund.order_id).source_order_ids, (invoice.order_id,))
        self.assertEqual((refund.payment_id, refund.status, refund.amount_cents), (payment, 'COMPLETED', 4000))
        read = self.api.get_payment(payment)
        self.assertEqual((read.refunded_cents, read.refund_ids), (4000, (refund.id,)))
        with self.assertRaises(Refused):
            self.square.refund(payment, 6101)
        self.square.refund(payment, 6100)   # with the tip
        self.assertEqual(self.read(invoice).status, 'REFUNDED')
        self.assertEqual(len(self.api.list_refunds(location_id='L_DC', limit=100)), 2)
        self.assertRefused('BAD_REQUEST', self.api.cancel_invoice, invoice.id, version=self.read(invoice).version)

    def test_a_pending_refund(self):
        invoice = self.published()
        payment = self.square.pay(invoice.id)
        refund = self.square.refund(payment, 10000, status='PENDING')
        self.assertEqual((self.read(invoice).status, self.api.get_payment(payment).refunded_cents), ('PAID', 0))
        self.assertEqual(self.api.get_payment(payment).refund_ids, (refund,))
        with self.assertRaises(Refused):
            self.square.refund(payment, 1)
        self.square.advance(days=70)
        self.square.finish_refund(refund)
        self.assertEqual((self.read(invoice).status, self.api.get_refund(refund).status), ('REFUNDED', 'COMPLETED'))

    def test_a_rejected_refund(self):
        invoice = self.published()
        payment = self.square.pay(invoice.id)
        self.square.finish_refund(self.square.refund(payment, 10000, status='PENDING'), 'REJECTED')
        self.assertEqual((self.read(invoice).status, self.api.get_payment(payment).refunded_cents), ('PAID', 0))
        self.square.refund(payment, 10000)
        self.assertEqual(self.read(invoice).status, 'REFUNDED')

    def test_failed(self):
        invoice = self.published()
        self.square.fail_invoice(invoice.id)
        self.assertEqual(self.read(invoice).status, 'FAILED')

    def test_made_by_hand(self):
        customer = self.customer()
        invoice = self.api.get_invoice(self.square.make_manual(
            customer.id, lines=[('A', 2, 2500), ('B', 1, 100)], deposit_cents=2550, title='By hand'))
        self.assertEqual((invoice.status, invoice.title, [r.computed_cents for r in invoice.requests]),
                         ('UNPAID', 'By hand', [2550, 2550]))
        order = self.api.get_order(invoice.order_id)
        self.assertEqual(([l.name for l in order.lines], order.metadata), (['A', 'B'], {}))
        draft = self.api.get_invoice(self.square.make_manual(customer.id, draft=True))
        self.assertEqual(draft.status, 'DRAFT')


class FaultTests(FakeCase):
    def test_kinds(self):
        for kind, when, error, code, status in (
                ('timeout', 'before', SquareUnknown, 'TIMEOUT', None),
                ('timeout', 'after', SquareUnknown, 'TIMEOUT', None),
                ('connection', 'before', SquareTransient, 'CONNECT', None),
                ('connection', 'after', SquareUnknown, 'NETWORK', None),
                ('429', 'before', SquareTransient, 'RATE_LIMITED', 429),
                ('500', 'after', SquareTransient, 'INTERNAL_SERVER_ERROR', 500),
                ('400:BAD_REQUEST', 'before', SquarePermanent, 'BAD_REQUEST', 400),
                ('409:VERSION_MISMATCH', 'before', SquareConflict, 'VERSION_MISMATCH', 409),
                ('401', 'before', SquareAuth, 'UNAUTHORIZED', 401)):
            with self.subTest(kind=kind, when=when):
                cache.clear()
                made = len(self.square.store.load()['customers'])
                self.square.fail_next('create_customer', kind, when)
                with self.assertRaises(SquareError) as caught:
                    self.customer()
                self.assertEqual((type(caught.exception), caught.exception.code, caught.exception.http_status),
                                 (error, code, status))
                self.assertEqual(len(self.square.store.load()['customers']), made + (when == 'after'))
        cache.clear()
        self.customer()

    def test_a_lost_answer_and_the_same_key(self):
        self.square.fail_next('create_order', 'timeout', 'after')
        with self.assertRaises(SquareUnknown):
            self.order(key='k')
        order = self.order(key='k')
        self.assertEqual(list(self.square.store.load()['orders']), [order.id])

    def test_only_the_named_call_once_and_in_order(self):
        self.square.fail_next('get_customer', '429')
        self.square.fail_next('get_customer', '500')
        made = self.customer()
        self.assertEqual(self.api.get_customer(made.id), made)   # the read is tried again twice
        self.assertEqual([c.op for c in self.square.calls], ['create_customer'] + ['get_customer'] * 3)


class WebhookTests(FakeCase):
    def test_signed_and_complete(self):
        invoice = self.published()
        payment = self.square.pay(invoice.id)
        refund = self.square.refund(payment, 10000)
        hooks = self.square.emit(**HOOK)
        self.assertEqual([hook.type for hook in hooks], [
            'customer.created', 'invoice.created', 'invoice.published', 'invoice.updated', 'invoice.payment_made',
            'invoice.updated', 'refund.created', 'refund.updated', 'invoice.refunded', 'invoice.updated'])
        self.assertLessEqual({hook.type for hook in hooks}, fake.EVENT_TYPES)
        self.assertEqual(len({hook.event_id for hook in hooks}), len(hooks))
        for hook in hooks:
            signed = hook.headers['x-square-hmacsha256-signature']
            self.assertTrue(signature.verify(HOOK['key'], hook.url, hook.body, signed))
            self.assertFalse(signature.verify(b'other', hook.url, hook.body, signed))
            self.assertNotIn(b'"_', hook.body)
        body = json.loads(hooks[6].body)
        self.assertEqual((body['data']['id'], body['data']['object']['refund']['payment_id']), (refund, payment))
        self.assertNotEqual(body['data']['object']['refund']['order_id'], invoice.order_id)
        published = json.loads(hooks[2].body)['data']['object']['invoice']   # the object at that time
        self.assertEqual((published['status'], published['version']), ('UNPAID', 1))
        self.assertEqual(self.square.emit(**HOOK), [])

    def test_orders_duplicates_and_drops(self):
        def types(**options):
            fake.reset(clock=lambda: NOW)
            self.square = fake.current()
            self.published()
            return [hook.type for hook in self.square.emit(**HOOK, **options)]

        sent = types()
        self.assertEqual(types(order='reversed'), sent[::-1])
        self.assertEqual(sorted(types(duplicate=True)), sorted(sent * 2))
        self.assertEqual(types(order='random', seed=3), types(order='random', seed=3))
        self.assertNotEqual(types(order='random', seed=3), sent)
        self.assertEqual(types(drop={'invoice.updated', 'customer.created'}), ['invoice.created', 'invoice.published'])
        self.published()
        hooks = self.square.emit(duplicate=True, **HOOK)
        ids = [hook.event_id for hook in hooks]
        self.assertEqual(ids[:len(ids) // 2], ids[len(ids) // 2:])
        self.assertEqual(hooks[-1].headers['square-retry-number'], '1')

    def test_deleted_has_no_object(self):
        invoice = self.draft()
        self.api.delete_invoice(invoice.id, version=0)
        customer = self.square.make_customer(given_name='X')
        self.square.delete_customer(customer)
        deleted = [json.loads(hook.body)['data'] for hook in self.square.emit(**HOOK) if hook.type.endswith('.deleted')]
        self.assertEqual(deleted[0], {'type': 'invoice', 'id': invoice.id, 'deleted': True})
        self.assertEqual((deleted[1]['id'], deleted[1]['deleted'], 'event_context' in deleted[1]['object']),
                         (customer, True, False))

    @override_settings(SQUARE_WEBHOOK_SIGNATURE_KEY='from-settings', SQUARE_WEBHOOK_URL='https://example.com/hook/')
    def test_key_and_url_of_the_settings(self):
        self.customer()
        hook = self.square.emit()[0]
        self.assertEqual((hook.url, hook.headers['square-environment']), ('https://example.com/hook/', 'Fake'))
        self.assertTrue(signature.verify(b'from-settings', hook.url, hook.body,
                                         hook.headers['x-square-hmacsha256-signature']))


class StoreTests(FakeCase):
    def test_deterministic(self):
        def run():
            fake.reset(clock=lambda: NOW)
            self.square = fake.current()
            invoice = self.published(deposit=5000)
            self.square.refund(self._pay_all(invoice), 100)
            return self.square.store.load()

        self.assertEqual(run(), run())

    def _pay_all(self, invoice):
        self.square.pay(invoice.id)
        return self.square.pay(invoice.id)

    def test_a_refused_call_changes_nothing(self):
        customer, order = self.customer(), self.order()
        before = self.square.store.load()
        with self.assertRaises(SquarePermanent):
            self.api.create_invoice(self.body(order, customer.id, deposit=5000, accepted_payment_methods={}))
        with self.assertRaises(Refused):
            self.square.make_manual(customer.id, title='x' * 256)
        self.assertEqual(self.square.store.load(), before)

    def test_cache_store_is_shared(self):
        one, two = fake.FakeTransport(fake.CacheStore()), fake.FakeTransport(fake.CacheStore())
        made = one.make_customer(given_name='A')
        self.assertEqual(two.make_customer(given_name='B'), 'cus_0002')
        self.assertEqual(one.handle('GET', f'/v2/customers/{made}')[0], 200)
        one.fail_next('list_locations', '500')
        with self.assertRaises(SquareTransient):
            two.request('list_locations', 'GET', '/v2/locations', timeout=(1, 1))
        one.request('list_locations', 'GET', '/v2/locations', timeout=(1, 1))

    def test_which_store(self):
        for demo, store in ((True, fake.CacheStore), (False, fake.DictStore)):
            with override_settings(BILLING_DEMO_CRM=demo), patch.object(fake, '_current', None):
                self.assertIsInstance(transport.get_transport().store, store)
                self.assertIs(transport.get_transport(), fake.current())

    def test_unknown_route(self):
        self.assertEqual(self.square.handle('GET', '/v2/nothing')[0], 404)
        self.assertEqual(self.square.handle('DELETE', '/v2/customers/x')[0], 404)

    def test_the_clock_is_used(self):
        invoice = self.api.get_invoice(self.square.make_manual(self.customer().id))
        self.assertEqual((invoice.created_at, invoice.requests[0].due_date), ('2026-12-04T15:00:00.000Z', '2026-12-11'))

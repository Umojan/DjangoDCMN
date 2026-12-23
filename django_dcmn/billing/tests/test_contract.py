"""The shapes of the official reference pages (fixtures/square): the types read them, FakeSquare answers like them.

The fixtures are written from the reference pages of 2026-11-18 with invented values. M1 (DESIGN §9.3) compares
them with the sandbox. `subscription_test` has the shape that production sent on 2026-12-20: the reference is wrong.
"""

import json
from pathlib import Path

from django.test import SimpleTestCase

from billing.square import fake
from billing.square.client import client
from billing.square.fake import usd
from billing.square.types import (Location, SquareCustomer, SquareInvoice, SquareLine, SquareOrder, SquarePayment,
                                  SquareRefund, SquareRequest)
from billing.tests.support import BillingTestCase

FOLDER = Path(__file__).parent / 'fixtures' / 'square'
HOOK = {'key': b'hook', 'url': 'https://example.com/api/square/webhook/'}


def load(name: str) -> dict:
    return json.loads((FOLDER / f'{name}.json').read_text())


def paths(value, prefix: str = '') -> set[str]:
    """Every key path; the items of a list count as one."""
    if isinstance(value, dict):
        return {path for name, item in value.items()
                for path in {f'{prefix}{name}'} | paths(item, f'{prefix}{name}.')
                if not prefix.endswith(('metadata.', 'reminders.'))}
    if isinstance(value, list):
        return {path for item in value for path in paths(item, prefix)}
    return set()


def shape(value) -> set[str]:
    """paths() with one name for an object, whether it is alone, in a list or in an event."""
    heads = [path.removeprefix('event.data.object.').partition('.') for path in paths(value)]
    return {f'{head.removesuffix("s")}{dot}{rest}' for head, dot, rest in heads}


class ParseTests(SimpleTestCase):
    maxDiff = None

    def test_locations(self):
        first, second = [Location.parse(item) for item in load('locations')['locations']]
        self.assertEqual(first, Location('LEXAMPLE1', 'Main office', 'ACTIVE', 'America/New_York', 'USD', 'US',
                                         ('CREDIT_CARD_PROCESSING', 'AUTOMATIC_TRANSFERS'),
                                         '1 Example St, Suite 5, Washington, DC 20001'))
        self.assertEqual((second.status, second.capabilities), ('INACTIVE', ()))

    def test_customers(self):
        self.assertEqual(SquareCustomer.parse(load('customer')['customer']), SquareCustomer(
            'CUSTEXAMPLE1', 'Jane', 'Doe', 'Example LLC', 'jane@example.com', '+12025550100', '6686316000000000001', 3,
            '2026-12-04T15:04:05.678Z'))
        sparse = SquareCustomer.parse(load('customers_search')['customers'][1])
        self.assertEqual((sparse.email, sparse.phone, sparse.reference_id, sparse.version), ('', '', '', 0))

    def test_order(self):
        order = SquareOrder.parse(load('order')['order'])
        self.assertEqual(order, SquareOrder(
            'ORDEXAMPLE1', 'OPEN', 1, 'CUSTEXAMPLE1', 'LEXAMPLE1', 22500,
            (SquareLine('l1', 'Apostille Service', '2', 12500, 2500, 22500),),
            {'dcmn_invoice': '0b5c6a8e-0000-4000-8000-000000000001', 'dcmn_generation': '1'}, (), ()))
        self.assertEqual(SquareOrder.parse(load('order_calculated')['order']).total_cents, 22500)

    def test_order_with_tenders(self):
        """The tender id is the payment id, unless the tender has a payment id of its own."""
        self.assertEqual(SquareOrder.parse(load('order_paid')['order']).payment_ids, ('PAYEXAMPLE1', 'PAYEXAMPLE2'))

    def test_order_after_the_cancel_of_a_paid_deposit(self):
        order = SquareOrder.parse(load('order_canceled_deposit')['order'])
        self.assertEqual((order.state, order.total_cents, order.lines), (
            'COMPLETED', 11250, (SquareLine('l9', '', '1', 11250, 0, 11250),)))

    def test_return_order(self):
        order = SquareOrder.parse(load('order_return')['order'])
        self.assertEqual((order.source_order_ids, order.lines, order.payment_ids), (('ORDEXAMPLE1',), (), ()))

    def test_invoice(self):
        self.assertEqual(SquareInvoice.parse(load('invoice_partially_paid')['invoice']), SquareInvoice(
            id='inv:0-EXAMPLE1', version=2, status='PARTIALLY_PAID', order_id='ORDEXAMPLE1', location_id='LEXAMPLE1',
            customer_id='CUSTEXAMPLE1', recipient_email='jane@example.com', recipient_phone='+12025550100',
            recipient_name='Jane Doe', title='Apostille Service', number='000042', delivery_method='EMAIL',
            methods={'card': True, 'square_gift_card': False, 'bank_account': False, 'buy_now_pay_later': False,
                     'cash_app_pay': False},
            requests=(SquareRequest('req1', 'DEPOSIT', '2026-12-07', 11250, 11250),
                      SquareRequest('req2', 'BALANCE', '2026-12-18', 11250, 0)),
            public_url='https://squareup.com/pay-invoice/EXAMPLE', timezone='America/New_York',
            created_at='2026-12-04T15:04:05.678Z', updated_at='2026-12-04T15:04:05.678Z'))
        draft = SquareInvoice.parse(load('invoice_draft')['invoice'])
        self.assertEqual((draft.version, draft.status, draft.public_url), (0, 'DRAFT', ''))
        hand = SquareInvoice.parse(load('invoices_search')['invoices'][1])
        self.assertEqual((hand.recipient_name, hand.recipient_email), ('Example LLC', ''))

    def test_payment_and_refund(self):
        self.assertEqual(SquarePayment.parse(load('payment')['payment']), SquarePayment(
            'PAYEXAMPLE1', 'ORDEXAMPLE1', 'COMPLETED', 11250, 11750, 1000, ('REFEXAMPLE1',)))
        self.assertEqual(SquareRefund.parse(load('refund')['refund']), SquareRefund(
            'REFEXAMPLE1', 'PAYEXAMPLE1', 'ORDEXAMPLE9', 'COMPLETED', 1000))

    def test_an_empty_object(self):
        for kind in (Location, SquareCustomer, SquareLine, SquareOrder, SquareRequest, SquareInvoice, SquarePayment,
                     SquareRefund):
            kind.parse({})


class FakeShapeTests(BillingTestCase):
    """What FakeSquare answers has no key that the reference does not have, and every key that the types read."""

    @classmethod
    def setUpTestData(cls):
        cls.known = set()
        for file in sorted(FOLDER.glob('*.json')):
            if file.stem != 'errors':
                data = load(file.stem)
                key = 'event' if 'event_id' in data else 'token' if 'scopes' in data else ''
                cls.known |= shape({key: data} if key else data)

    def setUp(self):
        super().setUp()
        self.square = fake.reset()
        self.api = client('write')

    def answer(self, method, path, **kwargs):
        status, body = self.square.handle(method, path, **kwargs)
        self.assertEqual(status, 200, body)
        return body

    def assertShape(self, body: dict, *read: str):
        self.assertEqual(shape(body) - self.known, set())
        for name in read:
            self.assertIn(name, paths(body))

    def invoice(self, *, deposit=True):
        customer = self.answer('POST', '/v2/customers', json={
            'given_name': 'Jane', 'family_name': 'Doe', 'email_address': 'jane@example.com',
            'phone_number': '+12025550100', 'reference_id': '66'})['customer']
        order = self.answer('POST', '/v2/orders', json={'order': {
            'location_id': 'L_DC', 'customer_id': customer['id'], 'reference_id': 'AP-1',
            'metadata': {'dcmn_invoice': 'x'},
            'line_items': [{'uid': 'l1', 'name': 'A', 'quantity': '2', 'note': 'n', 'base_price_money': usd(12500),
                            'applied_discounts': [{'discount_uid': 'd1'}]}],
            'discounts': [{'uid': 'd1', 'name': 'D', 'type': 'FIXED_AMOUNT', 'scope': 'LINE_ITEM',
                           'amount_money': usd(2500)}]}})['order']
        return self.answer('POST', '/v2/invoices', json={'invoice': {
            'order_id': order['id'], 'location_id': 'L_DC', 'primary_recipient': {'customer_id': customer['id']},
            'delivery_method': 'EMAIL', 'title': 'T', 'description': 'D', 'accepted_payment_methods': {'card': True},
            'payment_requests': [
                {'request_type': 'DEPOSIT', 'due_date': '2999-01-01', 'fixed_amount_requested_money': usd(11250)},
                {'request_type': 'BALANCE', 'due_date': '2999-01-02'}]}})['invoice']

    def test_every_read(self):
        invoice = self.invoice()
        base = f'/v2/invoices/{invoice["id"]}'
        self.assertShape({'invoice': invoice}, 'invoice.id', 'invoice.version', 'invoice.status', 'invoice.order_id',
                         'invoice.location_id', 'invoice.primary_recipient.customer_id', 'invoice.title',
                         'invoice.primary_recipient.email_address', 'invoice.primary_recipient.phone_number',
                         'invoice.invoice_number', 'invoice.delivery_method', 'invoice.accepted_payment_methods.card',
                         'invoice.payment_requests.uid', 'invoice.payment_requests.due_date',
                         'invoice.payment_requests.request_type',
                         'invoice.payment_requests.computed_amount_money.amount',
                         'invoice.payment_requests.total_completed_amount_money.amount', 'invoice.timezone',
                         'invoice.created_at', 'invoice.updated_at')
        self.assertShape(self.answer('POST', f'{base}/publish', json={'version': 0}), 'invoice.public_url')
        payment = self.square.pay(invoice['id'], tip_cents=100)
        self.assertShape(self.answer('GET', base), 'invoice.next_payment_amount_money')
        self.square.pay(invoice['id'])
        refund = self.square.refund(payment, 500)
        order = self.answer('GET', f'/v2/orders/{invoice["order_id"]}')
        self.assertShape(order, 'order.tenders.payment_id', 'order.line_items.total_discount_money.amount',
                         'order.line_items.base_price_money.amount', 'order.total_money.amount', 'order.metadata',
                         'order.customer_id')
        self.assertShape(self.answer('GET', f'/v2/payments/{payment}'), 'payment.refunded_money.amount',
                         'payment.refund_ids', 'payment.total_money.amount', 'payment.order_id', 'payment.status')
        answer = self.answer('GET', f'/v2/refunds/{refund}')
        self.assertShape(answer, 'refund.payment_id', 'refund.order_id', 'refund.amount_money.amount', 'refund.status')
        back = self.answer('GET', f'/v2/orders/{answer["refund"]["order_id"]}')
        self.assertShape(back, 'order.returns.source_order_id')
        self.assertShape(self.answer('GET', '/v2/refunds', params={'location_id': 'L_DC', 'limit': 1}), 'refunds.id')
        self.assertShape(self.answer('POST', '/v2/customers/search', json={
            'query': {'filter': {'email_address': {'exact': 'jane@example.com'}}}}), 'customers.version')
        self.assertShape(self.answer('POST', '/v2/invoices/search', json={
            'query': {'filter': {'location_ids': ['L_DC']}}}), 'invoices.payment_requests.uid')
        self.assertShape(self.answer('POST', '/v2/orders/batch-retrieve', json={'order_ids': [invoice['order_id']]}))
        self.assertShape(self.answer('GET', '/v2/locations'), 'locations.currency', 'locations.capabilities',
                         'locations.address.address_line_1')
        self.assertShape({'token': self.answer('POST', '/oauth2/token/status')},
                         'token.merchant_id', 'token.expires_at')

    def test_empty_searches(self):
        self.assertEqual(self.answer('POST', '/v2/customers/search', json={}), {})
        self.assertEqual(self.answer('POST', '/v2/orders/search', json={'location_ids': ['L_DC']}), {})
        self.assertEqual(self.answer('POST', '/v2/invoices/search', json={
            'query': {'filter': {'location_ids': ['L_DC']}}}), {})

    def test_manual_canceled_and_deleted(self):
        customer = self.square.make_customer(given_name='Jane', email_address='jane@example.com', company_name='X')
        manual = self.square.make_manual(customer, deposit_cents=100)
        self.assertShape(self.answer('GET', f'/v2/invoices/{manual}'), 'invoice.creator_team_member_id')
        self.square.pay(manual)
        self.square.cancel_in_dashboard(manual)
        order = self.answer('GET', f'/v2/invoices/{manual}')['invoice']['order_id']
        self.assertShape(self.answer('GET', f'/v2/orders/{order}'), 'order.line_items.item_type')
        self.assertEqual(self.answer('DELETE', f'/v2/invoices/{self.square.make_manual(customer, draft=True)}'), {})

    def test_subscriptions(self):
        made = self.answer('POST', '/v2/webhooks/subscriptions', json={'idempotency_key': 'k', 'subscription': {
            'name': 'DCMN invoices', 'event_types': ['invoice.updated'], 'notification_url': HOOK['url']}})
        self.assertShape(made, 'subscription.id', 'subscription.enabled', 'subscription.api_version')
        base = f'/v2/webhooks/subscriptions/{made["subscription"]["id"]}'
        self.assertShape(self.answer('PUT', base, json={'subscription': {'enabled': False}}))
        self.assertShape(self.answer('GET', '/v2/webhooks/subscriptions', params={'include_disabled': 'true'}),
                         'subscriptions.notification_url')
        self.assertShape(self.answer('POST', f'{base}/test', json={'event_type': 'invoice.updated'}),
                         'status_code', 'payload')

    def test_events(self):
        invoice = self.invoice()
        self.answer('POST', f'/v2/invoices/{invoice["id"]}/publish', json={'version': 0})
        self.square.pay(invoice['id'])
        self.square.refund(self.square.pay(invoice['id']), 100)
        other = self.square.make_customer(given_name='Other')
        self.square.delete_customer(self.square.make_customer(given_name='Gone'))
        self.square.merge_customers(invoice['primary_recipient']['customer_id'], other)
        self.answer('DELETE', f'/v2/invoices/{self.invoice()["id"]}')
        seen = set()
        for hook in self.square.emit(**HOOK):
            body = json.loads(hook.body)
            self.assertShape({'event': body}, 'event.merchant_id', 'event.type', 'event.event_id', 'event.created_at',
                             'event.data.type', 'event.data.id')
            seen |= paths({'event': body})
        for path in ('event.location_id', 'event.data.deleted', 'event.data.object.invoice.id',
                     'event.data.object.refund.payment_id',
                     'event.data.object.event_context.merge.from_customer_ids',
                     'event.data.object.event_context.merge.to_customer_id'):
            self.assertIn(path, seen)

    def test_errors(self):
        allowed = {key for item in load('errors').values() for key in item['body']['errors'][0]}
        for method, path, json_body in (('GET', '/v2/invoices/none', None), ('POST', '/v2/orders', {'order': {}})):
            status, body = self.square.handle(method, path, json=json_body)
            self.assertGreaterEqual(status, 400)
            self.assertEqual(set(body), {'errors'})
            self.assertLessEqual(set(body['errors'][0]), allowed)

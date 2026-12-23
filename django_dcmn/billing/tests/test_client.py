"""SquareClient: purposes, retries, circuit, 401, pagination, idempotency keys and what each call sends."""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.test import override_settings

from billing.square import client as module
from billing.square import fake, transport
from billing.square.client import OPS, READS, WRITES, client, key, paginate
from billing.square.types import (SquareAuth, SquareCircuitOpen, SquareConflict, SquarePermanent, SquareTransient,
                                  SquareUnknown, WriteBlocked)
from billing.tests.support import BillingTestCase, make_invoice

NOW = datetime(2026, 12, 24, 15, tzinfo=timezone.utc)
ARGS = {
    'token_status': {}, 'list_locations': {}, 'search_customers': {'email': 'a@example.com'},
    'get_customer': {'customer_id': 'c'}, 'calculate_order': {'order': {}}, 'get_order': {'order_id': 'o'},
    'batch_orders': {'order_ids': ['o']}, 'search_orders': {'customer_id': 'c', 'location_id': 'L_DC'},
    'get_invoice': {'invoice_id': 'i'}, 'search_invoices': {'location_id': 'L_DC'},
    'get_payment': {'payment_id': 'p'}, 'get_refund': {'refund_id': 'r'},
    'list_refunds': {'location_id': 'L_DC', 'limit': 1},
    'create_customer': {'body': {}}, 'update_customer': {'customer_id': 'c', 'body': {}}, 'create_order': {'body': {}},
    'cancel_order': {'order_id': 'o', 'version': 0, 'location_id': 'L_DC', 'key': 'k'}, 'create_invoice': {'body': {}},
    'publish_invoice': {'invoice_id': 'i', 'version': 0, 'key': 'k'},
    'cancel_invoice': {'invoice_id': 'i', 'version': 0},
    'delete_invoice': {'invoice_id': 'i', 'version': 0},
    'list_subscriptions': {}, 'create_subscription': {'body': {}},
    'update_subscription': {'subscription_id': 's', 'body': {}},
    'test_subscription': {'subscription_id': 's', 'event_type': 'x'},
    'booking_profile': {}, 'list_services': {}, 'list_team_profiles': {}, 'get_team_member': {'team_id': 't'},
    'search_availability': {'service_id': 's', 'location_id': 'L_DC', 'start': NOW, 'end': NOW + timedelta(days=2)},
    'get_booking': {'booking_id': 'b'}, 'list_bookings': {'start': NOW, 'end': NOW + timedelta(days=2)},
    'create_booking': {'body': {}}, 'update_booking': {'booking_id': 'b', 'body': {}},
    'cancel_booking': {'booking_id': 'b', 'version': 0, 'key': 'k'},
}


class Scripted:
    """A transport that answers from a list; an exception is raised."""

    square_version = transport.SQUARE_VERSION

    def __init__(self, *answers):
        self.answers, self.calls, self.waits = list(answers), [], []

    def request(self, op, method, path, *, json=None, params=None, timeout):
        self.calls.append({'op': op, 'method': method, 'path': path, 'json': json, 'params': params,
                           'timeout': timeout})
        answer = self.answers.pop(0) if self.answers else {}
        if isinstance(answer, Exception):
            raise answer
        return answer

    def sleep(self, seconds):
        self.waits.append(seconds)


class ClientCase(BillingTestCase):
    def setUp(self):
        super().setUp()
        self.square = fake.reset()

    def script(self, *answers) -> Scripted:
        scripted = Scripted(*answers)
        patcher = patch.object(transport, 'get_transport', return_value=scripted)
        patcher.start()
        self.addCleanup(patcher.stop)
        return scripted

    def allowed(self, purpose: str) -> set[str]:
        """The ops that reach the transport."""
        found = set()
        for op, args in ARGS.items():
            scripted = Scripted()
            with patch.object(transport, 'get_transport', return_value=scripted):
                try:
                    getattr(client(purpose), op)(**args)
                except WriteBlocked:
                    self.assertEqual(scripted.calls, [])
                    continue
                except SquareUnknown:   # the empty answer
                    pass
            self.assertEqual([call['op'] for call in scripted.calls], [op])
            found.add(op)
        return found


class PurposeTests(ClientCase):
    def test_every_call_is_classified(self):
        self.assertEqual(set(ARGS), READS | WRITES | OPS)

    def test_live(self):
        self.assertEqual(self.allowed('read'), READS)
        self.assertEqual(self.allowed('write'), READS | WRITES)
        self.assertEqual(self.allowed('ops'), READS | OPS)

    @override_settings(INVOICES_MODE='dry_run')
    def test_dry_run(self):
        self.assertEqual(self.allowed('read'), READS)
        self.assertEqual(self.allowed('write'), set())
        self.assertEqual(self.allowed('ops'), READS | OPS)

    @override_settings(INVOICES_ENABLED='off')
    def test_off(self):
        self.assertEqual(self.allowed('read'), set())
        self.assertEqual(self.allowed('write'), set())
        self.assertEqual(self.allowed('ops'), READS | OPS)

    @override_settings(SQUARE_ENVIRONMENT='production', SQUARE_ACCESS_TOKEN='')
    def test_not_configured(self):
        for purpose in ('read', 'write', 'ops'):
            self.assertEqual(self.allowed(purpose), set())
            with self.assertRaises(WriteBlocked) as caught:
                client(purpose).list_locations()
            self.assertEqual(caught.exception.code, 'not_configured')

    @override_settings(SQUARE_FAKE_ALLOWED=False, INVOICES_MODE='dry_run')
    def test_the_fake_is_refused_where_it_is_not_allowed(self):
        with self.assertRaises(WriteBlocked):
            client('read').list_locations()
        with self.assertRaises(WriteBlocked):
            transport.get_transport()

    def test_the_mode_is_checked_at_each_call(self):
        api = client('write')
        api.create_customer({'given_name': 'ZZ TEST'})
        with override_settings(INVOICES_MODE='dry_run'), self.assertRaises(WriteBlocked) as caught:
            api.create_customer({'given_name': 'ZZ TEST'})
        self.assertEqual(caught.exception.code, 'mode')
        self.assertEqual(len(self.square.calls), 1)


class RetryTests(ClientCase):
    def test_a_read_is_tried_three_times(self):
        for error in (SquareTransient('RATE_LIMITED', http_status=429), SquareTransient('HTTP_502', http_status=502),
                      SquareTransient('CONNECT'), SquareUnknown('TIMEOUT')):
            cache.clear()
            scripted = self.script(error, error, {'locations': []})
            self.assertEqual(client('read').list_locations(), [])
            first, second = scripted.waits
            self.assertTrue(0.4 <= first <= 0.6 and 1.2 <= second <= 1.8, scripted.waits)

    def test_it_gives_up_after_three(self):
        scripted = self.script(*[SquareTransient('CONNECT')] * 4)
        with self.assertRaises(SquareTransient):
            client('read').list_locations()
        self.assertEqual(len(scripted.calls), 3)

    def test_one_try_in_a_web_request(self):
        scripted = self.script(SquareTransient('CONNECT'))
        with self.assertRaises(SquareTransient):
            client('read', tries=1).list_locations()
        self.assertEqual((len(scripted.calls), scripted.waits), (1, []))

    def test_retry_after(self):
        scripted = self.script(SquareTransient('RATE_LIMITED', retry_after=2.0), {})
        client('read').list_locations()
        self.assertEqual(scripted.waits, [2.0])
        scripted = self.script(SquareTransient('RATE_LIMITED', retry_after=30.0))
        with self.assertRaises(SquareTransient):
            client('read').list_locations()
        self.assertEqual((len(scripted.calls), scripted.waits), (1, []))

    def test_a_write_is_never_tried_again(self):
        for op in (WRITES | OPS) - {'list_subscriptions'}:
            cache.clear()
            scripted = self.script(SquareTransient('CONNECT'))
            with self.assertRaises(SquareTransient):
                getattr(client('write' if op in WRITES else 'ops'), op)(**ARGS[op])
            self.assertEqual(len(scripted.calls), 1, op)
            self.assertEqual(scripted.calls[0]['timeout'], (3, 20))

    def test_a_permanent_error_is_not_tried_again(self):
        for error in (SquarePermanent('BAD_REQUEST', http_status=400), SquareConflict('CONFLICT', http_status=409)):
            scripted = self.script(error)
            with self.assertRaises(type(error)):
                client('read').list_locations()
            self.assertEqual(len(scripted.calls), 1)

    def test_timeouts(self):
        scripted = self.script({}, {})
        client('read').list_locations()
        client('read', tries=1, timeout=transport.LINK_TIMEOUT).list_locations()
        self.assertEqual([call['timeout'] for call in scripted.calls], [(3, 10), (2, 4)])


class CircuitTests(ClientCase):
    def open_circuit(self):
        self.script(*[SquareTransient('CONNECT')] * 5)
        for _ in range(5):
            with self.assertRaises(SquareTransient):
                client('read', tries=1).list_locations()

    def test_five_errors_open_it_for_a_minute(self):
        with patch.object(module.time, 'time', return_value=1000.0):
            self.open_circuit()
            self.assertTrue(module.circuit_is_open())
            scripted = self.script({})
            for purpose, op in (('read', 'list_locations'), ('write', 'create_customer'),
                                ('ops', 'list_subscriptions')):
                with self.assertRaises(SquareCircuitOpen):
                    getattr(client(purpose), op)(**ARGS[op])
            self.assertEqual(scripted.calls, [])
        with patch.object(module.time, 'time', return_value=1061.0):
            client('read').list_locations()
        self.assertEqual(len(scripted.calls), 1)

    def test_errors_over_two_minutes_old_do_not_count(self):
        self.script(*[SquareTransient('CONNECT')] * 5)
        for moment in (0, 10, 20, 30, 140):
            with patch.object(module.time, 'time', return_value=1000.0 + moment), self.assertRaises(SquareTransient):
                client('read', tries=1).list_locations()
        self.assertFalse(module.circuit_is_open())

    def test_permanent_errors_do_not_count(self):
        self.script(*[SquarePermanent('BAD_REQUEST', http_status=400)] * 6)
        for _ in range(6):
            with self.assertRaises(SquarePermanent):
                client('read').list_locations()
        self.assertFalse(module.circuit_is_open())

    def test_a_401_stops_everything_and_alerts_once(self):
        refused = SquareAuth('UNAUTHORIZED', http_status=401)
        scripted = self.script(refused)
        with self.assertRaises(SquareAuth):
            client('read').list_locations()
        for _ in range(3):
            with self.assertRaises(SquareAuth) as caught:
                client('write').create_order({})
        self.assertEqual((caught.exception.code, len(scripted.calls)), ('AUTH_FAILED', 1))
        self.assertEqual([m.subject.count('access token') for m in mail.outbox], [1])
        client('ops').list_locations()   # square_check sees the repaired token at once
        client('read').list_locations()
        self.assertEqual(len(scripted.calls), 3)

    def test_410_alerts(self):
        self.script(SquarePermanent('GONE', http_status=410))
        with self.assertRaises(SquarePermanent):
            client('read').list_locations()
        self.assertIn('retired', mail.outbox[0].subject)


class PaginationTests(ClientCase):
    def test_follows_the_cursor(self):
        pages = {'': {'x': [{'n': 1}], 'cursor': 'a'}, 'a': {'cursor': 'b'}, 'b': {'x': [{'n': 2}], 'cursor': ''}}
        self.assertEqual(paginate(pages.__getitem__, 'x'), [{'n': 1}, {'n': 2}])

    def test_the_limit_is_an_error_and_never_a_partial_list(self):
        calls = []
        with self.assertRaises(SquareTransient) as caught:
            paginate(lambda cursor: calls.append(cursor) or {'x': [{}], 'cursor': 'more'}, 'x')
        self.assertEqual((caught.exception.code, len(calls)), ('too_many_pages', 50))
        self.script(*[{'invoices': [], 'cursor': 'more'}] * 60)
        with self.assertRaises(SquareTransient) as caught:
            client('read').search_invoices(location_id='L_DC')
        self.assertEqual(caught.exception.code, 'too_many_pages')

    def test_an_error_on_a_later_page_is_an_error(self):
        self.script({'customers': [{'id': 'c'}], 'cursor': 'a'}, SquarePermanent('BAD_REQUEST', http_status=400))
        with self.assertRaises(SquarePermanent):
            client('read').search_customers(email='a@example.com')

    def test_search_invoices_by_pages(self):
        scripted = self.script({'invoices': [{'id': 'i1'}], 'cursor': 'a'}, {'invoices': [{'id': 'i2'}]})
        found, cursor = client('read').search_invoices(location_id='L_DC', limit=1)
        self.assertEqual(([i.id for i in found], cursor), (['i1'], 'a'))
        found, cursor = client('read').search_invoices(location_id='L_DC', limit=1, cursor=cursor)
        self.assertEqual(([i.id for i in found], cursor), (['i2'], ''))
        self.assertEqual(scripted.calls[1]['json'], {
            'query': {'filter': {'location_ids': ['L_DC']}, 'sort': {'field': 'INVOICE_SORT_DATE', 'order': 'DESC'}},
            'limit': 1, 'cursor': 'a'})

    def test_stop_before(self):
        def invoice(number, updated, status='PAID'):
            return {'id': f'i{number}', 'status': status, 'updated_at': updated}

        old = '2026-01-01T00:00:00.000Z'
        self.script({'invoices': [invoice(1, old, 'SCHEDULED'), invoice(2, '2026-12-01T00:00:00Z'), invoice(3, old),
                                  invoice(4, old)], 'cursor': 'a'})
        found, cursor = client('read').search_invoices(
            location_id='L_DC', stop_before=datetime(2026, 6, 1, tzinfo=timezone.utc))
        self.assertEqual(([i.id for i in found], cursor), (['i1', 'i2'], ''))

    def test_batches_of_100(self):
        scripted = self.script({}, {}, {})
        client('read').batch_orders([f'o{n}' for n in range(201)] + ['o1'])
        self.assertEqual([len(call['json']['order_ids']) for call in scripted.calls], [100, 100, 1])
        self.assertEqual(client('read').batch_orders([]), [])


class CallTests(ClientCase):
    def test_bodies_and_paths(self):
        expected = {
            'search_customers': ('POST', '/v2/customers/search',
                                 {'query': {'filter': {'email_address': {'exact': 'a@example.com'}}}, 'limit': 100}),
            'search_orders': ('POST', '/v2/orders/search', {
                'location_ids': ['L_DC'], 'limit': 500,
                'query': {'filter': {'customer_filter': {'customer_ids': ['c']}}}}),
            'calculate_order': ('POST', '/v2/orders/calculate', {'order': {}}),
            'cancel_order': ('PUT', '/v2/orders/o', {'idempotency_key': 'k', 'order': {
                'location_id': 'L_DC', 'version': 0, 'state': 'CANCELED'}}),
            'publish_invoice': ('POST', '/v2/invoices/i/publish', {'version': 0, 'idempotency_key': 'k'}),
            'cancel_invoice': ('POST', '/v2/invoices/i/cancel', {'version': 0}),
            'delete_invoice': ('DELETE', '/v2/invoices/i', None),
            'update_customer': ('PUT', '/v2/customers/c', {}),
            'test_subscription': ('POST', '/v2/webhooks/subscriptions/s/test', {'event_type': 'x'}),
        }
        for op, wanted in expected.items():
            scripted = self.script()
            try:
                getattr(client('ops' if op in OPS else 'write'), op)(**ARGS[op])
            except SquareUnknown:
                pass
            call = scripted.calls[0]
            self.assertEqual((call['method'], call['path'], call['json']), wanted)
        self.assertEqual(module.BATCH, 100)

    def test_delete_sends_the_version(self):
        scripted = self.script()
        client('write').delete_invoice('i', version=3)
        self.assertEqual(scripted.calls[0]['params'], {'version': 3})

    def test_a_search_without_a_filter_is_refused(self):
        with self.assertRaises(ValueError):
            client('read').search_customers(email='')
        self.assertEqual(self.square.calls, [])

    def test_an_odd_id_never_becomes_a_path(self):
        for bad in ('', '..', 'a/b', '../orders', 'a?b', 'a b', 'a%2f', None):
            with self.subTest(bad), self.assertRaises(SquarePermanent) as caught:
                client('read').get_invoice(bad)
            self.assertEqual(caught.exception.code, 'BAD_ID')
        self.assertEqual(self.square.calls, [])

    def test_not_found(self):
        api = client('read')
        self.assertIsNone(api.get_invoice('inv_9'))
        self.assertIsNone(api.get_order('ord_9'))
        self.assertIsNone(api.get_customer('cus_9'))
        for read in (api.get_payment, api.get_refund):
            with self.assertRaises(SquarePermanent):
                read('x_9')

    def test_a_404_of_a_proxy_is_not_a_deleted_invoice(self):
        self.script(SquarePermanent('HTTP_404', http_status=404))
        with self.assertRaises(SquarePermanent):
            client('read').get_invoice('i')

    def test_an_answer_of_another_shape(self):
        for answer in ({}, {'invoice': None}, {'invoice': []}, {'invoice': {}},
                       {'invoice': {'id': 'i', 'version': 'x'}},
                       {'invoice': {'id': 'i', 'payment_requests': ['x']}}):
            self.script(answer)
            with self.subTest(answer), self.assertRaises(SquareUnknown):
                client('write').create_invoice({})
        self.script({'customers': {}, 'cursor': ''})
        client('read').search_customers(email='a@example.com')
        self.script({'customers': {'a': 1}})
        with self.assertRaises(SquareTransient):
            client('read').search_customers(email='a@example.com')

    def test_the_signature_key_is_never_returned(self):
        api = client('ops')
        body = {'idempotency_key': 'k', 'subscription': {
            'name': 'DCMN invoices', 'event_types': ['invoice.updated'], 'notification_url': 'https://example.com/'}}
        made = api.create_subscription(body)
        self.assertNotIn('signature_key', made)
        self.assertEqual([list(item) for item in api.list_subscriptions()], [list(made)])
        changed = api.update_subscription(made['id'], {'subscription': {'enabled': False}})
        self.assertEqual((changed['enabled'], 'signature_key' in changed), (False, False))
        self.assertEqual(len(api.list_subscriptions()), 1)   # disabled ones too
        self.assertEqual(api.test_subscription(made['id'], 'invoice.updated')['status_code'], 200)
        self.assertEqual(api.square_version, transport.SQUARE_VERSION)

    def test_both_answers_of_the_test_event(self):
        flat = {'notification_url': 'https://example.com/', 'status_code': 200, 'passes_filter': True, 'payload': '{}'}
        for answer in (flat, {'subscription_test_result': {'id': 't', 'status_code': 200, 'payload': '{}'}}):
            with self.subTest(answer=answer), patch.object(transport, 'get_transport',
                                                           return_value=Scripted(answer)):
                self.assertEqual(client('ops').test_subscription('s', 'invoice.updated')['payload'], '{}')
        for answer in ({}, {'subscription_test_result': None}):
            with self.subTest(answer=answer), patch.object(transport, 'get_transport',
                                                           return_value=Scripted(answer)):
                with self.assertRaises(SquareUnknown):
                    client('ops').test_subscription('s', 'invoice.updated')


class KeyTests(ClientCase):
    def test_key(self):
        invoice = make_invoice(generation=1)
        first = key(invoice, 'order')
        self.assertEqual(len(first), 36)
        self.assertEqual(first, str(uuid.uuid5(invoice.public_id, 'fake:order:1')))
        self.assertEqual(first, key(invoice, 'order'))
        invoice.generation = 2
        self.assertNotEqual(first, key(invoice, 'order'))
        self.assertNotEqual(key(invoice, 'order'), key(invoice, 'invoice'))

    def test_body_hash(self):
        self.assertEqual(module.body_hash({'a': 1, 'b': [2]}), module.body_hash({'b': [2], 'a': 1}))
        self.assertNotEqual(module.body_hash({'a': 1}), module.body_hash({'a': 2}))
        self.assertEqual(len(module.body_hash({})), 64)


class SearchLagTests(ClientCase):
    def test_a_new_profile_is_readable_but_not_yet_in_the_search(self):
        square = fake.reset(search_lag_s=30)
        made = client('write').create_customer({'email_address': 'a@example.com'})
        self.assertEqual(client('read').search_customers(email='a@example.com'), [])
        self.assertEqual(client('read').get_customer(made.id), made)
        square.advance(seconds=31)
        self.assertEqual(client('read').search_customers(email='a@example.com'), [made])
        self.assertLess(datetime.now(timezone.utc), square.now() - timedelta(seconds=30))

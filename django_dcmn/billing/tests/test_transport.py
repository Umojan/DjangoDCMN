"""HTTP to Square: hosts, headers, timeouts, every class of answer, and logs without secrets or client data."""

import json
from pathlib import Path

import requests
from django.test import SimpleTestCase, override_settings
from urllib3.exceptions import MaxRetryError, NameResolutionError, NewConnectionError

from billing.square import fake, signature, transport
from billing.square.client import client
from billing.square.types import (SquareAuth, SquareConflict, SquarePermanent, SquareTransient, SquareUnknown,
                                  WriteBlocked)
from billing.tests.support import BillingTestCase
from crm.testing import FakeResponse
from crm.tests.test_invariants import captured_logs

ERRORS = json.loads((Path(__file__).parent / 'fixtures' / 'square' / 'errors.json').read_text())
TOKEN = 'EAAA-marker-token'
SANDBOX = {'SQUARE_ENVIRONMENT': 'sandbox', 'SQUARE_ACCESS_TOKEN': TOKEN, 'SQUARE_LOCATION_IDS': 'L_DC',
           'INVOICES_TEST_ONLY': 'on', 'PII_HASH_SALT': 's' * 40}


@override_settings(**SANDBOX)
class TransportCase(BillingTestCase):
    def call(self, op='get_invoice', method='GET', path='/v2/invoices/inv_1', **kwargs):
        return transport.get_transport().request(op, method, path, **({'timeout': (3, 10)} | kwargs))

    def failure(self, *answers):
        self.http.queue(*answers)
        with self.assertRaises(Exception) as caught:
            self.call()
        return caught.exception


class RequestTests(TransportCase):
    def test_host_headers_and_timeout(self):
        self.http.queue(FakeResponse(200, {'ok': 1}, {'Square-Version': '2026-11-18'}))
        sender = transport.get_transport()
        answer = sender.request('create_order', 'POST', '/v2/orders', json={'a': 1}, timeout=(3, 20))
        self.assertEqual(answer, {'ok': 1})
        call = self.http.calls[0]
        self.assertEqual((call.method, call.url, call.json, call.timeout),
                         ('POST', 'https://connect.squareupsandbox.com/v2/orders', {'a': 1}, (3, 20)))
        self.assertEqual(call.headers, {
            'Authorization': f'Bearer {TOKEN}', 'Square-Version': '2026-11-18', 'Content-Type': 'application/json',
            'Accept': 'application/json', 'User-Agent': 'dcmn-billing/1'})
        self.assertEqual(sender.square_version, transport.SQUARE_VERSION)

    def test_a_redirect_is_not_followed(self):
        seen = {}

        def session_request(session, method, url, **kwargs):
            seen.update(kwargs)
            return FakeResponse(302, {}, {'Location': 'https://evil.example'})

        original, requests.Session.request = requests.Session.request, session_request
        try:
            with self.assertRaises(SquarePermanent) as caught:
                self.call()
        finally:
            requests.Session.request = original
        self.assertIs(seen['allow_redirects'], False)
        self.assertEqual(caught.exception.code, 'HTTP_302')

    @override_settings(SQUARE_ENVIRONMENT='production')
    def test_production_host_is_a_constant(self):
        self.http.queue(FakeResponse(200, {}))
        self.call()
        self.assertEqual(self.http.calls[0].url, 'https://connect.squareup.com/v2/invoices/inv_1')

    def test_not_configured(self):
        for values in ({'SQUARE_ENVIRONMENT': 'https://evil.example'}, {'SQUARE_ACCESS_TOKEN': ''},
                       {'SQUARE_ENVIRONMENT': 'fake', 'SQUARE_FAKE_ALLOWED': False}):
            with self.subTest(values), override_settings(**values):
                self.assertFalse(transport.configured())
                with self.assertRaises(WriteBlocked):
                    transport.get_transport()
        self.assertTrue(transport.configured())
        with override_settings(SQUARE_ENVIRONMENT='fake'):
            self.assertIsInstance(transport.get_transport(), fake.FakeTransport)
        self.assertNoHttp()

    @override_settings(SQUARE_ACCESS_TOKEN='bad\ntoken')
    def test_a_token_that_can_not_be_a_header_is_not_sent(self):
        with self.assertRaises(SquareAuth) as caught:
            self.call()
        self.assertNotIn('bad', str(caught.exception))
        self.assertNoHttp()


class AnswerTests(TransportCase):
    def test_every_error_of_square(self):
        expected = {'bad_request': SquarePermanent, 'invalid_phone': SquarePermanent, 'key_reused': SquarePermanent,
                    'unauthorized': SquareAuth, 'forbidden': SquarePermanent, 'no_plan': SquarePermanent,
                    'not_found': SquarePermanent, 'conflict': SquareConflict, 'version': SquareConflict,
                    'gone': SquarePermanent, 'rate': SquareTransient, 'server': SquareTransient,
                    'temporary': SquareTransient, 'unavailable': SquareTransient, 'timeout': SquareTransient}
        self.assertEqual(set(expected), set(ERRORS))
        for name, kind in expected.items():
            with self.subTest(name):
                answer = ERRORS[name]
                error = self.failure(FakeResponse(answer['status'], answer['body']))
                self.assertIs(type(error), kind)
                first = answer['body']['errors'][0]
                self.assertEqual((error.op, error.http_status, error.code, error.category, error.field),
                                 ('get_invoice', answer['status'], first['code'], first['category'],
                                  first.get('field', '')))
                self.assertNotIn('jane', repr(error) + repr(vars(error)))
                self.assertIsNone(error.__cause__)
                self.assertTrue(error.__suppress_context__ or error.__context__ is None)

    def test_key_reused_is_never_a_conflict(self):
        error = self.failure(FakeResponse(409, ERRORS['key_reused']['body']))
        self.assertIs(type(error), SquarePermanent)

    def test_status_without_a_square_error(self):
        for status, kind in ((400, SquarePermanent), (401, SquareAuth), (404, SquarePermanent), (408, SquareTransient),
                             (409, SquareConflict), (429, SquareTransient), (502, SquareTransient)):
            for body in (None, {}, {'errors': 'x'}, {'errors': ['x']}, {'errors': [{'code': 'Jane <jane@x.com>'}]}):
                with self.subTest(status=status, body=body):
                    error = self.failure(FakeResponse(status, body))
                    self.assertIs(type(error), kind)
                    self.assertEqual(error.code, f'HTTP_{status}')

    def test_bad_body_of_a_success(self):
        for response in (FakeResponse(200, None), FakeResponse(200, ['list']),
                         FakeResponse(200, {'x': 'y' * (2 * 1024 * 1024)})):
            error = self.failure(response)
            self.assertIs(type(error), SquareUnknown)   # a write may have been done
            self.assertEqual(error.code, 'bad_body')
        error = self.failure(FakeResponse(200, {'invoice': {}, **ERRORS['server']['body']}))
        self.assertEqual((type(error), error.code), (SquareUnknown, 'INTERNAL_SERVER_ERROR'))

    def test_retry_after(self):
        self.assertEqual(self.failure(FakeResponse(429, {}, {'Retry-After': '1.5'})).retry_after, 1.5)
        self.assertIsNone(self.failure(FakeResponse(429, {}, {'Retry-After': 'Fri, 04 Dec 2026'})).retry_after)

    def test_connection_errors(self):
        refused = requests.ConnectionError(MaxRetryError(None, '/', NewConnectionError(None, 'refused')))
        no_name = requests.ConnectionError(MaxRetryError(None, '/', NameResolutionError('h', None, OSError())))
        for error, kind, code in (
                (requests.ConnectTimeout('x'), SquareTransient, 'CONNECT'), (refused, SquareTransient, 'CONNECT'),
                (no_name, SquareTransient, 'CONNECT'), (requests.ReadTimeout('x'), SquareUnknown, 'TIMEOUT'),
                (requests.ConnectionError('aborted'), SquareUnknown, 'NETWORK'),
                (requests.exceptions.ChunkedEncodingError('x'), SquareUnknown, 'NETWORK'),
                (requests.exceptions.SSLError('x'), SquareUnknown, 'NETWORK')):
            with self.subTest(repr(error)):
                found = self.failure(error)
                self.assertEqual((type(found), found.code, found.http_status), (kind, code, None))


class LogTests(TransportCase):
    @override_settings(SQUARE_WEBHOOK_SIGNATURE_KEY='marker-key')
    def test_no_secret_or_pii_in_logs(self):
        """The full flow through the HTTP transport, answered by FakeSquare, with marker values."""
        square = fake.FakeTransport()
        host = transport.HOSTS['sandbox']

        def answer(call):
            status, body = square.handle(call.method, call.url.removeprefix(host), json=call.json, params=call.params)
            return FakeResponse(status, body)

        self.http.handler = answer
        markers = ('marker', 'Marker', '5550142', 'detail of Square')
        with captured_logs('') as records:
            api = client('write')
            self.assertEqual(api.search_customers(email='marker.client@example.com'), [])
            customer = api.create_customer({'idempotency_key': 'k1', 'given_name': 'Markername',
                                            'email_address': 'marker.client@example.com',
                                            'phone_number': '+12025550142'})
            with self.assertRaises(SquarePermanent):
                api.create_customer({'idempotency_key': 'k1', 'email_address': 'marker.other@example.com'})
            order = api.create_order({'idempotency_key': 'k2', 'order': {
                'location_id': 'L_DC', 'customer_id': customer.id, 'line_items': [
                    {'name': 'Marker line', 'quantity': '1', 'base_price_money': fake.usd(100)}]}})
            invoice = api.create_invoice({'idempotency_key': 'k3', 'invoice': {
                'order_id': order.id, 'location_id': 'L_DC', 'primary_recipient': {'customer_id': customer.id},
                'delivery_method': 'EMAIL', 'title': 'Marker title', 'accepted_payment_methods': {'card': True},
                'payment_requests': [{'request_type': 'BALANCE', 'due_date': '2999-01-01'}]}})
            api.publish_invoice(invoice.id, version=0, key='k4')
            api.search_invoices(location_id='L_DC', customer_id=customer.id)
            client('read').list_refunds(location_id='L_DC', limit=1)
            self.http.queue(FakeResponse(401, ERRORS['unauthorized']['body']))
            with self.assertRaises(SquareAuth):
                api.get_invoice(invoice.id)
        text = '\n'.join(record.getMessage() + repr(record.__dict__) for record in records)
        for marker in markers:
            self.assertNotIn(marker, text)
        self.assertIn('square_call op=publish_invoice method=POST path=/v2/invoices/inv_0001/publish status=200', text)
        self.assertIn('codes=IDEMPOTENCY_KEY_REUSED env=sandbox', text)


class SignatureTests(SimpleTestCase):
    def test_sign_and_verify(self):
        key, url, body = b'key', 'https://example.com/api/square/webhook/', b'{"a":1}'
        good = signature.sign(key, url, body)
        # openssl dgst -sha256 -hmac key -binary | base64, over url + body
        self.assertEqual(good, 'FZh+Bc7wlJv2qfi3v96SGVacb3stm9fvR/98OCna7Oo=')
        self.assertTrue(signature.verify(key, url, body, good))
        for bad in ((b'other', url, body, good), (key, url[:-1], body, good), (key, url, body + b' ', good),
                    (key, url, body, ''), (key, url, body, 'é'), (key, url, body, '\udce9'),
                    (b'', url, body, signature.sign(b'', url, body)), (key, '', body, signature.sign(key, '', body))):
            self.assertFalse(signature.verify(*bad))

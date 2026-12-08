"""POST /api/square/webhook/: signature, storing, ids only (DESIGN §4.1)."""

import io
import json
import uuid
from unittest.mock import patch

from django.core import mail
from django.db import IntegrityError
from django.test import Client, RequestFactory, override_settings

from billing import events, webhook
from billing.models import Invoice, SquareEvent
from billing.square import signature
from billing.tests.engine_support import EMAIL, EngineCase

URL = 'https://api.example.test/api/square/webhook/'
PATH = '/api/square/webhook/'
KEY = 'webhook-signature-key'
webhook_settings = override_settings(SQUARE_WEBHOOK_URL=URL, SQUARE_WEBHOOK_SIGNATURE_KEY=KEY)


def payload(**fields) -> dict:
    return {'merchant_id': 'M', 'type': 'invoice.updated', 'event_id': str(uuid.uuid4()),
            'created_at': '2026-12-04T10:00:00Z', 'location_id': 'L_DC',
            'data': {'type': 'invoice', 'id': 'inv_0001', 'object': {'invoice': {
                'id': 'inv_0001', 'order_id': 'ord_0001', 'title': 'Secret title',
                'primary_recipient': {'customer_id': 'cus_0001', 'email_address': EMAIL}}}}} | fields


@webhook_settings
class WebhookCase(EngineCase):
    def post(self, data, *, key=KEY, url=URL, raw=None, client=None, **headers):
        body = raw if raw is not None else json.dumps(data).encode()
        headers = {'x-square-hmacsha256-signature': signature.sign(key.encode(), url, body),
                   'square-environment': 'Fake'} | headers
        return (client or self.client).generic('POST', PATH, body, content_type='application/json', headers={
            name: value for name, value in headers.items() if value is not None})


class SignatureTests(WebhookCase):
    def test_good(self):
        response = self.post(payload())
        self.assertEqual((response.status_code, response.content), (200, b''))
        self.assertEqual(SquareEvent.objects.get().state, 'new')

    def test_no_csrf_token_is_needed(self):
        self.assertEqual(self.post(payload(), client=Client(enforce_csrf_checks=True)).status_code, 200)

    def test_bad(self):
        body = json.dumps(payload()).encode()
        good = signature.sign(KEY.encode(), URL, body)
        for headers in ({'x-square-hmacsha256-signature': None}, {'x-square-hmacsha256-signature': ''},
                        {'x-square-hmacsha256-signature': 'x'},
                        {'x-square-hmacsha256-signature': ('B' if good[0] == 'A' else 'A') + good[1:]},
                        {'x-square-hmacsha256-signature': signature.sign(b'other', URL, body)},
                        {'x-square-hmacsha256-signature': signature.sign(KEY.encode(), URL.rstrip('/'), body)},
                        {'x-square-hmacsha256-signature': signature.sign(KEY.encode(), URL, body + b' ')}):
            with self.subTest(headers):
                self.assertEqual(self.post(None, raw=body, **headers).status_code, 403)
        self.assertEqual(SquareEvent.objects.count(), 0)

    def test_signed_url_is_the_one_of_the_settings(self):
        """Not the URL of the request: the host header is the sender's."""
        self.assertEqual(self.post(payload(), url='http://testserver' + PATH).status_code, 403)

    def test_alert_over_ten(self):
        for count in range(12):
            self.post(payload(), key='wrong')
            self.assertEqual(len(mail.outbox), 0 if count < 10 else 1)

    def test_not_configured(self):
        for setting in ('SQUARE_WEBHOOK_URL', 'SQUARE_WEBHOOK_SIGNATURE_KEY'):
            with override_settings(**{setting: ''}):
                self.assertEqual(self.post(payload()).status_code, 503)
        self.assertEqual(SquareEvent.objects.count(), 0)

    def test_post_only(self):
        self.assertEqual(self.client.get(PATH).status_code, 405)


class BodyTests(WebhookCase):
    def test_over_size(self):
        self.assertEqual(self.post(None, raw=b'{"a":"' + b'x' * webhook.MAX_BODY + b'"}').status_code, 413)

    def test_read_raw(self):
        factory = RequestFactory()
        request = factory.post(PATH, b'abc', content_type='application/json')
        self.assertEqual(webhook.read_raw(request, 3), b'abc')
        request = factory.post(PATH, b'abcd', content_type='application/json')
        with self.assertRaises(webhook.BodyTooLarge):
            webhook.read_raw(request, 3)

    def test_read_raw_without_a_content_length(self):
        """A chunked proxy: Django would give an empty body."""
        for length in (None, '', 'x'):
            request = RequestFactory().post(PATH, b'', content_type='application/json')
            request.META.pop('CONTENT_LENGTH', None)
            if length is not None:
                request.META['CONTENT_LENGTH'] = length
            request.META['wsgi.input'] = io.BytesIO(b'abc')
            self.assertEqual(webhook.read_raw(request, 3), b'abc')
            request.META['wsgi.input'] = io.BytesIO(b'abcd')
            with self.assertRaises(webhook.BodyTooLarge):
                webhook.read_raw(request, 3)
        request.META.pop('wsgi.input')
        self.assertEqual(webhook.read_raw(request, 3), b'')

    def test_chunked_request(self):
        data = json.dumps(payload()).encode()
        request = RequestFactory().post(PATH, b'', content_type='application/json', headers={
            'x-square-hmacsha256-signature': signature.sign(KEY.encode(), URL, data)})
        request.META.pop('CONTENT_LENGTH', None)
        request.META['wsgi.input'] = io.BytesIO(data)
        self.assertEqual(webhook.square_webhook(request).status_code, 200)
        self.assertEqual(SquareEvent.objects.count(), 1)

    def test_shape(self):
        for raw in (b'x', b'[]', b'"x"', b'\xff\xfe', b'{}', json.dumps({'event_id': 'x'}).encode(),
                    json.dumps({'type': 'invoice.updated'}).encode(),
                    json.dumps({'type': 'invoice.updated', 'event_id': 'x' * 65}).encode(),
                    json.dumps({'type': ['x'], 'event_id': 'x'}).encode(),
                    json.dumps({'type': 'invoice.updated', 'event_id': {'a': 1}}).encode()):
            with self.subTest(raw):
                self.assertEqual(self.post(None, raw=raw).status_code, 400)
        self.assertTrue(any('do not understand' in message.subject for message in mail.outbox))
        self.assertEqual(SquareEvent.objects.count(), 0)

    def test_odd_but_usable(self):
        for data in (None, [], 'x', {'id': 5, 'type': 7}, {'id': '../x', 'object': []}):
            self.assertEqual(self.post(payload(data=data, created_at=5, location_id=[])).status_code, 200)
        self.assertEqual(set(SquareEvent.objects.values_list('object_id', flat=True)), {''})


class StoreTests(WebhookCase):
    def test_ids_only(self):
        self.post(payload(), **{'square-retry-number': '3'})
        event = SquareEvent.objects.get()
        self.assertEqual((event.event_type, event.object_type, event.object_id, event.location_id, event.environment,
                          event.retry_number, event.refs),
                         ('invoice.updated', 'invoice', 'inv_0001', 'L_DC', 'fake', 3,
                          {'order_id': 'ord_0001', 'customer_id': 'cus_0001'}))
        self.assertIsNotNone(event.event_created_at)
        stored = str(SquareEvent.objects.values().get())
        for value in (EMAIL, 'Secret title', 'merchant'):
            self.assertNotIn(value, stored)

    def test_refs(self):
        for data, refs in (
                ({'type': 'refund', 'id': 'ref_1', 'object': {'refund': {
                    'id': 'ref_1', 'payment_id': 'pay_1', 'order_id': 'ord_9', 'reason': EMAIL}}},
                 {'payment_id': 'pay_1', 'order_id': 'ord_9'}),
                ({'type': 'customer', 'id': 'cus_1', 'object': {'customer': {'id': 'cus_1', 'email_address': EMAIL},
                  'event_context': {'merge': {'from_customer_ids': ['cus_1', 'cus_2', 5, 'x y'],
                                              'to_customer_id': 'cus_3'}}}},
                 {'merge_from': ['cus_1', 'cus_2'], 'merge_to': 'cus_3'}),
                ({'type': 'customer', 'id': 'cus_1', 'object': {'event_context': {'merge': {
                    'from_customer_ids': 'cus_1', 'to_customer_id': ['x']}}}}, {}),
                ({'type': 'invoice', 'id': 'i', 'object': {'invoice': {'order_id': 'a b'}}}, {})):
            self.post(payload(data=data))
            self.assertEqual(SquareEvent.objects.latest('pk').refs, refs)

    def test_duplicate(self):
        data = payload()
        self.assertEqual([self.post(data).status_code for _ in range(3)], [200] * 3)
        self.assertEqual(SquareEvent.objects.count(), 1)

    def test_duplicate_is_not_queued_again(self):
        data = payload()
        with patch('billing.tasks.events.apply_square_event.delay') as queued:
            for _ in range(2):
                with self.captureOnCommitCallbacks(execute=True):
                    self.post(data)
        self.assertEqual(queued.call_count, 1)

    def test_parallel_delivery(self):
        with patch.object(SquareEvent.objects, 'get_or_create', side_effect=IntegrityError):
            self.assertEqual(self.post(payload()).status_code, 200)

    def test_environment_header(self):
        for said, state in ((None, 'new'), ('', 'new'), ('fake', 'new'), ('FAKE', 'new'), ('Production', 'ignored')):
            with patch('billing.tasks.events.apply_square_event.delay') as queued:
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertEqual(self.post(payload(), **{'square-environment': said}).status_code, 200)
            self.assertEqual(SquareEvent.objects.latest('pk').state, state)
            self.assertEqual(queued.called, state == 'new')
        self.assertTrue(any('another environment' in message.subject for message in mail.outbox))

    def test_broker_down(self):
        with patch('billing.tasks.events.apply_square_event.delay', side_effect=OSError), \
                self.assertLogs('billing.webhook', 'ERROR'), self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.post(payload()).status_code, 200)
        self.assertEqual(SquareEvent.objects.get().state, 'new')

    def test_off_stores_only(self):
        with override_settings(INVOICES_ENABLED='off'), patch('billing.tasks.events.apply_square_event.delay') as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post(payload()).status_code, 200)
        self.assertFalse(queued.called)
        self.assertEqual((SquareEvent.objects.get().state, self.ops()), ('new', []))

    def test_no_pii_in_logs(self):
        with self.assertLogs(level='DEBUG') as logs:
            self.post(payload())
            self.post(payload(), key='wrong')
            self.post(payload(), **{'square-environment': 'Production'})
            events.logger.info('end')
        text = '\n'.join(logs.output)
        for value in (EMAIL, KEY, 'Secret title'):
            self.assertNotIn(value, text)

    def test_real_flow(self):
        """Sent, paid and told by the webhooks of the fake Square alone."""
        invoice = self.sent(plan='deposit')
        self.square.emit()
        self.square.pay(invoice.square_invoice_id)
        self.deliver(self.square.emit())
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'Deposit Paid')
        self.assertEqual(set(SquareEvent.objects.values_list('state', flat=True)), {'done'})
        self.assertEqual(Invoice.objects.count(), 1)

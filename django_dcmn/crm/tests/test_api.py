"""Engine HTTP API (DESIGN §8.2, §8.3): related-services, jobs, panel-links."""

import bz2
import io
import json
import logging
import time
import uuid
import zlib
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied, TooManyFieldsSent
from django.core.signals import request_finished, request_started
from django.db import OperationalError, close_old_connections
from django.http import Http404, UnreadablePostError
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ParseError

from crm import messages
from crm.api_views import (
    BAD_REQUEST_MESSAGE, INTERNAL_BODY, OPTIONS_IGNORED_WARNING, PANEL_OPENING_MESSAGE, SUSPICIOUS_BODY,
    RelatedServicesView, SafeJSONParser,
)
from crm.models import EngineRequest, ServiceLink
from crm.panel.tokens import read_panel_token
from crm.tasks.links import run_service_link
from crm.tests.support import make_link, saved_quote
from crm.tests.test_auth import GMAIL_KEY, RULES_KEY, ZOHO_KEY, ApiTestCase
from django_dcmn import wsgi_guard
from crm.zoho import CIRCUIT_KEY, TOKEN_CACHE_KEY, TOKEN_URL
from quotes.models import GAQL_MODULE

FIXTURES = Path(__file__).resolve().parent / 'fixtures'


def open_circuit() -> None:
    cache.set(CIRCUIT_KEY, time.time() + 60, 60)


class RelatedServicesTests(ApiTestCase):
    def test_request_and_200_response_shape(self):
        response = self.post()

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {'ok', 'job_id', 'ref', 'state', 'message', 'open_url', 'results', 'warnings'})
        (result,) = body['results']
        link = ServiceLink.objects.get()
        self.assertEqual(result, {'service': 'apostille', 'status': 'created', 'module': 'Apostille_Services',
                                  'id': link.target_record_id, 'url': link.target_url,
                                  'tracking_id': link.tracking_id or None, 'link_id': link.pk,
                                  'created_at': result['created_at'], 'trigger': 'zoho_button'})
        self.assertEqual((body['ok'], body['state'], body['open_url'], body['warnings']),
                         (True, 'done', link.target_url, []))
        self.assertEqual(body['message'], 'Apostille created in Apostille Services. Opening it.')
        request = EngineRequest.objects.get(public_id=body['job_id'])
        self.assertEqual((request.caller, request.trigger, request.mode, request.client_request_id, request.ref),
                         ('zoho', 'zoho_button', 'create', f'{self.quote.zoho_record_id}:apostille', body['ref']))
        self.assertEqual(request.actor, {'kind': 'zoho_user', 'zoho_user_id': '6686316000000503001',
                                         'email': 'manager@example.com'})

    @override_settings(ENGINE_INLINE=False)
    def test_202_shape_with_poll_url(self):
        with self.captureOnCommitCallbacks() as callbacks:
            response = self.post()

        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertEqual((body['ok'], body['state'], body['open_url']), (True, 'running', None))
        self.assertEqual(body['poll_url'], f'/api/crm/v1/jobs/{body["job_id"]}/')
        (result,) = body['results']
        self.assertEqual((result['service'], result['status'], result['link_id']),
                         ('apostille', 'queued', ServiceLink.objects.get().pk))
        self.assertTrue(body['message'])
        self.assertEqual(self.zoho_writes(), [])
        self.assertTrue(callbacks)   # the link task runs after the commit

    def test_options_ignored_from_zoho_caller_with_warning(self):
        body = self.body(options={'force_spam': True, 'overrides': {'owner_id': '6686316000000999999'}})

        with self.assertLogs('crm.api_views', 'WARNING'):
            response = self.post(body=body)

        self.assertEqual(response.status_code, 200)
        self.assertIn('options_ignored: options are accepted from the DCMN panels only', response.json()['warnings'])
        (post,) = self.creates('Apostille_Services')
        self.assertNotIn('Owner', post.json['data'][0])
        stored = EngineRequest.objects.get(public_id=response.json()['job_id']).result
        self.assertIn('options_ignored: options are accepted from the DCMN panels only', stored['warnings'])

    def test_422_unknown_service(self):
        response = self.post(body=self.body(services=['teleport']))

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()['detail'], 'unknown_service')
        self.assertTrue(response.json()['message'])
        self.assertEqual(self.zoho_writes(), [])

    def test_409_in_progress(self):
        make_link(self.quote, 'apostille', state='creating', lease_until=timezone.now() + timedelta(seconds=30))

        response = self.post()

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['results'][0]['status'], 'in_progress')
        self.assertEqual(response.json()['message'], messages.IN_PROGRESS)

    def test_503_circuit_open_message(self):
        open_circuit()

        response = self.post()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['detail'], 'zoho_unavailable')
        self.assertEqual(response.json()['message'], messages.ZOHO_UNAVAILABLE)
        self.assertNoHttp()

    def test_every_body_has_message(self):
        responses = {
            '200': self.post(),
            '400': self.post(body={'api_version': 'rs.v1'}),
            '400 not json': self.client.post(self.url, data='{', content_type='application/json',
                                             HTTP_X_DCMN_KEY=self.zoho_key),
            '401': self.post(key=''),
            '403 scope': self.post(key=RULES_KEY),
            '404 job': self.get(reverse('crm_job', args=[uuid.uuid4()])),
            '405': self.client.put(self.url, data='{}', content_type='application/json',
                                   HTTP_X_DCMN_KEY=self.zoho_key),
            '422': self.post(body=self.body(services=['teleport'])),
        }
        with override_settings(CRM_ENGINE_MODE='off'):
            responses['503 disabled'] = self.post()
            responses['503 disabled GET'] = self.get(self.url, module=GAQL_MODULE, id=self.quote.zoho_record_id)
        real = saved_quote('v5_success', zoho_record_id='6686316000044444444')
        self.gaql_record(real)
        responses['403 test_only'] = self.post(body={**self.body(), 'source': {'module': GAQL_MODULE,
                                                                               'id': real.zoho_record_id}})
        responses['202'] = self.post(body=self.body(services=['apostille', 'embassy'], client_request_id='two'))

        for name, response in responses.items():
            with self.subTest(name):
                self.assertTrue(response.json().get('message'), response.json())
        self.assertEqual(responses['202'].status_code, 202)
        self.assertEqual(responses['403 test_only'].json()['detail'], 'test_only')

    def test_open_url_only_for_single_record(self):
        many = self.post(body=self.body(services=['apostille', 'embassy']))

        self.assertEqual(many.status_code, 202, many.json())
        self.assertIsNone(many.json()['open_url'])
        for link in ServiceLink.objects.all():
            run_service_link(link.pk)
        done = self.get(reverse('crm_job', args=[many.json()['job_id']])).json()
        self.assertEqual([r['status'] for r in done['results']], ['created', 'created'])
        self.assertIsNone(done['open_url'])   # two records: nothing to open
        one = self.post(body=self.body(services=['apostille'], client_request_id='again'))
        self.assertEqual(one.json()['results'][0]['status'], 'exists')
        self.assertEqual(one.json()['open_url'], one.json()['results'][0]['url'])

    @property
    def zoho_key(self) -> str:
        from crm.tests.test_auth import ZOHO_KEY

        return ZOHO_KEY


class StatusTests(ApiTestCase):
    def test_get_lines_summary(self):
        self.post()

        response = self.get(self.url, module=GAQL_MODULE, id=self.quote.zoho_record_id)

        self.assertEqual(response.status_code, 200)
        body = response.json()
        link = ServiceLink.objects.get()
        self.assertEqual(body['source'], {'kind': 'quote', 'key': f'qr:{self.quote.pk}',
                                          'ref_label': self.quote.reference})
        (line,) = body['lines']
        self.assertEqual({k: v for k, v in line.items() if k != 'done_by'}, {
            'service': 'apostille', 'label': 'Apostille', 'requested': True, 'state': 'created',
            'target_url': link.target_url, 'candidates': [], 'link_id': link.pk, 'carried_by': '',
            'lead_state': 'created'})
        self.assertRegex(line['done_by'], r'^button · \d{1,2} \w{3} \d{2}:\d{2}$')
        self.assertEqual(body['message'], '1 of 1 services are in Zoho.')
        writes = len(self.zoho_writes())
        self.get(self.url, module=GAQL_MODULE, id=self.quote.zoho_record_id)
        self.assertEqual(len(self.zoho_writes()), writes)   # the GET writes nothing
        self.assertEqual(self.get(self.url, module=GAQL_MODULE, id='abc').status_code, 400)


class JobTests(ApiTestCase):
    def test_job_poll_states(self):
        with override_settings(ENGINE_INLINE=False):
            job_id = self.post().json()['job_id']
        url = reverse('crm_job', args=[job_id])

        running = self.get(url).json()
        self.assertEqual((running['ok'], running['state'], running['job_id']), (True, 'running', job_id))
        self.assertEqual(running['results'][0]['status'], 'queued')
        self.assertIsNone(running['open_url'])

        run_service_link(ServiceLink.objects.get().pk)
        done = self.get(url).json()
        self.assertEqual(done['state'], 'done')
        self.assertEqual(done['results'][0]['status'], 'created')
        self.assertEqual(done['open_url'], ServiceLink.objects.get().target_url)
        self.assertTrue(done['message'])

        missing = self.get(reverse('crm_job', args=[uuid.uuid4()]))
        self.assertEqual((missing.status_code, missing.json()['detail']), (404, 'not_found'))
        self.assertTrue(missing.json()['message'])


class PanelLinkTests(ApiTestCase):
    url = reverse('crm_panel_links')

    def link_body(self, **changes) -> dict:
        return {**json.loads((FIXTURES / 'deluge_panel_link.json').read_text()),
                'source': {'module': GAQL_MODULE, 'id': self.quote.zoho_record_id}, **changes}

    def test_url_token_ttl_900_and_single_use(self):
        response = self.post(body=self.link_body())

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body['ok'], body['expires_in'], body['message']), (True, 900, PANEL_OPENING_MESSAGE))
        prefix = f'{settings.BASE_URL}/crm/panel/?t='
        self.assertTrue(body['url'].startswith(prefix))
        token = body['url'][len(prefix):]
        self.assertNotIn('manager@example.com', token)
        stored = EngineRequest.objects.get(trigger='panel_link')
        self.assertEqual((stored.caller, stored.mode, stored.state, stored.source_key),
                         ('zoho', 'panel', 'done', f'qr:{self.quote.pk}'))
        self.assertNotIn(token, json.dumps(stored.result))

        later = time.time() + 901
        with patch('django.core.signing.time.time', return_value=later), self.assertRaises(Exception) as expired:
            read_panel_token(token)
        self.assertEqual(type(expired.exception).__name__, 'SignatureExpired')

        first = self.client.get(f'/crm/panel/?t={token}')
        again = self.client.get(f'/crm/panel/?t={token}')
        self.assertEqual((first.status_code, again.status_code), (200, 403))

    def test_cold_token_refresh_and_read_share_one_deadline(self):
        cache.delete(TOKEN_CACHE_KEY)
        clock = [1000.0]
        crm = self.http.handler

        def slow_refresh(call):
            if call.url == TOKEN_URL:
                clock[0] += 4.5                                    # accounts.zoho.com took 4.5 s
            return crm(call)

        self.http.handler = slow_refresh
        with patch('crm.api_views.time.monotonic', lambda: clock[0]), \
                patch('crm.zoho.time.monotonic', lambda: clock[0]):
            response = self.post(body=self.link_body())

        self.assertEqual((response.status_code, response.json()['detail']), (503, 'zoho_unavailable'))
        self.assertEqual([c.url for c in self.http.calls], [TOKEN_URL])   # no GET started past the deadline
        self.assertEqual(self.http.calls[0].timeout, (1.0, 4.0))

    def test_answers_json_whatever_the_accept_header(self):
        response = self.post(body=self.link_body(), HTTP_ACCEPT='text/html, image/gif, *; q=.2, */*; q=.2')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertTrue(response.json()['ok'])

    def test_panel_link_only_add_service(self):
        response = self.post(body=self.link_body(action='create_service'))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['detail'], 'bad_action')
        self.assertTrue(response.json()['message'])
        refused = EngineRequest.objects.get()
        self.assertEqual((refused.state, refused.error_code, refused.trigger), ('refused', 'bad_action', 'panel_link'))
        self.assertNoHttp()

    def test_panel_link_test_only_refuses_real_record(self):
        real = saved_quote('v5_success', zoho_record_id='6686316000044444444')
        self.gaql_record(real)

        response = self.post(body=self.link_body(source={'module': GAQL_MODULE, 'id': real.zoho_record_id}))

        self.assertEqual(response.status_code, 403)
        self.assertEqual((response.json()['detail'], response.json()['message']), ('test_only', messages.TEST_ONLY))
        self.assertNotIn('url', response.json())
        with override_settings(CRM_ENGINE_TEST_ONLY=False):
            self.assertEqual(self.post(body=self.link_body(source={'module': GAQL_MODULE,
                                                                   'id': real.zoho_record_id})).status_code, 200)

    @override_settings(CRM_PANEL_LINK_ALERT_HOUR=2)
    def test_panel_link_spike_alert(self):
        statuses = [self.post(body=self.link_body()).status_code for _ in range(4)]

        self.assertEqual(statuses, [200, 200, 200, 200])   # links are still minted
        (alert,) = mail.outbox
        self.assertIn('panel links', alert.subject)
        self.assertIn('threshold 2', alert.body)
        self.assertNotIn('manager@example.com', alert.body)
        self.assertNotIn(self.quote.full_name, alert.body)

    def test_error_bodies_carry_message(self):
        responses = {
            '400 body': self.post(body={'action': 'add_service'}),
            '400 action': self.post(body=self.link_body(action='delete')),
            '401': self.post(body=self.link_body(), key=''),
            '403 scope': self.post(body=self.link_body(), key=RULES_KEY),
            '403 module': self.post(body=self.link_body(source={'module': 'Deals', 'id': '1'})),
            '404 source': self.post(body=self.link_body(source={'module': GAQL_MODULE, 'id': '6686316000000000001'})),
        }
        with override_settings(CRM_ENGINE_MODE='off'):
            responses['503 disabled'] = self.post(body=self.link_body())
        open_circuit()
        responses['503 circuit'] = self.post(body=self.link_body())

        expected = {'400 body': 400, '400 action': 400, '401': 401, '403 scope': 403, '403 module': 403,
                    '404 source': 404, '503 disabled': 503, '503 circuit': 503}
        for name, response in responses.items():
            with self.subTest(name):
                self.assertEqual(response.status_code, expected[name])
                self.assertTrue(response.json().get('message'))
                self.assertFalse(response.json()['ok'])


class InternalErrorTests(ApiTestCase):
    """A crash anywhere in a CRM API call answers `INTERNAL_BODY` as JSON 500, never Django's HTML page: the Deluge
    function reads `message` only from a body that starts with `{`."""

    def call(self, send):
        """Run one crashing call; returns (response, the crm.api_views log lines)."""
        with self.assertLogs('crm.api_views', 'ERROR') as logs, self.assertLogs('django.request', 'ERROR'):
            response = send()
        return response, '\n'.join(logs.output)

    def assertJson500(self, response):
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertEqual(response.json(), INTERNAL_BODY)
        self.assertNotIn(b'<html', response.content.lower())

    def test_status_get_crash_is_json_and_not_audited(self):
        with patch('crm.api_views.source_lines', side_effect=RuntimeError('boom')):
            response, logs = self.call(lambda: self.get(self.url, module=GAQL_MODULE, id=self.quote.zoho_record_id))

        self.assertJson500(response)
        self.assertIn('crm_api_unhandled view=RelatedServicesView method=GET', logs)
        self.assertFalse(EngineRequest.objects.exists())   # polls and status reads are never audited

    def test_job_get_crash_is_json(self):
        job_id = self.post().json()['job_id']
        with patch('crm.api_views.job_answer', side_effect=RuntimeError('boom')):
            response, _ = self.call(lambda: self.get(reverse('crm_job', args=[job_id])))

        self.assertJson500(response)
        self.assertEqual(EngineRequest.objects.count(), 1)   # only the POST that made the job

    def test_related_services_post_crash_audited_once_as_failed(self):
        with patch('crm.api_views.RelatedServicesRequest', side_effect=RuntimeError('boom')):
            response, logs = self.call(lambda: self.post())

        self.assertJson500(response)
        self.assertIn('Traceback', logs)
        failed = EngineRequest.objects.get()
        self.assertEqual((failed.caller, failed.state, failed.error_code, failed.http_status),
                         ('zoho', 'failed', 'internal', 500))
        self.assertEqual(failed.result, INTERNAL_BODY)
        self.assertEqual(self.zoho_writes(), [])

    def test_panel_link_crash_audited_as_panel_link(self):
        with patch('crm.api_views.make_panel_url', side_effect=RuntimeError('boom')):
            response, _ = self.call(lambda: self.post(reverse('crm_panel_links'), body=PanelLinkTests.link_body(self)))

        self.assertJson500(response)
        failed = EngineRequest.objects.get()
        self.assertEqual((failed.caller, failed.mode, failed.trigger, failed.state, failed.error_code),
                         ('zoho', 'panel', 'panel_link', 'failed', 'internal'))
        self.assertEqual((failed.source_module, failed.source_record_id), (GAQL_MODULE, self.quote.zoho_record_id))

    def test_throttle_crash_is_json(self):
        with patch('crm.auth.CallerKeyThrottle.allow_request', side_effect=ConnectionError('cache down')):
            response, _ = self.call(lambda: self.post())

        self.assertJson500(response)
        self.assertEqual(EngineRequest.objects.get().state, 'failed')
        self.assertEqual(self.zoho_writes(), [])

    def test_auth_crash_is_json(self):
        with patch('crm.auth.match_key', side_effect=RuntimeError('boom')):
            response, logs = self.call(lambda: self.post())

        self.assertJson500(response)
        self.assertNotIn('crm_api_audit_failed', logs)   # no key matched: no audit, and auth is not re-run
        self.assertFalse(EngineRequest.objects.exists())

    def test_keyless_crash_writes_no_row(self):
        with patch('crm.auth._count_ignored_tokens', side_effect=RuntimeError('boom')):
            response, logs = self.call(lambda: self.post(key=''))

        self.assertJson500(response)
        self.assertNotIn('crm_api_audit_failed', logs)
        self.assertFalse(EngineRequest.objects.exists())   # a keyless caller cannot add rows to the digest

    def test_auth_crash_once_is_not_re_run_by_the_audit_gate(self):
        # The crash happens once only: a gate that re-ran auth (`request.user`) would find the key and audit.
        for key in (ZOHO_KEY, ''):
            with self.subTest(keyed=bool(key)), \
                    patch('crm.auth._count_ignored_tokens', side_effect=[RuntimeError('boom')] + [None] * 5) as count:
                response, logs = self.call(lambda: self.post(key=key))

                self.assertJson500(response)
                self.assertEqual(count.call_count, 1)
                self.assertNotIn('crm_api_audit_failed', logs)
                self.assertFalse(EngineRequest.objects.exists())

    def test_deeply_nested_body_is_a_json_4xx_not_a_crash(self):
        deep = '[' * 60_000   # under MAX_BYTES; json raises RecursionError (not ValueError) for this
        keyless = self.client.post(self.url, data=deep, content_type='application/json')
        keyed = self.client.post(self.url, data=deep, content_type='application/json', HTTP_X_DCMN_KEY=ZOHO_KEY)

        self.assertEqual((keyless.status_code, keyless.json()['detail']), (401, 'unauthorized'))
        self.assertEqual(keyed.status_code, 400, keyed.content[:200])
        self.assertEqual(keyed['Content-Type'], 'application/json')
        self.assertFalse(keyed.json()['ok'])
        self.assertTrue(keyed.json()['message'])
        self.assertFalse(EngineRequest.objects.filter(caller='').exists())   # nothing anonymous
        self.assertEqual(self.zoho_writes(), [])

    def test_scope_refusal_is_audited_once_when_a_later_step_crashes(self):
        # permission_denied audits the refusal, then its log line fails: the crash audit must not add a second row.
        real_warning = logging.getLogger('crm.api_views').warning

        def warning(msg, *args, **kwargs):
            if msg.startswith('crm_scope_refused'):
                raise RuntimeError('log handler down')
            return real_warning(msg, *args, **kwargs)

        with patch('crm.api_views.logger.warning', side_effect=warning):
            response, logs = self.call(lambda: self.post(key=GMAIL_KEY))   # gmail may not POST related-services

        self.assertJson500(response)
        self.assertNotIn('crm_api_audit_failed', logs)
        refused = EngineRequest.objects.get()
        self.assertEqual((refused.caller, refused.error_code, refused.http_status, refused.state),
                         ('gmail', 'scope', 403, 'refused'))

    def test_audit_failure_still_answers_json(self):
        with patch('crm.api_views.RelatedServicesRequest', side_effect=RuntimeError('boom')), \
                patch('crm.api_views.record_call', side_effect=OperationalError('db down')):
            response, logs = self.call(lambda: self.post())

        self.assertJson500(response)
        self.assertIn('crm_api_audit_failed view=RelatedServicesView', logs)

    def test_render_crash_is_json(self):
        job_id = self.post().json()['job_id']
        with patch('crm.api_views.job_answer', return_value={'ok': True, 'x': object()}):
            response, logs = self.call(lambda: self.get(reverse('crm_job', args=[job_id])))

        self.assertJson500(response)
        self.assertIn('stage=dispatch', logs)

    @override_settings(DEBUG=True)
    def test_debug_crash_is_still_json(self):
        with patch('crm.api_views.RelatedServicesRequest', side_effect=RuntimeError('boom')):
            response, _ = self.call(lambda: self.post())

        self.assertJson500(response)

    def test_django_404_and_403_keep_their_codes(self):
        job_id = self.post().json()['job_id']
        url = reverse('crm_job', args=[job_id])
        with patch('crm.api_views.job_answer', side_effect=Http404):
            missing = self.get(url)
        with patch('crm.api_views.job_answer', side_effect=DjangoPermissionDenied):
            denied = self.get(url)

        self.assertEqual((missing.status_code, missing.json()['detail']), (404, 'not_found'))
        self.assertEqual((denied.status_code, denied.json()['detail']), (403, 'scope'))
        self.assertTrue(missing.json()['message'] and denied.json()['message'])

    def test_panel_link_count_failure_still_mints_the_link(self):
        with patch('crm.api_views._count_panel_link', side_effect=RuntimeError('cache down')), \
                self.assertLogs('crm.api_views', 'ERROR') as logs:
            response = self.post(reverse('crm_panel_links'), body=PanelLinkTests.link_body(self))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['url'])
        self.assertIn('panel_link_count_failed', '\n'.join(logs.output))
        self.assertEqual(EngineRequest.objects.get().state, 'done')   # one row: no second, failed audit

    def test_warnings_store_failure_still_answers(self):
        body = self.body(options={'force_spam': True})
        with patch('crm.api_views.redact_result', side_effect=RuntimeError('boom')), \
                self.assertLogs('crm.api_views', 'WARNING') as logs:
            response = self.post(body=body)

        self.assertEqual(response.status_code, 200)
        self.assertIn(OPTIONS_IGNORED_WARNING, response.json()['warnings'])
        self.assertIn('crm_warnings_store_failed', '\n'.join(logs.output))
        self.assertEqual(EngineRequest.objects.get().state, 'done')


class HostileBodyTests(ApiTestCase):
    """Auth reads the body before the key is checked, so whatever anyone sends is answered as JSON — 400 with a key,
    401 without — never a crash, a 500, an anonymous row or an `internal` audit."""

    def send(self, data, *, key=ZOHO_KEY, url=None, charset=''):
        headers = {'HTTP_X_DCMN_KEY': key} if key else {}
        content_type = f'application/json; charset={charset}' if charset else 'application/json'
        return self.client.generic('POST', url or self.url, data=data, content_type=content_type, **headers)

    def assertRefused(self, data, *, url=None, charset=''):
        if isinstance(data, dict):
            data = json.dumps(data)   # ensure_ascii: a surrogate or NUL travels as a `\u` escape
        if isinstance(data, str):
            data = data.encode()
        keyless = self.send(data, key='', url=url, charset=charset)
        keyed = self.send(data, url=url, charset=charset)

        self.assertEqual((keyless.status_code, keyless.json()['detail']), (401, 'unauthorized'))
        self.assertEqual(keyed.status_code, 400, keyed.content[:300])
        self.assertEqual(keyed['Content-Type'], 'application/json')
        self.assertFalse(keyed.json()['ok'])
        self.assertTrue(keyed.json()['message'])
        # The parser refused the whole body (DRF then reads it as empty), so even the valid `source` is missing:
        # not a serializer refusing one field of a body that was parsed.
        self.assertEqual(keyed.json()['detail'], 'bad_request')
        self.assertIn('source', keyed.json()['errors'])
        self.assertTrue(EngineRequest.objects.filter(caller='zoho', error_code='bad_request').exists())
        self.assertFalse(EngineRequest.objects.filter(caller='').exists())
        self.assertFalse(EngineRequest.objects.filter(error_code='internal').exists())
        self.assertEqual(self.zoho_writes(), [])

    def test_nesting_deep_enough_to_break_str_is_a_400(self):
        # Far past MAX_DEPTH but under MAX_BYTES, so the depth guard, not the size cap, refuses it. Thousands of
        # levels is where Python itself gives out (on 3.14 `json` from about 19k, DRF's `str()` of a field value
        # from about 16.5k): whichever fails first, the answer is the same ParseError.
        deep = '{"":[' * 9_000 + '1' + ']}' * 9_000   # 18 000 levels
        link = json.dumps(PanelLinkTests.link_body(self))
        for body, url in ((f'{json.dumps(self.body())[:-1]}, "api_version": {deep}}}', None),
                          (f'{link[:-1]}, "action": {deep}}}', reverse('crm_panel_links'))):
            with self.subTest(url=url or self.url):
                self.assertLessEqual(len(body.encode()), SafeJSONParser.MAX_BYTES)
                with self.assertRaisesMessage(ParseError, 'nested too deeply'):
                    SafeJSONParser().parse(io.BytesIO(body.encode()))
                self.assertRefused(body, url=url)

    def test_nesting_one_past_the_limit_is_a_400(self):
        arrays = SafeJSONParser.MAX_DEPTH - 1   # body (1) + options (2) + arrays → MAX_DEPTH + 1
        self.assertRefused(json.dumps(self.body())[:-1] + ', "options": {"a": ' + '[' * arrays + ']' * arrays + '}}')

    def test_unstorable_text_is_a_400(self):
        for changes in ({'api_version': '\ud800'}, {'mode': '\udfff'}, {'trigger': 'zoho_button\ud800'},
                        {'api_version': 'rs.v1\x00'}, {'client_request_id': 'a\x00b'}, {'x\x00': 1}):
            with self.subTest(changes=repr(changes)):
                self.assertRefused(self.body(**changes))

    def test_non_finite_number_is_a_400(self):
        self.assertRefused(json.dumps(self.body())[:-1] + ', "x": 1e400}')

    def test_body_over_the_cap_is_a_400(self):
        self.assertRefused(self.body(pad='x' * (SafeJSONParser.MAX_BYTES + 1)))

    def test_codec_charset_is_never_decoded(self):
        plain = json.dumps(self.body()).encode()
        for charset, data in (('zlib', zlib.compress(plain)), ('bz2', bz2.compress(plain)), ('rot13', plain),
                              ('zlib', b'x\x9c' + b'\x00' * 40), ('punycode', b'a' * 60_000), ('idna', plain),
                              ('utf-7', plain), ('cp037', plain.decode().encode('cp037'))):
            with self.subTest(charset=charset):
                self.assertRefused(data, charset=charset)

    def test_a_text_charset_is_still_read(self):
        for charset in ('UTF-8', 'utf8', 'us-ascii', 'latin-1', 'windows-1252', 'utf-16'):
            with self.subTest(charset=charset):
                body = self.body(client_request_id=f'{self.quote.zoho_record_id}:{charset}')
                response = self.send(json.dumps(body).encode(charset), charset=charset)
                self.assertIn(response.status_code, (200, 202), response.content[:300])

    def test_a_body_at_the_cap_is_still_read(self):
        body = self.body()
        body['pad'] = ''
        body['pad'] = 'x' * (SafeJSONParser.MAX_BYTES - len(json.dumps(body)))
        self.assertEqual(len(json.dumps(body)), SafeJSONParser.MAX_BYTES)
        response = self.post(body=body)
        self.assertIn(response.status_code, (200, 202), response.content[:300])


class SafeJSONParserTests(SimpleTestCase):
    def parse(self, raw: bytes, encoding='utf-8'):
        return SafeJSONParser().parse(io.BytesIO(raw), parser_context={'encoding': encoding})

    def assertParseError(self, raw: bytes, encoding='utf-8'):
        with self.assertRaises(ParseError):
            self.parse(raw, encoding)

    def test_depth(self):
        limit = SafeJSONParser.MAX_DEPTH
        self.parse(b'[' * limit + b']' * limit)
        self.parse(b'{"a":' * limit + b'1' + b'}' * limit)
        self.parse(b'{"a":' * (limit - 1) + b'{"' + b'k' * 99 + b'":1}' + b'}' * (limit - 1))   # keys add no depth
        self.assertParseError(b'[' * (limit + 1) + b']' * (limit + 1))
        self.assertParseError(b'{"a":' * (limit + 1) + b'1' + b'}' * (limit + 1))
        self.assertParseError(b'{"a":[' * 17 + b'1' + b']}' * 17)
        self.assertParseError(b'[' * 60_000)   # json's own RecursionError

    def test_size(self):
        limit = SafeJSONParser.MAX_BYTES
        self.assertEqual(self.parse(b'"' + b'x' * (limit - 2) + b'"'), 'x' * (limit - 2))
        stream = io.BytesIO(b' ' * 1_000_000)
        with self.assertRaises(ParseError):
            SafeJSONParser().parse(stream, parser_context={'encoding': 'utf-8'})
        self.assertEqual(stream.tell(), limit + 1)   # the rest is never read

    def test_short_reads_are_joined(self):
        class Trickle(io.BytesIO):
            def read(self, size=-1, /):
                return super().read(min(size, 3) if size and size > 0 else size)

        self.assertEqual(SafeJSONParser().parse(Trickle(b'{"a": [1, 2, 3]}'), parser_context={}), {'a': [1, 2, 3]})

    def test_client_gone_mid_body(self):
        class Gone:
            def read(self, size=-1, /):
                raise UnreadablePostError('connection reset')

        with self.assertRaises(ParseError):
            SafeJSONParser().parse(Gone(), parser_context={'encoding': 'utf-8'})

    def test_text(self):
        self.assertEqual(self.parse(b'{"a": "\\ud83d\\ude00"}'), {'a': '\U0001F600'})   # a surrogate pair is fine
        self.assertEqual(self.parse('{"a": "é"}'.encode('utf-16'), 'utf-16'), {'a': 'é'})
        for raw in (b'{"a": "\\ud800"}', b'{"a": "\\udfff x"}', b'{"\\u0000": 1}', b'["a\\u0000"]', b'\xff',
                    b'\xef\xbb\xbf{}'):
            with self.subTest(raw=raw):
                self.assertParseError(raw)

    def test_numbers(self):
        self.assertEqual(self.parse(b'[1e308, -1, 0.5]'), [1e308, -1, 0.5])
        for raw in (b'[1e400]', b'[-1e400]', b'[NaN]', b'[Infinity]', b'[' + b'9' * 5000 + b']'):
            with self.subTest(raw=raw[:20]):
                self.assertParseError(raw)

    def test_codecs(self):
        for encoding in ('zlib', 'bz2', 'rot13', 'base64', 'hex', 'no-such-codec', 'punycode', 'idna', 'utf-7',
                         'cp037', 'unicode_escape', 'raw_unicode_escape', 'mbcs'):
            with self.subTest(encoding=encoding):
                stream = io.BytesIO(b'{}' + b'a' * 1000)
                with self.assertRaisesMessage(ParseError, 'charset not accepted'):
                    SafeJSONParser().parse(stream, parser_context={'encoding': encoding})
                self.assertEqual(stream.tell(), 0)   # refused before a byte is read, never decoded

    def test_text_charsets(self):
        for encoding in ('utf-8', 'UTF8', 'utf-8-sig', 'utf-16', 'utf-16-le', 'utf-16be', 'utf-32', 'utf-32-be',
                         'ascii', 'us-ascii', 'latin-1', 'iso-8859-1', 'cp1252', 'windows-1252'):
            with self.subTest(encoding=encoding):
                self.assertEqual(self.parse('{"a": "x"}'.encode(encoding), encoding), {'a': 'x'})
        self.assertEqual(SafeJSONParser().parse(io.BytesIO(b'{}'), parser_context={}), {})   # no charset: UTF-8


class SuspiciousRequestTests(ApiTestCase):
    """Django's SuspiciousOperation (more query fields than DATA_UPLOAD_MAX_NUMBER_FIELDS) is the caller's fault:
    a JSON 400, as Django itself would answer, never the JSON 500 of a crash; logged without a traceback."""

    def too_many_fields(self) -> str:
        return '&'.join(f'f{i}=1' for i in range(settings.DATA_UPLOAD_MAX_NUMBER_FIELDS + 1))

    def assertSuspicious(self, response, logs):
        self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertEqual(response.json(), SUSPICIOUS_BODY)
        self.assertIn('crm_api_suspicious', logs)
        self.assertNotIn('Traceback', logs)

    def test_too_many_query_fields_is_a_json_400_on_every_endpoint(self):
        calls = {'status GET': ('GET', self.url), 'related-services POST': ('POST', self.url),
                 'jobs GET': ('GET', reverse('crm_job', args=[uuid.uuid4()])),
                 'panel-links POST': ('POST', reverse('crm_panel_links'))}
        for name, (method, url) in calls.items():
            for key in (ZOHO_KEY, ''):
                with self.subTest(name, keyed=bool(key)), self.assertLogs('crm.api_views', 'WARNING') as logs:
                    headers = {'HTTP_X_DCMN_KEY': key} if key else {}
                    data = json.dumps(self.body()) if method == 'POST' else ''
                    response = self.client.generic(method, f'{url}?{self.too_many_fields()}', data=data,
                                                   content_type='application/json', **headers)
                    self.assertSuspicious(response, '\n'.join(logs.output))
                    self.assertIn('kind=TooManyFieldsSent', '\n'.join(logs.output))

        # Auth reads the query string before it checks the key: nothing is written, nothing reaches Zoho.
        self.assertFalse(EngineRequest.objects.exists())
        self.assertEqual(self.zoho_writes(), [])

    def test_suspicious_outside_drf_handling_is_a_json_400_too(self):
        with patch.object(RelatedServicesView, 'initialize_request', side_effect=TooManyFieldsSent('x')), \
                self.assertLogs('crm.api_views', 'WARNING') as logs:
            response = self.post()

        self.assertSuspicious(response, '\n'.join(logs.output))
        self.assertFalse(EngineRequest.objects.exists())


class WsgiGuardTests(ApiTestCase):
    """gunicorn serves `django_dcmn.wsgi.application`. Django builds the request before its own exception handling,
    and building it can raise; that too is a JSON answer, never gunicorn's HTML 500."""

    def call(self, *, method='GET', path=None, query='', content_type='application/json', body=b'', **headers):
        from django_dcmn import wsgi
        environ = {
            'REQUEST_METHOD': method, 'SCRIPT_NAME': '', 'PATH_INFO': path or self.url, 'QUERY_STRING': query,
            'CONTENT_TYPE': content_type, 'CONTENT_LENGTH': str(len(body)), 'SERVER_NAME': 'testserver',
            'SERVER_PORT': '80', 'SERVER_PROTOCOL': 'HTTP/1.1', 'wsgi.version': (1, 0), 'wsgi.url_scheme': 'http',
            'wsgi.input': io.BytesIO(body), 'wsgi.errors': io.StringIO(), 'wsgi.multithread': False,
            'wsgi.multiprocess': True, 'wsgi.run_once': False, **headers,
        }
        answer = {}

        def start_response(status, response_headers, exc_info=None):
            answer.update(status=status, headers=dict(response_headers))

        # As Django's test client does: the per-request connection clean-up would close the test's transaction.
        request_started.disconnect(close_old_connections)
        request_finished.disconnect(close_old_connections)
        try:
            result = wsgi.application(environ, start_response)
            try:
                content = b''.join(result)
            finally:
                if hasattr(result, 'close'):
                    result.close()
        finally:
            request_started.connect(close_old_connections)
            request_finished.connect(close_old_connections)
        return answer['status'], answer['headers'], content

    def assertGuarded400(self, answer, logs, kind):
        status, headers, content = answer
        self.assertEqual(status, '400 Bad Request')
        self.assertEqual(headers['Content-Type'], 'application/json')
        self.assertEqual(json.loads(content), wsgi_guard.BAD_REQUEST_BODY)
        self.assertIn(f'wsgi_bad_request method=GET kind={kind}', '\n'.join(logs.output))

    def test_codec_charset_with_a_query_string_is_a_json_400(self):
        with self.assertLogs('django_dcmn.wsgi', 'WARNING') as logs:
            answer = self.call(query=f'module={GAQL_MODULE}', content_type='application/json; charset=zlib')
        self.assertGuarded400(answer, logs, 'LookupError')

    def test_undefined_charset_with_a_query_string_is_a_json_400(self):
        with self.assertLogs('django_dcmn.wsgi', 'WARNING') as logs:
            answer = self.call(query=f'module={GAQL_MODULE}', content_type='application/json; charset=undefined')
        self.assertGuarded400(answer, logs, 'UnicodeError')

    def test_a_server_bug_of_a_caller_error_type_is_a_json_500_with_its_traceback(self):
        # e.g. a URLconf that fails to import on a missing env var (KeyError): not the caller's fault.
        from django_dcmn import wsgi
        with patch.object(wsgi.django_application, 'get_response', side_effect=KeyError('MISSING_ENV')), \
                self.assertLogs('django_dcmn.wsgi', 'ERROR') as logs:
            status, headers, content = self.call(query=f'module={GAQL_MODULE}')
        self.assertEqual((status, headers['Content-Type']), ('500 Internal Server Error', 'application/json'))
        self.assertEqual(json.loads(content), wsgi_guard.INTERNAL_BODY)
        self.assertIn('Traceback', '\n'.join(logs.output))

    def test_too_many_query_fields_with_a_charset_is_a_json_400(self):
        fields = '&'.join(f'f{i}=1' for i in range(settings.DATA_UPLOAD_MAX_NUMBER_FIELDS + 1))
        with self.assertLogs('django_dcmn.wsgi', 'WARNING') as logs:
            answer = self.call(query=fields, content_type='application/json; charset=utf-8')
        self.assertGuarded400(answer, logs, 'TooManyFieldsSent')

    def test_too_many_query_fields_without_a_charset_is_answered_by_the_view(self):
        fields = '&'.join(f'f{i}=1' for i in range(settings.DATA_UPLOAD_MAX_NUMBER_FIELDS + 1))
        with self.assertLogs('crm.api_views', 'WARNING'):
            status, headers, content = self.call(query=fields)
        self.assertEqual((status, headers['Content-Type']), ('400 Bad Request', 'application/json'))
        self.assertEqual(json.loads(content), SUSPICIOUS_BODY)

    def test_a_normal_request_passes_through(self):
        status, headers, content = self.call(query=f'module={GAQL_MODULE}&id={self.quote.zoho_record_id}',
                                             HTTP_X_DCMN_KEY=ZOHO_KEY)
        self.assertEqual((status, headers['Content-Type']), ('200 OK', 'application/json'))
        self.assertTrue(json.loads(content)['ok'])
        status, _, content = self.call(method='POST', body=json.dumps(self.body()).encode())   # no key
        self.assertEqual((status, json.loads(content)['detail']), ('401 Unauthorized', 'unauthorized'))


class WsgiGuardUnitTests(SimpleTestCase):
    def run_app(self, app):
        answer = {}

        def start_response(status, headers, exc_info=None):
            answer.update(status=status, headers=dict(headers))

        content = b''.join(wsgi_guard.guarded_call(app, {'REQUEST_METHOD': 'POST'}, start_response))
        return answer['status'], answer['headers'], content

    def test_a_server_bug_before_the_answer_is_a_json_500(self):
        def app(environ, start_response):
            raise RuntimeError('boom')

        with self.assertLogs('django_dcmn.wsgi', 'ERROR') as logs:
            status, headers, content = self.run_app(app)
        self.assertEqual((status, headers['Content-Type']), ('500 Internal Server Error', 'application/json'))
        self.assertEqual(json.loads(content), wsgi_guard.INTERNAL_BODY)
        self.assertEqual(headers['Content-Length'], str(len(content)))
        self.assertIn('Traceback', '\n'.join(logs.output))

    def test_an_unreadable_request_is_a_json_400(self):
        # GuardedWSGIRequest marks what Django's WSGIRequest raises while it reads the caller's request.
        for exc in (TooManyFieldsSent('x'), LookupError('zlib'), UnicodeError('undefined')):
            with self.subTest(kind=type(exc).__name__), self.assertLogs('django_dcmn.wsgi', 'WARNING') as logs:
                with patch('django.core.handlers.wsgi.WSGIRequest.__init__', side_effect=exc):
                    status, _, content = self.run_app(
                        lambda environ, start_response: wsgi_guard.GuardedWSGIRequest(environ))
                self.assertEqual(status, '400 Bad Request')
                self.assertEqual(json.loads(content), wsgi_guard.BAD_REQUEST_BODY)
                self.assertIn(f'kind={type(exc).__name__}', '\n'.join(logs.output))
                self.assertNotIn('Traceback', '\n'.join(logs.output))

    def test_an_environ_the_server_left_a_key_out_of_is_a_json_500(self):
        # KeyError is a LookupError, but a missing REQUEST_METHOD / wsgi.input is the server's bug, not the caller's.
        for missing in ('REQUEST_METHOD', 'wsgi.input'):
            environ = {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/', 'wsgi.input': io.BytesIO()}
            del environ[missing]
            with self.subTest(missing=missing), self.assertRaises(KeyError):
                wsgi_guard.GuardedWSGIRequest(environ)

    def test_the_same_error_types_from_elsewhere_are_a_json_500(self):
        for exc in (TooManyFieldsSent('x'), KeyError('MISSING_ENV'), ValueError('bad setting')):
            def app(environ, start_response, exc=exc):
                raise exc

            with self.subTest(kind=type(exc).__name__), self.assertLogs('django_dcmn.wsgi', 'ERROR') as logs:
                status, _, content = self.run_app(app)
                self.assertEqual(status, '500 Internal Server Error')
                self.assertEqual(json.loads(content), wsgi_guard.INTERNAL_BODY)
                self.assertIn('Traceback', '\n'.join(logs.output))

    def test_an_exception_after_the_headers_goes_to_the_server(self):
        def app(environ, start_response):
            start_response('200 OK', [('Content-Type', 'application/json')])
            raise RuntimeError('boom')

        with self.assertRaises(RuntimeError):
            wsgi_guard.guarded_call(app, {}, lambda status, headers, exc_info=None: None)

    def test_an_answer_passes_through_untouched(self):
        def app(environ, start_response):
            start_response('201 Created', [('Content-Type', 'text/plain')])
            return [b'made']

        self.assertEqual(self.run_app(app), ('201 Created', {'Content-Type': 'text/plain'}, b'made'))

    def test_the_guard_says_what_the_api_says(self):
        self.assertEqual(wsgi_guard.BAD_REQUEST_BODY, SUSPICIOUS_BODY)
        self.assertEqual(wsgi_guard.BAD_REQUEST_BODY['message'], BAD_REQUEST_MESSAGE)
        self.assertEqual(wsgi_guard.INTERNAL_BODY, INTERNAL_BODY)


class ProcfileTests(SimpleTestCase):
    """Railway runs gunicorn from the Procfile: 2 workers × 4 threads (gthread), so a slow Zoho call no longer blocks
    every other request of its worker. The request path keeps no per-process mutable state (see the A11 report)."""

    def test_web_runs_gthread(self):
        (web,) = [line for line in (Path(__file__).resolve().parents[2] / 'Procfile').read_text().splitlines()
                  if line.startswith('web:')]
        for flag in ('gunicorn django_dcmn.wsgi', '--workers 2', '--worker-class gthread', '--threads 4',
                     '--timeout 120'):
            self.assertIn(flag, web)

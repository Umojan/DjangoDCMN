"""Gmail only reads exact Zoho matches and mints links for a verified staff identity."""

import json
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.core.cache import cache
from django.core.signing import TimestampSigner
from django.test import override_settings
from django.urls import reverse
from google.auth import crypt, jwt
from google.auth.exceptions import GoogleAuthError
from google.oauth2 import id_token

from crm import flags
from crm.alerts import BEAT_HEARTBEAT_KEY
from crm.models import EngineRequest
from crm.panel.tokens import TOKEN_SALT
from crm.testing import FakeResponse
from crm.tests.support import EngineTestCase
from quotes.models import GAQL_MODULE

GOOGLE_CLIENT = 'test-app.apps.googleusercontent.com'
MANAGER = 'manager@example.com'
SENDER = 'customer+tag@example.com'
TOKEN = 'header.claims.signature'
CLAIMS = {'iss': 'https://accounts.google.com', 'aud': GOOGLE_CLIENT, 'sub': '1234', 'email': MANAGER,
          'email_verified': True}


@override_settings(CRM_GMAIL_ENABLED=True, CRM_GMAIL_OAUTH_CLIENT_ID=GOOGLE_CLIENT,
                   CRM_GMAIL_ALLOWED_EMAILS=[MANAGER.upper()], CRM_ENGINE_TEST_ONLY=True,
                   CRM_SOURCES_ALLOWED=[GAQL_MODULE, 'Deals', 'Unknown_Module'])
class GmailContextTests(EngineTestCase):
    url = reverse('crm_gmail_context')

    def setUp(self):
        super().setUp()
        cache.set(BEAT_HEARTBEAT_KEY, time.time(), 3600)
        self.verify_google_token = id_token.verify_oauth2_token
        verifier = patch('crm.gmail_auth.id_token.verify_oauth2_token', return_value=CLAIMS)
        self.verify = verifier.start()
        self.addCleanup(verifier.stop)

    def post(self, url=None, data=None, *, token=TOKEN, **headers):
        if token:
            headers['HTTP_AUTHORIZATION'] = f'Bearer {token}'
        body = {'api_version': 'gm.v1', 'email': SENDER} if data is None else data
        return self.client.post(url or self.url, json.dumps(body), content_type='application/json', **headers)

    @override_settings(CRM_GMAIL_ENABLED=False)
    def test_disabled_context_is_404_before_authentication(self):
        response = self.post()
        self.assertEqual(response.status_code, 404)
        self.verify.assert_not_called()
        self.assertNoHttp()

    def test_a_wrong_word_is_off(self):
        """The value is text: a typo in Railway can not stop Django or Celery at import."""
        source = (settings.BASE_DIR / 'django_dcmn' / 'settings.py').read_text()
        self.assertIn("CRM_GMAIL_ENABLED = config('CRM_GMAIL_ENABLED', default='')\n", source)
        for word, on in (('enabled', False), ('', False), ('0', False), ('off', False), ('True', True), ('on ', True)):
            with override_settings(CRM_GMAIL_ENABLED=word):
                self.assertEqual(flags.gmail_enabled(), on, word)

    def test_requires_verification_and_authorized_staff(self):
        self.assertEqual(self.post(token='').status_code, 401)
        self.assertEqual(self.post(token='not-an-id-token').status_code, 401)
        self.verify.assert_not_called()

        for changed, expected in [
            ({'iss': 'https://example.com'}, 401),
            ({'aud': 'other-audience'}, 401),
            ({'email_verified': 'true'}, 401),
            ({'sub': ''}, 401),
            ({'email': 'other@example.com'}, 403),
        ]:
            with self.subTest(changed=changed):
                self.verify.return_value = {**CLAIMS, **changed}
                self.assertEqual(self.post().status_code, expected)
        self.assertNoHttp()

    def test_verification_failures_never_log_the_token(self):
        self.verify.side_effect = GoogleAuthError('invalid claim: ' + TOKEN)
        with self.assertLogs('crm.gmail_auth', 'WARNING') as logged:
            response = self.post()
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(TOKEN, '\n'.join(logged.output))
        self.assertEqual(self.verify.call_args.kwargs['audience'], GOOGLE_CLIENT)
        self.assertNoHttp()

    def test_google_verifier_checks_signature_audience_and_expiry_against_cached_certs(self):
        self.verify.side_effect = self.verify_google_token
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption())
        public_pem = key.public_key().public_bytes(serialization.Encoding.PEM,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo)
        signer = crypt.RSASigner.from_string(private_pem, key_id='test-kid')
        certs = FakeResponse(200)
        certs.content = json.dumps({'test-kid': public_pem.decode('ascii')}).encode('utf-8')
        self.http.queue(certs)
        now = int(time.time())
        live_claims = {**CLAIMS, 'iat': now - 60, 'exp': now + 600}

        token = jwt.encode(signer, live_claims).decode('ascii')
        self.assertEqual(self.post(token=token).status_code, 200)
        for changed in ({'aud': 'unexpected'}, {'exp': now - 60}, {'iat': now + 60}):   # beyond the 10 s skew
            refused = jwt.encode(signer, {**live_claims, **changed}).decode('ascii')
            self.assertEqual(self.post(token=refused).status_code, 401)
        # A fresh token a few seconds ahead of this server's clock is still Google's token.
        ahead = jwt.encode(signer, {**live_claims, 'iat': now + 5}).decode('ascii')
        self.assertEqual(self.post(token=ahead).status_code, 200)
        header, body, signature = token.split('.')
        bad_signature = ('A' if signature[0] != 'A' else 'B') + signature[1:]
        self.assertEqual(self.post(token=f'{header}.{body}.{bad_signature}').status_code, 401)
        google_calls = [(call.method, call.url) for call in self.http.calls if 'www.googleapis.com' in call.url]
        self.assertEqual(google_calls, [('GET', 'https://www.googleapis.com/oauth2/v1/certs')])

    def test_lookup_uses_only_allowed_modules_and_caches_results(self):
        contact = self.crm.add('Contacts', Full_Name='ZZ TEST Customer', Email=SENDER)
        self.crm.add('Contacts', Full_Name='Real Customer', Email=SENDER)
        targets = [
            self.crm.add('Deals', Deal_Name=f'Test order {index}', Name1='ZZ TEST Customer', Email_1=SENDER,
                         Stage='Order Received', Client_Contact={'id': contact['id']},
                         Created_Time=f'2026-11-{index + 1:02}T09:00:00-05:00')
            for index in range(11)
        ]
        self.crm.add('Deals', Deal_Name='Closed', Name1='ZZ TEST Customer', Email_1=SENDER, Stage='Closed Won',
                     Created_Time='2026-11-25T09:00:00-05:00')
        self.crm.add('Deals', Deal_Name='Real Customer', Name1='Real Customer', Email_1=SENDER, Stage='Order Received')
        quote = self.crm.add(GAQL_MODULE, Name='Test quote', Client_Name='ZZ TEST Customer', Client_Email=SENDER,
                             Quote_Status='New')
        with self.assertLogs('crm.gmail_views', 'WARNING') as logged:
            # Force a temporary failure to verify the endpoint recovers on the next request.
            self.crm.fail[('GET', 'Deals')].append(FakeResponse(429, {'code': 'TOO_MANY_REQUESTS'}))
            partial = self.post().json()
        self.assertTrue(partial['partial'])
        self.assertNotIn(SENDER, '\n'.join(logged.output))

        answer = self.post()
        calls = len(self.http.calls)
        cached = self.post(data={'api_version': 'gm.v1', 'email': SENDER.upper()})
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(answer['Cache-Control'], 'no-store')
        self.assertEqual(answer.json(), cached.json())
        self.assertEqual(len(self.http.calls), calls)
        self.assertEqual({row['id'] for row in answer.json()['contacts']}, {contact['id']})
        self.assertEqual([row['id'] for row in answer.json()['records']],
                         [quote['id'], *[row['id'] for row in reversed(targets[1:])]])
        deals = [row for row in answer.json()['records'] if row['module'] == 'Deals']
        self.assertTrue(all(row['actionable'] and row['contact_id'] == contact['id'] for row in deals))
        self.assertTrue(all('/tab/Potentials/' in row['record_url'] for row in deals))
        self.assertTrue(all('Unknown_Module' not in call.url for call in self.http.calls))
        self.assertFalse(self.zoho_writes())
        self.assertFalse(EngineRequest.objects.exists())

    def test_fuzzy_email_results_are_rejected(self):
        self.http.queue(FakeResponse(200, {'data': [
            {'id': '1234', 'Full_Name': 'ZZ TEST Person', 'Email': SENDER + '.invalid'},
            {'id': '1235', 'Full_Name': 'ZZ TEST Person', 'Email': SENDER.upper()},
        ]}))
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['id'] for row in response.json()['contacts']], ['1235'])

    def test_lookup_requires_valid_email_and_returns_unavailable_when_all_reads_fail(self):
        self.assertEqual(self.post(data={'api_version': 'gm.v1', 'email': 'invalid'}).status_code, 400)
        self.assertNoHttp()
        for module in ('Contacts', GAQL_MODULE, 'Deals'):
            self.crm.fail[('GET', module)].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        response = self.post()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['detail'], 'zoho_unavailable')

    def test_panel_link_ignores_supplied_actor_and_limits_actions_to_test_records(self):
        record = self.crm.add('Deals', Name1='ZZ TEST Customer', Email_1=SENDER)
        real = self.crm.add('Deals', Name1='Real Customer', Email_1=SENDER)
        url = reverse('crm_panel_links')
        data = {'action': 'add_service', 'source': {'module': 'Deals', 'id': record['id']},
                'actor': {'email': 'someone-else@example.com', 'zoho_user_id': '111'}}

        with override_settings(CRM_ACTION_KEYS='gmail:dummy-gmail-key'):
            self.assertEqual(self.post(url, data, token='', HTTP_X_DCMN_KEY='dummy-gmail-key').status_code, 403)
        rejected = self.post(url, {**data, 'source': {'module': 'Deals', 'id': real['id']}})
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(rejected.json()['detail'], 'test_only')

        response = self.post(url, data)
        self.assertEqual(response.status_code, 200)
        path = urlsplit(response.json()['url'])
        token = parse_qs(path.query)['t'][0]
        contents = TimestampSigner(salt=TOKEN_SALT).unsign_object(token)
        audit = EngineRequest.objects.get(state='done')
        self.assertEqual(audit.actor['email'], MANAGER)
        self.assertEqual(contents['a'], {'gmail_actor_id': audit.actor['gmail_actor_id']})
        self.assertEqual(audit.result['url'], '<minted>')

        opening = self.client.get(path.path + '?' + path.query)
        self.assertEqual(opening.status_code, 200)
        action = {'op': 'preview:apostille', 'initials': 'VL', 'panel_ref': opening.context['urls']['ref']}
        preview = self.client.post(reverse('crm_panel_act'), action)
        self.assertEqual(preview.status_code, 200)
        panel_audit = EngineRequest.objects.get(caller='panel')
        self.assertEqual(panel_audit.actor, {'kind': 'gmail_user', 'gmail_actor_id': audit.actor['gmail_actor_id'],
                                            'initials': 'VL'})
        with override_settings(CRM_GMAIL_ENABLED=False):
            self.assertEqual(self.client.get(path.path).status_code, 503)
            self.assertEqual(self.client.post(reverse('crm_panel_act'), action).status_code, 503)
        self.assertFalse(self.zoho_writes())

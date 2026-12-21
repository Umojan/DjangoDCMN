"""Billing flags: safe words, the mode table of §0, the checklist of §8.2 and the two-service check."""

import ast
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import requests
from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.http import HttpResponse
from django.test import override_settings

from billing import flags
from billing.models import BillingControl
from billing.square.client import CIRCUIT_FAILURES_KEY, client as square_client
from billing.square.types import SquareTransient, WriteBlocked
from billing.tests.support import BillingTestCase, make_user
from crm.testing import NoNetworkTestCase

SETTINGS_DIR = Path(settings.BASE_DIR) / 'django_dcmn'
NAMES = ('INVOICES_ENABLED', 'INVOICES_MODE', 'INVOICES_TEST_ONLY', 'INVOICES_TEST_EMAILS',
         'INVOICES_SOURCES_ALLOWED', 'INVOICES_ZOHO_WRITEBACK', 'INVOICES_GMAIL_ENABLED', 'INVOICES_EMIT_SIGNALS',
         'INVOICES_NOTIFY_EMAILS', 'SQUARE_ENVIRONMENT', 'SQUARE_ACCESS_TOKEN', 'SQUARE_LOCATION_IDS',
         'SQUARE_WEBHOOK_URL', 'SQUARE_WEBHOOK_SIGNATURE_KEY')
READERS = (flags.enabled, flags.mode, flags.effective_mode, flags.mode_reason, flags.test_only, flags.test_emails,
           flags.environment, flags.square_token, flags.location_ids, flags.webhook_key, flags.webhook_url,
           flags.sources_allowed, flags.gmail_enabled, flags.zoho_writeback, flags.emit_signals, flags.notify_emails,
           flags.flag_hash, flags.worker_hash_matches)
SQUARE = {'SQUARE_ENVIRONMENT': 'sandbox', 'SQUARE_ACCESS_TOKEN': 'test-token', 'SQUARE_LOCATION_IDS': 'L1,L2'}
LIVE = {'INVOICES_ENABLED': 'on', 'INVOICES_MODE': 'live'}


def assignments(file: str) -> dict:
    tree = ast.parse((SETTINGS_DIR / file).read_text())
    return {target.id: node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
            for target in node.targets if isinstance(target, ast.Name)}


class SettingsTests(NoNetworkTestCase):
    def test_every_value_is_read_as_text(self):
        values = assignments('settings.py')
        for name in NAMES:
            self.assertEqual(ast.unparse(values[name]), f"config('{name}', default='')")
        known = {name for name in values if name.startswith(('INVOICES_', 'SQUARE_'))}
        self.assertEqual(known, {*NAMES, 'SQUARE_FAKE_ALLOWED'})

    def test_the_fake_is_never_allowed_by_env(self):
        self.assertEqual(ast.unparse(assignments('settings.py')['SQUARE_FAKE_ALLOWED']), 'False')
        self.assertEqual(ast.unparse(assignments('settings_test.py')['SQUARE_FAKE_ALLOWED']), 'True')
        self.assertEqual(ast.unparse(assignments('settings_billing_staging.py')['SQUARE_FAKE_ALLOWED']), 'True')

    def test_cookies_are_secure_outside_debug(self):
        for name in ('SESSION_COOKIE_SECURE', 'CSRF_COOKIE_SECURE'):
            self.assertEqual(ast.unparse(assignments('settings.py')[name]), 'not DEBUG')
        self.assertEqual(settings.SESSION_COOKIE_SAMESITE, 'Lax')

    def test_staging_settings_start_only_outside_production(self):
        def start(**env):
            return subprocess.run(
                [sys.executable, '-c', 'import django; django.setup(); from billing import flags; '
                                       'print(flags.effective_mode(), flags.environment())'],
                cwd=settings.BASE_DIR, capture_output=True, text=True, check=False,
                env={'PATH': os.environ['PATH'], 'DJANGO_SETTINGS_MODULE': 'django_dcmn.settings_billing_staging', **env})

        good = start()
        self.assertEqual(good.stdout.strip(), 'live fake', good.stderr)
        self.assertIn('sprint14-staging', start(RAILWAY_ENVIRONMENT_NAME='production').stderr)
        self.assertIn('sprint14-staging', start(RAILWAY_ENVIRONMENT='production').stderr)


class WordTests(BillingTestCase):
    def test_defaults_are_safe(self):
        with override_settings(**dict.fromkeys(NAMES, '')):
            self.assertFalse(flags.enabled())
            self.assertEqual((flags.mode(), flags.effective_mode(), flags.environment()), ('dry_run', 'off', 'sandbox'))
            self.assertTrue(flags.test_only())
            self.assertEqual(flags.test_emails(), frozenset())
            self.assertTrue(flags.zoho_writeback())
            self.assertFalse(flags.gmail_enabled() or flags.emit_signals())
            self.assertEqual(len(flags.sources_allowed()), 10)
            self.assertEqual((flags.location_ids(), flags.square_token(), flags.webhook_key()), ([], '', b''))
            self.assertEqual(flags.notify_emails(), ['ops@example.com'])
        self.assertEqual(mail.outbox, [])

    def test_on_and_off_words(self):
        for word in ('1', 'true', 'YES', ' on ', True):
            with override_settings(INVOICES_ENABLED=word, INVOICES_TEST_ONLY=word):
                self.assertTrue(flags.enabled() and flags.test_only(), word)
        for word in ('0', 'false', 'No', ' off', False):
            with override_settings(INVOICES_ENABLED=word, INVOICES_TEST_ONLY=word, INVOICES_ZOHO_WRITEBACK=word):
                self.assertFalse(flags.enabled() or flags.test_only() or flags.zoho_writeback(), word)
        self.assertEqual(mail.outbox, [])

    def test_a_bad_value_is_the_safe_one_and_alerts_once_a_day(self):
        with override_settings(**dict.fromkeys(NAMES, 'treu')):
            for _ in range(3):
                self.assertFalse(flags.enabled())
                self.assertTrue(flags.test_only())
                self.assertFalse(flags.zoho_writeback() or flags.gmail_enabled() or flags.emit_signals())
                self.assertEqual((flags.mode(), flags.environment(), flags.sources_allowed()), ('dry_run', '', []))

        self.assertEqual(len(mail.outbox), 8)

    def test_garbage_never_raises(self):
        for garbage in ('\x00', '{"a":', '💥', ',,,', 'x' * 5000, '-1', 'None', None, 0, ['a']):
            for name in NAMES:
                with self.subTest(name=name, garbage=garbage), override_settings(**{name: garbage}):
                    for reader in READERS:
                        reader()

    def test_an_alert_that_fails_is_not_the_callers_problem(self):
        with override_settings(INVOICES_ENABLED='maybe', EMAIL_BACKEND='no.such.Backend'):
            self.assertFalse(flags.enabled())

    def test_lists(self):
        with override_settings(INVOICES_TEST_EMAILS=' Vlad@Example.com, ,owner@example.com',
                               INVOICES_SOURCES_ALLOWED='Contacts, Apostille_Services,Leads',
                               SQUARE_LOCATION_IDS='L2, L1,L2', INVOICES_NOTIFY_EMAILS='a@example.com'):
            self.assertEqual(flags.test_emails(), {'vlad@example.com', 'owner@example.com'})
            self.assertEqual(flags.sources_allowed(), ['Apostille_Services', 'Contacts'])
            self.assertEqual(flags.location_ids(), ['L2', 'L1'])
            self.assertEqual(flags.notify_emails(), ['a@example.com'])


class EffectiveModeTests(BillingTestCase):
    def assertMode(self, mode: str, reason: str, **values):
        with override_settings(**values):
            self.assertEqual((flags.effective_mode(), flags.mode_reason()), (mode, reason), values)

    def test_table(self):
        base = {**LIVE, **SQUARE, 'INVOICES_TEST_ONLY': 'on'}
        self.assertMode('off', 'disabled', **base | {'INVOICES_ENABLED': ''})
        self.assertMode('dry_run', 'mode', **base | {'INVOICES_MODE': 'dry_run'})
        self.assertMode('dry_run', 'mode', **base | {'INVOICES_MODE': 'prod'})
        self.assertMode('dry_run', 'not_configured', **base | {'SQUARE_ACCESS_TOKEN': ''})
        self.assertMode('dry_run', 'not_configured', **base | {'SQUARE_LOCATION_IDS': ' , '})
        self.assertMode('dry_run', 'not_configured', **base | {'PII_HASH_SALT': ''})
        self.assertMode('dry_run', 'not_configured', **base | {'SQUARE_ENVIRONMENT': 'prod'})
        self.assertMode('dry_run', 'bad_config', **base | {'INVOICES_TEST_ONLY': 'off'})
        self.assertMode('off', 'fake_not_allowed', **base | {'SQUARE_ENVIRONMENT': 'fake', 'SQUARE_FAKE_ALLOWED': False})
        self.assertMode('off', 'fake_not_allowed', **base | {'SQUARE_ENVIRONMENT': 'fake', 'SQUARE_FAKE_ALLOWED': 'True'})
        self.assertMode('live', 'live', **base | {'SQUARE_ENVIRONMENT': 'fake', 'SQUARE_FAKE_ALLOWED': True})
        self.assertMode('live', 'live', **base)
        self.assertMode('live', 'live', **base | {'SQUARE_ENVIRONMENT': 'production', 'INVOICES_TEST_ONLY': 'off'})

    def test_a_live_mode_that_cannot_be_is_alerted_without_secrets(self):
        with override_settings(**LIVE, **SQUARE | {'SQUARE_LOCATION_IDS': ''}):
            flags.effective_mode()
            flags.effective_mode()
        with override_settings(**LIVE, **SQUARE, INVOICES_TEST_ONLY='off'):
            flags.effective_mode()

        self.assertEqual(len(mail.outbox), 2)
        self.assertNotIn('test-token', ''.join(message.subject + message.body for message in mail.outbox))

    def test_checklist_walk(self):
        """§8.2 after each step: the mode, which Square calls may go out, and what the panel answers."""
        self.crm.add('Deals', id='6686316000000000001', Name1='Jane Doe')
        self.crm.add('Deals', id='6686316000000000002', Name1='ZZ TEST Jane')
        self.crm.add('Apostille_Services', id='6686316000000000003', Client_Name='Jane Doe')
        self.client.force_login(make_user('agent'))
        production = {'SQUARE_ENVIRONMENT': 'production', 'SQUARE_ACCESS_TOKEN': 'prod-token',
                      'SQUARE_LOCATION_IDS': 'P1'}
        pilot = {'INVOICES_TEST_ONLY': 'False',
                 'INVOICES_SOURCES_ALLOWED': 'Get_A_Quote_Leads,Apostille_Services,Contacts'}
        steps = [   # step, what it sets, effective mode, test only, modules
            ('A', {}, 'off', True, 10),
            ('C', {'SQUARE_ENVIRONMENT': 'sandbox', 'SQUARE_ACCESS_TOKEN': 'test-token'}, 'off', True, 10),
            ('D', {'SQUARE_LOCATION_IDS': 'S1',
                   'SQUARE_WEBHOOK_URL': 'https://api.dcmobilenotary.net/api/square/webhook/'}, 'off', True, 10),
            ('E', {'SQUARE_WEBHOOK_SIGNATURE_KEY': 'test-key'}, 'off', True, 10),
            ('F', {'INVOICES_ENABLED': 'True', 'INVOICES_MODE': 'live'}, 'live', True, 10),
            ('G', {'INVOICES_MODE': 'dry_run'}, 'dry_run', True, 10),
            ('H', production, 'dry_run', True, 10),
            ('I', {'INVOICES_TEST_ONLY': 'False'}, 'dry_run', False, 10),
            ('J', {'INVOICES_TEST_ONLY': 'True', 'INVOICES_MODE': 'live',
                   'INVOICES_TEST_EMAILS': 'owner@example.com'}, 'live', True, 10),
            ('M', pilot, 'live', False, 3),
            ('M2', {'INVOICES_SOURCES_ALLOWED': ''}, 'live', False, 10),
            ('N', {'INVOICES_GMAIL_ENABLED': 'True'}, 'live', False, 10),
        ]
        values = dict.fromkeys(NAMES, '')
        for step, change, mode, test_only, modules in steps:
            values |= change
            with self.subTest(step=step), override_settings(**values):
                self.assertEqual(flags.effective_mode(), mode)
                self.assertEqual(flags.test_only(), test_only)
                self.assertEqual(len(flags.sources_allowed()), modules)
                self.assertEqual(flags.gmail_enabled(), step == 'N')
                self.assertEqual(self._purposes(), {
                    'off': {'ops'}, 'dry_run': {'read', 'ops'}, 'live': {'read', 'write', 'ops'}}[mode]
                    if step != 'A' else set())   # no token yet
                real = 503 if mode == 'off' else 403 if test_only else 200
                deals = modules == 10
                self.assertEqual(self._panel('Deals', '6686316000000000001'), real if deals else 403)
                self.assertEqual(self._panel('Deals', '6686316000000000002'),
                                 503 if mode == 'off' else 200 if deals else 403)
                self.assertEqual(self._panel('Apostille_Services', '6686316000000000003'), real)
        self.assertEqual(mail.outbox, [])

    def _purposes(self) -> set[str]:
        """The purposes that let a call of their own out, stopped right before HTTP."""
        calls = {'read': lambda api: api.get_invoice('inv_1'),
                 'write': lambda api: api.cancel_invoice('inv_1', version=1),
                 'ops': lambda api: api.list_subscriptions()}
        found = set()
        for purpose, call in calls.items():
            with patch('billing.square.transport.requests.request', side_effect=requests.ConnectionError) as sent:
                try:
                    call(square_client(purpose, tries=1))
                except (SquareTransient, WriteBlocked):
                    pass
            found |= {purpose} if sent.called else set()
            cache.delete(CIRCUIT_FAILURES_KEY)
        return found

    def _panel(self, module: str, record_id: str) -> int:
        with patch('billing.panel.views._invoice_page', return_value=HttpResponse('')):
            return self.client.get('/billing/panel/', {'module': module, 'id': record_id}).status_code


class ControlTests(BillingTestCase):
    def test_paused(self):
        self.assertEqual(flags.paused(), (False, '', ''))
        self.assertEqual(flags.control().pk, 1)

        BillingControl(paused=True, reason='Wrong prices', changed_by=make_user('owner', username='ab')).save()

        self.assertEqual(flags.paused(), (True, 'Wrong prices', 'ab'))

    def test_gates(self):
        self.assertEqual(flags.gates(True), {'mode': 'live', 'environment': 'fake', 'test_only': False, 'is_test': True})

    def test_worker_hash(self):
        with override_settings(**SQUARE):
            self.assertFalse(flags.worker_hash_matches())
            flags.publish_worker_hash()
            self.assertTrue(flags.worker_hash_matches())
            for change in ({'INVOICES_MODE': 'dry_run'}, {'INVOICES_TEST_EMAILS': 'a@example.com'},
                           {'SQUARE_LOCATION_IDS': 'L2,L1'}, {'SQUARE_ACCESS_TOKEN': ''}, {'PII_HASH_SALT': ''}):
                with self.subTest(change=change), override_settings(**change):
                    self.assertFalse(flags.worker_hash_matches())
            with override_settings(SQUARE_ACCESS_TOKEN='another-token', INVOICES_ENABLED='True'):
                self.assertTrue(flags.worker_hash_matches())   # a secret is never part of it
            with override_settings(INVOICES_GMAIL_ENABLED='True'):
                self.assertTrue(flags.worker_hash_matches())   # only the web reads it: one service may differ
            cache.delete(flags.WORKER_HASH_KEY)
            self.assertFalse(flags.worker_hash_matches())
        self.assertTrue(flags.worker_hash_matches())   # the fake environment is not checked

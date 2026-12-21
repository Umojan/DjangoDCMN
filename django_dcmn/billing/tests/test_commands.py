"""square_check, square_setup, billing_prices and billing_replay: what they say, what they write, no secrets."""

import csv
import io
import json
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone

from billing import checks, flags, locations, pricing
from billing.checks import Check, run_checks
from billing.management.commands import square_setup
from billing.messages import checks as messages
from billing.models import Invoice, InvoiceAction, PriceItem, SquareEvent
from billing.square import client as square_client
from billing.square import fake, transport
from billing.square.client import OPS, READS
from billing.tests.support import BillingTestCase, make_price, make_published
from crm import schema, schema_spec
from crm.alerts import BEAT_HEARTBEAT_KEY

SEED = Path(pricing.__file__).parent / 'data' / 'price_seed.json'
TOKEN, KEY = 'sq0atp-marker-token', 'marker-signature-key'
URL = 'https://api.dcmobilenotary.net/api/square/webhook/'
SANDBOX = {'SQUARE_ENVIRONMENT': 'sandbox', 'SQUARE_ACCESS_TOKEN': TOKEN, 'SQUARE_LOCATION_IDS': 'L_DC,L_VA',
           'SQUARE_WEBHOOK_URL': URL, 'SQUARE_WEBHOOK_SIGNATURE_KEY': KEY, 'INVOICES_TEST_ONLY': 'on'}


class CommandCase(BillingTestCase):
    """The commands talk to FakeSquare as if it were the sandbox."""

    def setUp(self):
        super().setUp()
        self.square = fake.reset()
        patcher = patch.object(transport, 'get_transport', return_value=self.square)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_command(self, name: str, *args) -> tuple[str, CommandError | None]:
        out, error = io.StringIO(), None
        try:
            call_command(name, *args, stdout=out, stderr=out)
        except CommandError as exc:
            error = exc
        for secret in (TOKEN, KEY, 'fake-signature-key', 'signature_key', fake.MERCHANT_ID):
            self.assertNotIn(secret, out.getvalue() + str(error))
        return out.getvalue(), error

    def ok(self, name: str, *args) -> str:
        out, error = self.run_command(name, *args)
        self.assertIsNone(error, out)
        return out

    def refused(self, name: str, *args) -> str:
        error = self.run_command(name, *args)[1]
        self.assertIsNotNone(error)
        return str(error)

    def ops(self) -> set[str]:
        return {call.op for call in self.square.calls}

    def subscribe(self, **fields) -> str:
        body = {'name': 'DCMN invoices', 'enabled': True, 'event_types': list(checks.EVENT_TYPES),
                'notification_url': URL, 'api_version': transport.SQUARE_VERSION} | fields
        answer = self.square.handle('POST', '/v2/webhooks/subscriptions', json={'subscription': body})[1]
        return answer['subscription']['id']

    def subscriptions(self) -> list[dict]:
        answer = self.square.handle('GET', '/v2/webhooks/subscriptions', params={'include_disabled': 'true'})[1]
        return answer.get('subscriptions', [])


@override_settings(**SANDBOX)
class CheckTests(CommandCase):
    def setUp(self):
        super().setUp()
        cache.set(BEAT_HEARTBEAT_KEY, time.time(), 3600)
        flags.publish_worker_hash()
        self.subscribe()

    def found(self, *, webhook_test: bool = False) -> list[Check]:
        return run_checks(webhook_test=webhook_test)

    def states(self, name: str) -> dict[str, str]:
        return {check.code: check.state for check in self.found() if check.name == name}

    def test_ready(self):
        make_price()
        found = self.found()

        self.assertEqual([check for check in found if check.state == 'FAIL'], [])
        self.assertEqual({check.name for check in found}, {
            'config', 'flags', 'token', 'environment', 'version', 'locations', 'reads', 'calculate', 'webhook',
            'webhook_test', 'signature', 'plan', 'zoho', 'jobs', 'prices'})
        self.assertEqual([(check.name, check.code) for check in found if check.state == 'WARN'],
                         [('plan', 'not_checkable')])
        self.assertEqual([check.hint for check in found if check.name == 'zoho'], ['The 81 Square fields are known.'])

    def test_reads_only_in_square_and_in_every_mode(self):
        for change in ({}, {'INVOICES_MODE': 'dry_run'}, {'INVOICES_ENABLED': 'off'}):
            with self.subTest(change=change), override_settings(**change):
                flags.publish_worker_hash()
                self.assertFalse([check for check in self.found() if check.state == 'FAIL'])
        self.assertLessEqual(self.ops(), READS | {'list_subscriptions'})
        self.assertFalse(self.zoho_writes())

    def test_only_the_location_cache_is_written(self):
        key = locations.CACHE_KEY.format(environment='sandbox')
        with patch('billing.checks.cache.set', wraps=cache.set) as stored:
            self.found()
        self.assertEqual([call.args[0] for call in stored.call_args_list if call.args[0].startswith('billing:')], [key])
        self.assertEqual(locations.get('L_DC').name, 'Washington DC')
        self.assertEqual((PriceItem.objects.count(), SquareEvent.objects.count(), InvoiceAction.objects.count()),
                         (0, 0, 0))

    def test_command(self):
        out = self.ok('square_check')
        self.assertIn('PASS token accepted: merchant …FAKE; does not expire', out)
        rows = json.loads(self.ok('square_check', '--json'))
        self.assertEqual(set(rows[0]), {'name', 'state', 'code', 'hint'})
        with override_settings(SQUARE_LOCATION_IDS='L_OLD'):
            flags.publish_worker_hash()
            out, error = self.run_command('square_check')
        self.assertEqual(error.returncode, 1)
        self.assertIn('FAIL locations not_usable: L_OLD is INACTIVE, USD, US', out)

    def test_locations(self):
        out = self.ok('square_check', '--locations')
        self.assertIn('L_DC · Washington DC · ACTIVE · USD · America/New_York\n', out)
        self.assertEqual(len(json.loads(self.ok('square_check', '--locations', '--json'))), 3)
        self.square.fail_next('list_locations', '401')
        self.assertIn('UNAUTHORIZED', self.refused('square_check', '--locations'))

    def test_config(self):
        for name in ('SQUARE_ACCESS_TOKEN', 'SQUARE_LOCATION_IDS', 'SQUARE_WEBHOOK_URL',
                     'SQUARE_WEBHOOK_SIGNATURE_KEY', 'PII_HASH_SALT'):
            with override_settings(**{name: ''}):
                hints = [check.hint for check in self.found() if check.name == 'config' and check.state == 'FAIL']
                self.assertEqual(hints, [messages.ENV_MISSING.format(name=name)])
        for url in ('http://api.dcmobilenotary.net/api/square/webhook/', 'https:///api/square/webhook/',
                    'https://api.dcmobilenotary.net/api/square/webhook', URL + '?a=1', 'https://[x/'):
            with override_settings(SQUARE_WEBHOOK_URL=url):
                self.assertEqual(self.states('config')['webhook_url'], 'FAIL', url)
        with override_settings(SQUARE_ENVIRONMENT='prod'):
            self.assertEqual(self.states('config')['environment'], 'FAIL')
            self.assertEqual(self.states('flags')['dry_run'], 'FAIL')
            self.assertEqual(self.states('token'), {'not_configured': 'SKIP'})
        self.assertEqual(resolve(checks.webhook_path()).url_name, 'billing_square_webhook')

    def test_flags(self):
        self.assertEqual(self.states('flags'), {'live': 'PASS', 'worker': 'PASS'})
        with override_settings(INVOICES_ZOHO_WRITEBACK='off'):
            self.assertEqual(self.states('flags')['config_split'], 'FAIL')
        with override_settings(INVOICES_TEST_ONLY='off'):
            flags.publish_worker_hash()
            self.assertEqual(self.states('flags')['dry_run'], 'FAIL')
        with override_settings(INVOICES_ENABLED='off'):
            self.assertEqual(self.states('flags'), {'off': 'PASS', 'worker': 'SKIP'})

    def test_a_wrong_token(self):
        self.square.fail_next('token_status', '401')
        by_name = {check.name: check for check in self.found()}
        self.assertEqual((by_name['token'].state, by_name['environment'].state), ('FAIL', 'FAIL'))
        self.assertIn('wrong environment?', by_name['environment'].hint)
        self.assertEqual({by_name[name].state for name in ('version', 'locations', 'reads', 'calculate', 'webhook')},
                         {'SKIP'})

    def test_square_does_not_answer(self):
        for _ in range(3):
            self.square.fail_next('token_status', '500')
        self.assertEqual(self.states('token'), {'INTERNAL_SERVER_ERROR': 'FAIL'})

    def test_one_failed_read_does_not_hide_the_others(self):
        self.square.fail_next('search_orders', '403:INSUFFICIENT_SCOPES')
        self.square.fail_next('calculate_order', '400:BAD_REQUEST')
        found = {(check.name, check.state, check.code) for check in self.found()}
        self.assertIn(('reads', 'FAIL', 'INSUFFICIENT_SCOPES'), found)
        self.assertIn(('calculate', 'FAIL', 'BAD_REQUEST'), found)
        self.assertIn(('webhook', 'PASS', 'subscribed'), found)
        self.assertIn('list_refunds', self.ops())

    def test_token_and_version(self):
        soon = (timezone.now() + timedelta(days=13)).isoformat()
        later = (timezone.now() + timedelta(days=15)).isoformat()
        for answer, code in (({'expires_at': soon}, 'expires_soon'), ({'expires_at': later}, 'accepted'),
                             ({'expires_at': 'x'}, 'expires_soon'), ({'scopes': ['ORDERS_READ']}, 'scopes'),
                             ({'scopes': sorted(checks.SCOPES)}, 'accepted'), ({}, 'accepted')):
            with patch.object(square_client.SquareClient, 'token_status', return_value=answer):
                self.assertIn(code, self.states('token'), answer)
        self.assertEqual(self.states('version'), {'same': 'PASS'})   # the token status has none, the locations do
        with patch.object(fake, 'SQUARE_VERSION', '2027-01-01'):
            self.assertEqual(self.states('version'), {'other': 'FAIL'})

    def test_locations_that_can_not_invoice(self):
        with override_settings(SQUARE_LOCATION_IDS='L_DC,L_NO'):
            self.assertEqual(self.states('locations'), {'unknown': 'FAIL', 'usable': 'PASS'})
        with self.square._world() as state:
            state['locations']['L_VA']['capabilities'] = []
            state['locations']['L_DC']['currency'] = 'CAD'
        self.assertEqual(self.states('locations'), {'not_usable': 'FAIL', 'no_cards': 'WARN', 'usable': 'PASS'})

    def test_another_total(self):
        with self.square._world() as state:
            state['locations']['L_DC']['status'] = 'INACTIVE'
        self.assertEqual(self.states('calculate'), {'BAD_REQUEST': 'FAIL'})

    def test_webhook(self):
        self.assertEqual(self.states('webhook'), {'subscribed': 'PASS'})
        with override_settings(SQUARE_WEBHOOK_URL='https://other.example/api/square/webhook/'):
            self.assertEqual(self.states('webhook'), {'none': 'FAIL'})
        with override_settings(SQUARE_WEBHOOK_URL=''):
            self.assertEqual(self.states('webhook'), {'none': 'FAIL'})
        self.subscribe(name='Somebody else', enabled=False)
        self.assertEqual(self.states('webhook'), {'subscribed': 'PASS'})
        self.subscribe(name='Somebody else')
        self.assertEqual(self.states('webhook'), {'two': 'FAIL'})

    def test_an_incomplete_subscription(self):
        item = self.subscriptions()[0]
        self.square.handle('PUT', f'/v2/webhooks/subscriptions/{item["id"]}', json={'subscription': {
            'event_types': ['invoice.updated'], 'api_version': '2024-01-18'}})
        self.assertEqual(self.states('webhook'), {'events': 'FAIL', 'version': 'FAIL'})

    def test_webhook_test(self):
        event_id = '5b5a3f0e-0000-4000-8000-000000000001'
        for payload in ({'event_id': event_id}, json.dumps({'event_id': event_id})):
            SquareEvent.objects.all().delete()
            answer = {'status_code': 200, 'payload': payload}
            with patch.object(square_client.SquareClient, 'test_subscription', return_value=answer), \
                    patch('billing.checks.time.sleep', side_effect=lambda _: SquareEvent.objects.get_or_create(
                        event_id=event_id, environment='sandbox', event_type='invoice.updated')):
                self.assertEqual(self.webhook_test(), ('PASS', 'arrived'))
        with patch('billing.checks.time.sleep') as sleep:
            self.assertEqual(self.webhook_test(), ('FAIL', 'not_arrived'))
            self.assertEqual(sleep.call_count, 15)
        for answer, code in (({'status_code': 403}, 'HTTP_403'), ({'status_code': 200, 'payload': 'x'}, 'not_arrived')):
            with patch.object(square_client.SquareClient, 'test_subscription', return_value=answer), \
                    patch('billing.checks.time.sleep'):
                self.assertEqual(self.webhook_test(), ('FAIL', code))
        self.square.fail_next('test_subscription', '400:BAD_REQUEST')
        self.assertEqual(self.webhook_test(), ('FAIL', 'BAD_REQUEST'))
        self.assertLessEqual(self.ops(), READS | OPS)

    def webhook_test(self) -> tuple[str, str]:
        check = next(check for check in self.found(webhook_test=True) if check.name == 'webhook_test')
        return check.state, check.code

    def test_signature(self):
        self.assertEqual(self.states('signature'), {'round_trip': 'PASS'})
        with override_settings(SQUARE_WEBHOOK_SIGNATURE_KEY=''):
            self.assertEqual(self.states('signature'), {'missing': 'FAIL'})

    def test_zoho(self):
        fields = {name: meta for name, meta in schema.get_fields('Deals').items() if name != 'Square_Balance_Due'}
        cache.set(schema.CACHE_KEY.format(module='Deals'), fields)
        cache.delete(schema.CACHE_KEY.format(module='Contacts'))
        found = [check for check in self.found() if check.name == 'zoho']
        self.assertEqual([(check.state, check.code, check.hint) for check in found], [
            ('FAIL', 'fields_missing', 'Deals: Square_Balance_Due'),
            ('WARN', 'no_metadata', messages.ZOHO_UNKNOWN.format(module='Contacts'))])

    def test_jobs(self):
        self.assertEqual(self.states('jobs'), {'beat': 'PASS', 'events': 'PASS', 'stages': 'PASS'})
        cache.set(BEAT_HEARTBEAT_KEY, time.time() - 3600, 3600)
        for number, state in enumerate(('new', 'new', 'dead', 'done')):
            SquareEvent.objects.create(event_id=f'e{number}', environment='sandbox', event_type='invoice.updated',
                                       state=state)
        SquareEvent.objects.filter(event_id='e1').update(received_at=timezone.now() - timedelta(minutes=11))
        make_published(environment='sandbox')
        self.assertEqual(self.states('jobs'), {'beat': 'FAIL', 'events_late': 'FAIL', 'events_dead': 'WARN',
                                               'stages': 'PASS'})
        self.assertIn('invoices by stage: published 1', [check.hint for check in self.found()])
        with override_settings(INVOICES_ENABLED='off'):
            self.assertEqual(self.states('jobs')['events_stored'], 'WARN')

    def test_no_tables_yet(self):
        with patch('billing.checks._tables_missing', return_value=['billing_invoice']):
            found = [(check.name, check.state) for check in self.found() if check.name in ('jobs', 'prices')]
        self.assertEqual(found, [('jobs', 'FAIL'), ('prices', 'SKIP')])
        self.assertEqual(checks._tables_missing(), [])

    def test_prices_never_fail(self):
        self.assertEqual(self.states('prices'), {'none_offered': 'WARN'})
        today = pricing.business_today()
        make_price()
        make_price(valid_to=today - timedelta(days=1))
        make_price(approved=False)
        make_price(approved=False, kind='shipping', amount_cents=None)
        check = next(check for check in self.found() if check.name == 'prices')
        self.assertEqual((check.state, check.hint), ('PASS', '1 offered, 2 approved, 1 not approved, 1 expired.'))


class FakeEnvironmentTests(CommandCase):
    def test_the_fake_needs_no_access(self):
        found = run_checks(webhook_test=False)
        self.assertEqual([(check.state, check.code) for check in found if check.name == 'config'], [('SKIP', 'fake')])

    @override_settings(SQUARE_ENVIRONMENT='fake', SQUARE_FAKE_ALLOWED=False)
    def test_no_fake_in_production(self):
        self.assertIn(('token', 'SKIP'), [(check.name, check.state) for check in run_checks(webhook_test=False)])
        self.assertEqual(self.square.calls, [])


@override_settings(**SANDBOX, INVOICES_ENABLED='off')
class SetupTests(CommandCase):
    def test_the_events(self):
        self.assertEqual(set(checks.EVENT_TYPES), fake.EVENT_TYPES)
        self.assertEqual(len(checks.EVENT_TYPES), 12)

    def test_plan_changes_nothing(self):
        out = self.ok('square_setup')
        self.assertIn('A subscription will be created', out)
        self.assertIn('Plan only', out)
        self.assertEqual(self.ops(), {'list_subscriptions'})

    def test_confirm_must_be_the_environment(self):
        for args in (('--apply',), ('--disable',), ('--apply', '--confirm', 'production')):
            self.assertIn('--confirm must be sandbox', self.refused('square_setup', *args))
        self.assertEqual(self.square.calls, [])
        with override_settings(SQUARE_ENVIRONMENT='prod'):
            self.assertIn('Refused', self.refused('square_setup', '--apply', '--confirm', 'production'))
        with override_settings(SQUARE_ENVIRONMENT='fake'):
            self.assertIn('Refused', self.refused('square_setup', '--apply', '--confirm', 'sandbox'))

    def test_create_then_nothing_then_update(self):
        out = self.ok('square_setup', '--apply', '--confirm', 'sandbox')
        [item] = self.subscriptions()
        self.assertEqual((item['name'], item['enabled'], item['notification_url'], item['api_version']),
                         ('DCMN invoices', True, URL, transport.SQUARE_VERSION))
        self.assertEqual(set(item['event_types']), set(checks.EVENT_TYPES))
        self.assertIn(f'Subscription …{item["id"][-6:]} is ready. The owner copies the signature key', out)

        self.square.calls.clear()
        self.assertIn('is as it should be', self.ok('square_setup', '--apply', '--confirm', 'sandbox'))
        self.assertEqual(self.ops(), {'list_subscriptions'})

        self.square.handle('PUT', f'/v2/webhooks/subscriptions/{item["id"]}', json={'subscription': {
            'enabled': False, 'event_types': ['invoice.updated'], 'notification_url': 'https://old.example/'}})
        out = self.ok('square_setup', '--apply', '--confirm', 'sandbox')
        self.assertIn('will be changed: enabled, event_types, notification_url', out)
        self.assertEqual({name: self.subscriptions()[0][name] for name in item if name != 'updated_at'},
                         {name: value for name, value in item.items() if name != 'updated_at'})

    def test_disable(self):
        self.assertIn('no enabled subscription', self.ok('square_setup', '--disable', '--confirm', 'sandbox'))
        ours, foreign = self.subscribe(), self.subscribe(name='Other app', notification_url='https://other.example/')
        out = self.ok('square_setup', '--disable', '--confirm', 'sandbox')
        self.assertIn(ours[-6:], out)
        self.assertEqual({item['id']: item['enabled'] for item in self.subscriptions()}, {ours: False, foreign: True})

    def test_a_foreign_subscription_is_never_touched(self):
        self.subscribe(name='Other app', notification_url='https://other.example/')
        self.ok('square_setup', '--apply', '--confirm', 'sandbox')
        self.assertEqual(len(self.subscriptions()), 2)
        foreign = self.subscribe(name='Other app')
        self.assertIn(foreign[-6:], self.refused('square_setup', '--apply', '--confirm', 'sandbox'))
        self.assertNotIn('update_subscription', self.ops())

    def test_two_of_ours(self):
        self.subscribe()
        self.subscribe(enabled=False)
        self.assertEqual(self.refused('square_setup'), messages.SETUP_SEVERAL)

    @override_settings(SQUARE_WEBHOOK_URL='http://api.dcmobilenotary.net/api/square/webhook/')
    def test_a_bad_url(self):
        self.assertIn('must be https', self.refused('square_setup', '--apply', '--confirm', 'sandbox'))
        self.assertEqual(self.subscriptions(), [])

    def test_square_errors(self):
        self.square.fail_next('create_subscription', 'timeout', 'after')
        self.assertIn('Run the plan again', self.refused('square_setup', '--apply', '--confirm', 'sandbox'))
        self.assertIn('is as it should be', self.ok('square_setup', '--apply', '--confirm', 'sandbox'))
        self.assertEqual(len(self.subscriptions()), 1)
        self.square.fail_next('list_subscriptions', '401')
        self.assertIn('UNAUTHORIZED', self.refused('square_setup'))

    def test_never_run_by_a_deploy(self):
        root = Path(square_setup.__file__).resolve().parents[4]
        for name in ('Procfile', 'railway.json', 'railway.toml', 'nixpacks.toml', 'start.sh', 'Dockerfile'):
            for path in (root / name, root.parent / name):
                if path.is_file():
                    self.assertNotIn('square_setup', path.read_text(encoding='utf-8'))


class PriceTests(CommandCase):
    def load(self, rows, *args) -> str:
        with tempfile.NamedTemporaryFile('w', suffix='.json', encoding='utf-8') as file:
            file.write(rows if isinstance(rows, str) else json.dumps(rows))
            file.flush()
            return self.ok('billing_prices', '--load', file.name, *args)

    def assertRefused(self, rows, text: str):
        with self.assertRaises(CommandError) as caught, tempfile.NamedTemporaryFile('w', suffix='.json') as file:
            file.write(rows if isinstance(rows, str) else json.dumps(rows))
            file.flush()
            call_command('billing_prices', '--load', file.name, '--apply', stdout=io.StringIO())
        self.assertIn(text, str(caught.exception))
        self.assertFalse(PriceItem.objects.exists())

    def test_the_seed_is_loaded_unapproved(self):
        self.assertIn('plan only, nothing was written: created 28', self.ok('billing_prices', '--load', str(SEED)))
        self.assertFalse(PriceItem.objects.exists())

        self.assertIn('created 28', self.ok('billing_prices', '--load', str(SEED), '--apply'))

        self.assertEqual(PriceItem.objects.filter(approved=False).count(), 28)
        self.assertEqual(InvoiceAction.objects.filter(kind='price_changed', caller='system').count(), 28)
        self.assertEqual(pricing.offered_items(on=pricing.business_today()), [])
        self.assertIn('same 28', self.ok('billing_prices', '--load', str(SEED), '--apply'))

    def test_an_approved_row_is_never_changed(self):
        item = make_price(code='a', amount_cents=19500, name='DC apostille')
        other = make_price(code='b', approved=False, amount_cents=100, name='Copy')

        out = self.load([{'code': 'a', 'amount_cents': 1, 'name': 'x'}, {'code': 'b', 'amount_cents': 250}], '--apply')

        self.assertIn('kept a: approved', out)
        self.assertIn('change b: amount_cents', out)
        item.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((item.amount_cents, item.name, item.approved, item.version), (19500, 'DC apostille', True, 1))
        self.assertEqual((other.amount_cents, other.name, other.approved, other.version), (250, 'Copy', False, 2))
        action = InvoiceAction.objects.get(kind='price_changed')
        self.assertEqual(action.data, {'code': 'b', 'version': 2, 'before': {'amount_cents': 100},
                                       'after': {'amount_cents': 250}})

    def test_dates(self):
        row = {'code': 'a', 'name': 'x', 'amount_cents': 100, 'valid_from': '2026-12-01', 'valid_to': None}
        self.load([row], '--apply')
        self.assertEqual(str(PriceItem.objects.get().valid_from), '2026-12-01')
        self.assertIn('same 1', self.load([row], '--apply'))

    def test_bad_files(self):
        row = {'code': 'a', 'name': 'x', 'amount_cents': 100}
        self.assertRefused('{', 'can not be read')
        self.assertRefused({'code': 'a'}, 'must be a list')
        self.assertRefused([row, row], 'twice')
        self.assertRefused([{**row, 'approved': True}], 'can not approve')
        self.assertRefused([{**row, 'approved_by': 1}], 'unknown fields approved_by')
        self.assertRefused([{**row, 'kind': 'gift'}], 'unknown kind')
        self.assertRefused([{**row, 'amount_cents': None}], 'needs an amount')
        for amount in (100.5, '100', True, 0, -5):
            self.assertRefused([{**row, 'amount_cents': amount}], 'whole cents')
        self.assertRefused([{**row, 'name': ''}], 'Nothing was written')
        self.assertRefused([{'code': 'ok', 'name': 'x', 'amount_cents': 1}, {**row, 'valid_from': 'soon'}],
                           'Nothing was written')
        self.assertIn('can not be read', self.refused('billing_prices', '--load', '/no/such/file.json'))

    def test_export(self):
        make_price(code='a', name='Apostille, DC', approval_note='mail of Dec 1')
        rows = list(csv.DictReader(io.StringIO(self.ok('billing_prices', '--export'))))
        self.assertEqual((rows[0]['code'], rows[0]['name'], rows[0]['amount_cents'], rows[0]['approved'],
                          rows[0]['min_cents'], rows[0]['approval_note']),
                         ('a', 'Apostille, DC', '19500', 'True', '', 'mail of Dec 1'))
        self.assertNotIn('approved_by', rows[0])


class ReplayTests(CommandCase):
    def setUp(self):
        super().setUp()
        patcher = patch('billing.management.commands.billing_replay.apply_square_event')
        self.task = patcher.start()
        self.addCleanup(patcher.stop)

    def event(self, state: str, days: int = 0, **fields) -> SquareEvent:
        event = SquareEvent.objects.create(**{
            'event_id': f'{state}-{days}', 'environment': 'fake', 'event_type': 'invoice.updated', 'state': state,
            'attempts': 9, 'error_code': 'X', 'next_at': timezone.now(), 'finished_at': timezone.now()} | fields)
        SquareEvent.objects.filter(pk=event.pk).update(received_at=timezone.now() - timedelta(days=days))
        return event

    def replayed(self, *args) -> set[int]:
        self.task.delay.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            self.ok('billing_replay', *args)
        return {call.args[0] for call in self.task.delay.call_args_list}

    def test_dead_and_since(self):
        dead, old, done = self.event('dead'), self.event('dead', days=5), self.event('done', days=1)
        ignored, waiting = self.event('ignored'), self.event('new')
        self.event('done', environment='production', event_id='p')
        self.event('working', lease_until=timezone.now() + timedelta(minutes=1))
        day = (timezone.now() - timedelta(days=2)).date().isoformat()

        self.assertEqual(self.replayed('--dead', '--since', day), {dead.pk})
        dead.refresh_from_db()
        self.assertEqual((dead.state, dead.attempts, dead.error_code, dead.next_at, dead.finished_at),
                         ('new', 0, '', None, None))
        self.assertEqual(self.replayed('--dead'), {old.pk})
        self.assertEqual(self.replayed('--since', day), {done.pk, ignored.pk})
        waiting.refresh_from_db()
        self.assertEqual(waiting.attempts, 9)

    def test_one_event(self):
        event = self.event('done')
        self.event('done', days=1)
        self.assertEqual(self.replayed('--event', event.event_id), {event.pk})
        self.assertEqual(self.replayed('--event', 'nothing'), set())

    def test_one_invoice(self):
        invoice = make_published()
        with patch('billing.sync.sync_invoice', return_value=invoice) as synced:
            self.assertIn(f'{invoice.ref} published UNPAID version 1',
                          self.ok('billing_replay', '--invoice', invoice.ref))
        synced.assert_called_once_with(invoice.square_invoice_id, reason='replay')
        with patch('billing.sync.sync_invoice', return_value=None):
            self.assertIn('not found', self.refused('billing_replay', '--invoice', invoice.ref))
        with patch('billing.sync.sync_invoice', side_effect=square_client.SquareAuth('UNAUTHORIZED')):
            self.assertIn('UNAUTHORIZED', self.refused('billing_replay', '--invoice', invoice.ref))
        with override_settings(SQUARE_ENVIRONMENT='sandbox', SQUARE_ACCESS_TOKEN=TOKEN, SQUARE_LOCATION_IDS='L_DC',
                               INVOICES_TEST_ONLY='on'):
            self.assertIn('not an invoice', self.refused('billing_replay', '--invoice', invoice.ref))

    def test_refusals(self):
        event = self.event('dead')
        for args in ((), ('--dead', '--event', 'x'), ('--since', '2026-12-01', '--invoice', 'x')):
            self.assertIn('Give one of', self.refused('billing_replay', *args))
        self.assertIn('YYYY-MM-DD', self.refused('billing_replay', '--since', 'monday'))
        with override_settings(INVOICES_ENABLED='off'):
            self.assertIn('is off', self.refused('billing_replay', '--dead'))
        event.refresh_from_db()
        self.assertEqual(event.state, 'dead')


class ReplayRunTests(CommandCase):
    def test_a_dead_event_and_an_invoice_read_square_again(self):
        customer = self.square.make_customer(given_name='Jane', email_address='jane@clients.test')
        invoice_id = self.square.make_manual(customer)
        SquareEvent.objects.create(event_id='dead', environment='fake', event_type='invoice.published', state='dead',
                                   object_type='invoice', object_id=invoice_id, attempts=20)

        with self.captureOnCommitCallbacks(execute=True):
            self.assertIn('replayed 1 event', self.ok('billing_replay', '--dead'))

        self.assertEqual(SquareEvent.objects.get().state, 'done')
        mirror = Invoice.objects.get(square_invoice_id=invoice_id)
        self.assertEqual((mirror.source, mirror.square_status, mirror.paid_gross_cents), ('square_manual', 'UNPAID', 0))

        self.square.pay(invoice_id)
        out = self.ok('billing_replay', '--invoice', mirror.ref)

        mirror.refresh_from_db()
        self.assertIn(f'{mirror.ref} imported PAID', out)
        self.assertEqual(mirror.status, 'Paid in Full')


class DocsTests(SimpleTestCase):
    """The three documents exist, name every setting and module, and hold the commands as they are."""

    def read(self, name: str) -> str:
        return (Path(checks.__file__).resolve().parents[2] / 'docs' / name).read_text(encoding='utf-8')

    def test_owner_checklist(self):
        owner = self.read('INVOICES-OWNER-CHECKLIST.md')
        for name in ('SQUARE_ENVIRONMENT', 'SQUARE_ACCESS_TOKEN', 'SQUARE_LOCATION_IDS', 'SQUARE_WEBHOOK_URL',
                     'SQUARE_WEBHOOK_SIGNATURE_KEY', 'INVOICES_ENABLED', 'INVOICES_MODE', 'INVOICES_TEST_ONLY',
                     'INVOICES_TEST_EMAILS', 'INVOICES_SOURCES_ALLOWED', 'INVOICES_ZOHO_WRITEBACK',
                     'INVOICES_GMAIL_ENABLED', 'INVOICES_EMIT_SIGNALS', 'INVOICES_NOTIFY_EMAILS', 'PII_HASH_SALT'):
            self.assertIn(f'`{name}`', owner)
        for step in 'ABCDEFGHIJKLMN':
            self.assertIn(f'\n## {step}. ', owner)
        for command in ('square_check --locations', 'square_check --webhook-test', 'billing_replay --dead',
                        *(f'square_setup --{mode} --confirm {word}' for mode in ('apply', 'disable')
                          for word in ('sandbox', 'production')),
                        'billing_prices --load billing/data/price_seed.json --apply', 'billing_prices --export'):
            self.assertIn(command, owner)

    def test_zoho_setup(self):
        zoho = self.read('ZOHO-INVOICES-SETUP.md')
        for module in flags.MODULES:
            self.assertIn(f'`{module}`', zoho)
            url = f'`https://api.dcmobilenotary.net{reverse("billing_panel")}?module={module}&id=`'
            (self.assertNotIn if module == 'Contacts' else self.assertIn)(url, zoho)
        for spec in schema_spec.SQUARE_CONTACT_FIELDS:
            self.assertIn(f'| `{spec.api_name}`', zoho)

    def test_manager_guide(self):
        self.assertIn('only after somebody attaches them', self.read('INVOICES-MANAGER-GUIDE.md'))

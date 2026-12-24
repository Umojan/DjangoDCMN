"""The invoice part of the Gmail sidebar: who the client is, what is shown, links only, zero writes on a match."""

import json
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from billing import gmail
from billing.messages import gmail as messages
from billing.models import BillingControl, InvoiceAction
from billing.tests.support import BillingTestCase
from crm import gmail_views
from crm.alerts import BEAT_HEARTBEAT_KEY
from crm.gmail_views import CrmGmailPolicy
from crm.models import EngineRequest
from crm.testing import FakeResponse
from quotes.models import GAQL_MODULE

API_HOST = 'https://api.dcmobilenotary.net'
GOOGLE_CLIENT = 'test-app.apps.googleusercontent.com'
MANAGER = 'manager@dcmn.test'
CLIENT = 'jane@clients.test'
CLAIMS = {'iss': 'https://accounts.google.com', 'aud': GOOGLE_CLIENT, 'sub': '1234', 'email': MANAGER,
          'email_verified': True}
STAFF = {'CRM_GMAIL_ALLOWED_EMAILS': [MANAGER, 'vlad@gmail.com'],
         'EMAIL_OFFICE_RECEIVER': ['Office <office@dcmn.test>'],
         'DEFAULT_FROM_EMAIL': 'support@dcmobilenotary.test', 'EMAIL_CLIENT_FROM': 'DCMN <hello@mail.dcmn.test>',
         'APPLICATIONS_NOTIFY_EMAILS': [], 'REVIEWS_NOTIFY_EMAILS': None, 'QUOTES_NOTIFY_EMAILS': ['broken address'],
         'OPS_ALERT_EMAILS': ['ops@dcmn.test']}


def url_of(module: str, record_id: str, *, origin: str = '') -> str:
    return f'{API_HOST}/billing/panel/?' + urlencode({'module': module, 'id': record_id, 'from': origin})


@override_settings(**STAFF)
class PickSenderTests(SimpleTestCase):
    def assertSender(self, expected, from_, to=(), reply_to=''):
        self.assertEqual(gmail.pick_sender(from_, list(to), reply_to), expected)

    def test_from(self):
        self.assertSender(CLIENT, 'Jane Doe <JANE@clients.test>', ['office@dcmn.test'], 'other@clients.test')
        self.assertSender('friend@gmail.com', 'friend@gmail.com')

    def test_an_own_reply_takes_the_one_outside_recipient(self):
        for own in ('office@dcmn.test', 'new.person@dcmn.test', 'hello@mail.dcmn.test', 'VLAD@gmail.com'):
            self.assertSender(CLIENT, own, ['office@dcmn.test', CLIENT, CLIENT.upper()])
            self.assertSender(None, own, [CLIENT, 'other@clients.test'])
            self.assertSender(None, own, ['ops@dcmn.test', 'no-reply@bank.test'])

    def test_a_website_form_has_the_client_in_reply_to(self):
        self.assertSender(CLIENT, 'support@dcmobilenotary.test', ['office@dcmn.test'], CLIENT)
        self.assertSender(CLIENT, 'noreply@forms.test', ['office@dcmn.test'], CLIENT)
        self.assertSender(None, 'noreply@forms.test', ['office@dcmn.test'], f'{CLIENT}, other@clients.test')

    def test_no_reply_and_notification_mailboxes(self):
        for local in ('noreply', 'no-reply', 'No_Reply', 'donotreply', 'do-not-reply', 'orders-noreply', 'noreply2',
                      'notifications', 'notification+abc', 'notify', 'alerts', 'mailer-daemon', 'postmaster', 'bounce'):
            self.assertFalse(gmail.is_client(f'{local}@shop.test'), local)
        for local in ('reply', 'casanova', 'jane.noreen', 'notary', 'alert.jane'):
            self.assertTrue(gmail.is_client(f'{local}@shop.test'), local)

    def test_nothing_readable_is_nobody(self):
        for from_ in ('', 'invalid sender', 'a@clients.test, b@clients.test'):
            self.assertSender(None, from_, [CLIENT], CLIENT)


@override_settings(**STAFF, CRM_GMAIL_ENABLED=True, CRM_GMAIL_OAUTH_CLIENT_ID=GOOGLE_CLIENT, CRM_ENGINE_MODE='live',
                   CRM_ENGINE_TEST_ONLY=True, CRM_SOURCES_ALLOWED=[GAQL_MODULE], INVOICES_GMAIL_ENABLED='on',
                   BASE_URL=API_HOST)
class GmailCase(BillingTestCase):
    def setUp(self):
        super().setUp()
        cache.set(BEAT_HEARTBEAT_KEY, time.time(), 3600)
        patcher = patch('crm.gmail_auth.id_token.verify_oauth2_token', return_value=CLAIMS)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, name: str, data: dict, *, token: str = 'header.claims.signature'):
        headers = {'HTTP_AUTHORIZATION': f'Bearer {token}'} if token else {}
        return self.client.post(reverse(name), json.dumps(data), content_type='application/json', **headers)

    def context(self, *, status: int = 200, **changes) -> dict:
        data = {'api_version': 'gm.v1', 'from': CLIENT, 'to': ['office@dcmn.test'], 'reply_to': '', 'orders': False,
                **changes}
        response = self.post('billing_gmail_context', data)
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        return response.json()

    def contact(self, **fields) -> dict:
        return self.crm.add('Contacts', **{'Full_Name': 'Jane Doe', 'Email': CLIENT} | fields)

    def order(self, module: str = 'Apostille_Services', **fields) -> dict:
        name, email, stage = {'Apostille_Services': ('Client_Name', 'Client_Email', 'Status'),
                              'I_9_Verification': ('Client_Name', 'Client_Email', 'Stage'),
                              'Translation_Services': ('Client_Name1', 'Email', 'Translation_Status'),
                              GAQL_MODULE: ('Client_Name', 'Client_Email', 'Quote_Status')}[module]
        return self.crm.add(module, **{'Name': 'Order', name: 'Jane Doe', email: CLIENT, stage: 'In Progress'} | fields)


class ContextTests(GmailCase):
    def test_engine_test_only_never_hides_a_client_that_billing_may_invoice(self):
        contact = self.contact()
        order = self.order(Client_Contact={'id': contact['id'], 'name': 'Jane Doe'})
        quote = self.order(GAQL_MODULE)

        answer = self.context(orders=True)

        self.assertEqual([row['id'] for row in answer['contacts']], [contact['id']])
        self.assertEqual(answer['contacts'][0]['invoice_url'], url_of('Contacts', contact['id'], origin='gmail'))
        shown = {row['id']: row for row in answer['records']}
        self.assertEqual(set(shown), {order['id'], quote['id']})
        for row in shown.values():
            self.assertFalse(row['actionable'])   # no Add service: the engine is in test only
            self.assertEqual(row['invoice_url'], url_of(row['module'], row['id'], origin='gmail'))
        self.assertEqual(shown[order['id']]['contact_id'], contact['id'])
        self.assertFalse(self.zoho_writes())
        self.assertFalse(EngineRequest.objects.exists())

    @override_settings(BOOKINGS_ENABLED='on', BOOKINGS_TEST_ONLY='on')
    def test_the_link_to_book_an_appointment(self):
        real = self.order()
        test = self.order(GAQL_MODULE, Client_Name='ZZ TEST Jane')
        rows = {row['id']: row for row in self.context(orders=True)['records']}
        self.assertNotIn('appointment_url', rows[real['id']])
        self.assertEqual(rows[test['id']]['appointment_url'], url_of(GAQL_MODULE, test['id'], origin='gmail').replace(
            reverse('billing_panel'), reverse('booking_panel')))

    def test_a_test_client_gets_both_actions_in_engine_modules_only(self):
        self.order(GAQL_MODULE, Client_Name='ZZ TEST Jane')
        self.order(Client_Name='ZZ TEST Jane')

        rows = {row['module']: row for row in self.context(orders=True)['records']}

        self.assertTrue(rows[GAQL_MODULE]['actionable'])
        self.assertFalse(rows['Apostille_Services']['actionable'])
        self.assertTrue(all(row['invoice_url'] for row in rows.values()))

    def test_the_first_call_reads_contacts_only(self):
        self.contact()
        self.order()

        answer = self.context()

        self.assertEqual((answer['sender'], len(answer['contacts']), answer['records'], answer['orders']),
                         (CLIENT, 1, [], False))
        self.assertEqual([call.url.split('/v2/')[1] for call in self.http.calls], ['Contacts/search'])
        self.context()
        self.assertEqual(len(self.http.calls), 1)
        self.assertEqual(len(self.context(orders=True)['records']), 1)
        self.assertEqual(sum('Contacts/search' in call.url for call in self.http.calls), 1)

    def test_a_client_with_orders_and_no_contact_is_found_at_once(self):
        lead = self.order(Client_Email=None, Email=CLIENT)

        for answer in (self.context(), self.context(**{'from': 'office@dcmn.test', 'query': CLIENT})):
            self.assertEqual((answer['contacts'], [row['id'] for row in answer['records']], answer['orders']),
                             ([], [lead['id']], True))
            self.assertEqual(answer['records'][0]['invoice_url'],
                             url_of('Apostille_Services', lead['id'], origin='gmail'))

    def test_an_order_with_another_address_gives_its_contact(self):
        home = self.contact(Email='jane.home@clients.test')
        order = self.order(Client_Contact={'id': home['id'], 'name': 'Jane Doe'})
        self.order(GAQL_MODULE, Name_of_Client={'id': home['id'], 'name': 'Jane Doe'})

        answer = self.context()

        self.assertEqual([(row['id'], row['name'], row['invoice_url']) for row in answer['contacts']],
                         [(home['id'], 'Jane Doe', url_of('Contacts', home['id'], origin='gmail'))])
        self.assertIn(order['id'], [row['id'] for row in answer['records']])

    def test_the_contact_of_an_order_when_contacts_can_not_be_read(self):
        contact = self.contact()
        self.order(Client_Contact={'id': contact['id'], 'name': 'Jane Doe'})
        real_search = type(self.crm)._search

        def contacts_down(crm, module, params):
            return FakeResponse(500, {}) if module == 'Contacts' else real_search(crm, module, params)

        with patch.object(type(self.crm), '_search', contacts_down):
            answer = self.context(orders=True)

        self.assertEqual(([row['id'] for row in answer['contacts']], answer['partial']), ([contact['id']], True))

    def test_an_unknown_sender_has_no_contact_and_no_orders(self):
        answer = self.context()

        self.assertEqual((answer['contacts'], answer['records'], answer['orders'], answer['partial']),
                         ([], [], True, False))

    def test_a_chat_lead_is_shown_only_when_there_is_nothing_else(self):
        lead = self.crm.add('Leads', Full_Name='Jane Doe', Email=CLIENT, Lead_Status=None)

        answer = self.context()
        self.assertEqual([(row['id'], row['module'], row['name'], row['actionable']) for row in answer['records']],
                         [(lead['id'], 'Leads', 'Jane Doe', False)])
        self.assertIn('/tab/Leads/', answer['records'][0]['record_url'])
        self.assertFalse({'invoice_url', 'appointment_url'} & set(answer['records'][0]))

        cache.clear()
        order = self.order()
        self.assertEqual([row['id'] for row in self.context()['records']], [order['id']])
        cache.clear()
        self.contact()
        self.assertEqual((self.context()['records'], [row['id'] for row in self.context(orders=True)['records']]),
                         ([], [order['id']]))

    def test_a_lead_is_no_answer_when_an_order_module_could_not_be_read(self):
        self.crm.add('Leads', Full_Name='Jane Doe', Email=CLIENT)
        real_search = type(self.crm)._search

        def deals_down(crm, module, params):
            return FakeResponse(500, {}) if module == 'Deals' else real_search(crm, module, params)

        with patch.object(type(self.crm), '_search', deals_down):
            answer = self.context()

        self.assertEqual((answer['records'], answer['partial']), ([], True))

    def test_the_button_to_load_the_orders_stays_when_none_could_be_read(self):
        real_search = type(self.crm)._search

        def orders_down(crm, module, params):
            return real_search(crm, module, params) if module == 'Contacts' else FakeResponse(500, {})

        with patch.object(type(self.crm), '_search', orders_down):
            answer = self.context()

        self.assertEqual((answer['contacts'], answer['records'], answer['orders'], answer['partial']),
                         ([], [], False, True))

    def test_several_contacts(self):
        ids = {self.contact()['id'], self.contact(Full_Name='John Doe')['id']}

        answer = self.context()

        self.assertEqual({row['id'] for row in answer['contacts']}, ids)
        self.assertEqual(answer['create_contact'], {'allowed': True, 'message': ''})

    def test_i9_and_translation_are_read_with_billing_maps(self):
        contact = self.contact()
        i9 = self.order('I_9_Verification', Client_Contact={'id': contact['id']})
        translation = self.order('Translation_Services', Client_Name={'id': contact['id'], 'name': 'Jane Doe'})

        rows = {row['module']: row for row in self.context(orders=True)['records']}

        self.assertEqual(rows['I_9_Verification']['id'], i9['id'])
        self.assertEqual(rows['Translation_Services']['id'], translation['id'])
        self.assertEqual({row['contact_id'] for row in rows.values()}, {contact['id']})
        self.assertIn('/tab/CustomModule3/', rows['Translation_Services']['record_url'])

    def test_closed_orders_are_kept_at_the_end_and_lost_ones_hidden(self):
        closed = self.order(Status='Delivered', Created_Time='2026-12-03T10:00:00-05:00')
        opened = self.order(Created_Time='2026-12-01T10:00:00-05:00')
        for stage in ('Lost', 'Canceled', 'Marked as spam'):
            self.order(Status=stage)

        rows = self.context(orders=True)['records']

        self.assertEqual([row['id'] for row in rows], [opened['id'], closed['id']])
        self.assertTrue(rows[1]['closed'])
        self.assertTrue(rows[1]['invoice_url'])
        self.assertFalse(rows[1]['actionable'])
        self.assertNotIn('closed', rows[0])

    @override_settings(INVOICES_TEST_ONLY='on', CRM_ENGINE_TEST_ONLY=False)
    def test_a_closed_order_that_can_not_be_invoiced_stays_hidden(self):
        self.order(GAQL_MODULE, Quote_Status='Lost deal')
        self.order(GAQL_MODULE, Quote_Status='Completed')
        self.order(Status='Delivered', Client_Name='ZZ TEST Jane')
        shown = self.context(orders=True)
        self.assertEqual([row['module'] for row in shown['records']], ['Apostille_Services'])
        self.assertEqual(shown['invoices'], {'enabled': True, 'message': messages.TEST_ONLY, 'pause_reason': ''})

    @override_settings(INVOICES_TEST_ONLY='on')
    def test_billing_test_only(self):
        self.contact()
        test = self.contact(Full_Name='ZZ TEST Jane')
        self.order()
        order = self.order(Client_Name='ZZ TEST Jane')

        answer = self.context(orders=True)

        self.assertEqual([row['id'] for row in answer['contacts']], [test['id']])
        self.assertEqual([row['id'] for row in answer['records']], [order['id']])

    @override_settings(INVOICES_SOURCES_ALLOWED='Apostille_Services')
    def test_a_contact_that_can_not_be_billed_is_still_the_home_of_its_orders(self):
        contact = self.contact()
        order = self.order(Client_Contact={'id': contact['id']})
        self.order('I_9_Verification')

        answer = self.context(orders=True)

        self.assertEqual([row['id'] for row in answer['contacts']], [contact['id']])
        self.assertNotIn('invoice_url', answer['contacts'][0])
        self.assertEqual([row['id'] for row in answer['records']], [order['id']])
        self.assertEqual(answer['create_contact'], {'allowed': False, 'message': messages.CONTACTS_OFF})

    def test_billing_off_is_the_engine_answer_without_links(self):
        self.contact()
        test = self.contact(Full_Name='ZZ TEST Jane')
        self.order()
        quote = self.order(GAQL_MODULE, Client_Name='ZZ TEST Jane')
        self.order(GAQL_MODULE, Client_Name='ZZ TEST Jane', Quote_Status='Completed')
        for change, message in (({'INVOICES_ENABLED': 'off'}, messages.OFF),
                                ({'INVOICES_GMAIL_ENABLED': 'off'}, messages.GMAIL_OFF)):
            with self.subTest(change=change), override_settings(**change):
                answer = self.context(orders=True)
                self.assertEqual([row['id'] for row in answer['contacts']], [test['id']])
                self.assertEqual([row['id'] for row in answer['records']], [quote['id']])
                self.assertTrue(answer['records'][0]['actionable'])
                self.assertNotIn('invoice_url', json.dumps(answer))
                self.assertEqual(answer['invoices'], {'enabled': False, 'message': message, 'pause_reason': ''})
                self.assertEqual(answer['create_contact'], {'allowed': False, 'message': message})
                crm = self.post('crm_gmail_context', {'api_version': 'gm.v1', 'email': CLIENT}).json()
                self.assertEqual((answer['contacts'], answer['records']), (crm['contacts'], crm['records']))

    def test_an_apostille_phone_lead_is_found_by_its_other_email_field(self):
        """Phone leads write the address to `Email`; the panel finds them by both fields, so does the sidebar."""
        lead = self.order(Client_Email=None, Email=CLIENT)
        self.order(Client_Email=None, Email='JANE@clients.test.example')
        self.order(Client_Email='other@clients.test', Email=None)
        real_search = type(self.crm)._search

        def look_alikes(crm, module, params):   # Zoho's equals may return similar addresses: here every row
            rows = [dict(row) for row in crm.records[module].values()]
            return FakeResponse(200, {'data': rows}) if module == 'Apostille_Services' else real_search(crm, module, params)

        with patch.object(type(self.crm), '_search', look_alikes):
            answer = self.context(orders=True)

        self.assertEqual([row['id'] for row in answer['records']], [lead['id']])
        self.assertEqual(answer['records'][0]['invoice_url'], url_of('Apostille_Services', lead['id'], origin='gmail'))

    def test_a_pause_shows_at_once_and_keeps_the_links(self):
        self.contact()
        self.assertEqual(self.context()['invoices'], {'enabled': True, 'message': '', 'pause_reason': ''})

        BillingControl(paused=True, reason='Wrong prices').save()

        answer = self.context()
        self.assertEqual(answer['invoices'], {'enabled': True, 'message': 'New invoices are paused: Wrong prices',
                                              'pause_reason': 'Wrong prices'})
        self.assertTrue(answer['contacts'][0]['invoice_url'])

    @override_settings(INVOICES_MODE='dry_run')
    def test_dry_run_has_links_and_no_new_contacts(self):
        answer = self.context()
        self.assertEqual(answer['create_contact'], {'allowed': False, 'message': messages.DRY_RUN})
        self.assertTrue(answer['invoices']['enabled'])

    def test_nobody_is_searched_for_an_address_that_is_no_client(self):
        answer = self.context(**{'from': 'noreply@shop.test', 'to': [MANAGER]})

        self.assertEqual((answer['sender'], answer['contacts'], answer['records']), (None, [], []))
        self.assertEqual(answer['create_contact'], {'allowed': False, 'message': ''})
        self.assertNoHttp()

    def test_reply_to_and_to(self):
        contact = self.contact()
        for change in ({'from': 'support@dcmobilenotary.test', 'reply_to': CLIENT}, {'from': MANAGER, 'to': [CLIENT]}):
            answer = self.context(**change)
            self.assertEqual((answer['sender'], answer['contacts'][0]['id']), (CLIENT, contact['id']))

    def test_partial_answers_are_kept_for_30_seconds(self):
        self.contact()
        self.order()
        self.crm.fail[('GET', 'Deals')].append(FakeResponse(429, {'code': 'TOO_MANY_REQUESTS'}))
        with patch('crm.gmail_views.cache.set', wraps=cache.set) as stored, \
                self.assertLogs('crm.gmail_views') as logged:
            answer = self.context(orders=True)
        self.assertTrue(answer['partial'])
        self.assertEqual(len(answer['records']), 1)
        self.assertNotIn(CLIENT, '\n'.join(logged.output))
        lookups = [call.args[2] for call in stored.call_args_list if call.args[0].startswith('crm:gmail:context:')]
        self.assertEqual(lookups, [120, 30])

    def test_zoho_down(self):
        self.crm.fail[('GET', 'Contacts')].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        self.assertEqual(self.context(status=503)['detail'], 'zoho_unavailable')

    def test_bad_bodies(self):
        for change in ({'api_version': 'gm.v2'}, {'to': 'x'}, {'from': None}, {'orders': 'maybe'},
                       {'query': 'x' * 401}, {'to': [CLIENT] * 51}):
            self.assertEqual(self.context(status=400, **change)['detail'], 'bad_request')
        self.assertNoHttp()


class QueryTests(GmailCase):
    def test_email(self):
        other = self.contact(Email='other@clients.test')
        answer = self.context(query=' Other@Clients.test ', **{'from': MANAGER})
        self.assertEqual([row['id'] for row in answer['contacts']], [other['id']])
        self.assertIsNone(answer['sender'])

    def test_contact_link(self):
        contact = self.contact(Full_Name='Other Person')
        order = self.order(Client_Contact={'id': contact['id']})
        self.contact()
        query = f'https://crm.zoho.com/crm/org882204370/tab/Contacts/{contact["id"]}'

        answer = self.context(query=query)
        self.assertEqual([row['id'] for row in answer['contacts']], [contact['id']])
        self.assertEqual((answer['records'], answer['orders']), ([], False))

        answer = self.context(query=query, orders=True)
        self.assertEqual([row['id'] for row in answer['contacts']], [contact['id']])
        self.assertEqual([row['id'] for row in answer['records']], [order['id']])

    def test_order_link_gives_the_order_and_its_contact(self):
        order = self.order(Client_Contact={'id': '7100000000000000777', 'name': 'Jane Doe'}, Client_Email='x@y.test')

        answer = self.context(query=f'https://crm.zoho.com/crm/tab/CustomModule2/{order["id"]}')

        self.assertEqual([(row['id'], row['name']) for row in answer['contacts']],
                         [('7100000000000000777', 'Jane Doe')])
        self.assertTrue(answer['contacts'][0]['invoice_url'])
        self.assertEqual([row['id'] for row in answer['records']], [order['id']])
        self.assertTrue(answer['orders'])

    @override_settings(INVOICES_TEST_ONLY='on')
    def test_a_link_is_under_the_same_rules(self):
        order, contact = self.order(), self.contact()
        for path in (f'CustomModule2/{order["id"]}', f'Contacts/{contact["id"]}', 'Contacts/7100000000000099999'):
            answer = self.context(query=f'https://crm.zoho.com/crm/tab/{path}')
            self.assertEqual((answer['contacts'], answer['records']), ([], []), path)

    @override_settings(INVOICES_SOURCES_ALLOWED='Contacts')
    def test_a_link_of_a_module_that_is_not_allowed_is_not_read(self):
        order = self.order()
        self.assertEqual(self.context(query=f'https://crm.zoho.com/crm/tab/CustomModule2/{order["id"]}')['records'], [])
        self.assertNoHttp()

    def test_anything_else(self):
        for query in ('jane', 'https://crm.zoho.com/crm/org1/tab/Contacts/7100000000000000001',
                      'https://evil.example/crm/tab/Contacts/7100000000000000001'):
            answer = self.context(query=query, status=400)
            self.assertEqual((answer['detail'], answer['message']), ('bad_query', messages.BAD_QUERY))
        self.assertNoHttp()

    def test_zoho_down(self):
        self.crm.fail[('GET', 'Contacts')].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        query = 'https://crm.zoho.com/crm/tab/Contacts/7100000000000000001'
        self.assertEqual(self.context(query=query, status=503)['detail'], 'zoho_unavailable')


class ContactTests(GmailCase):
    def create(self, *, status: int = 200, **changes) -> dict:
        data = {'email': CLIENT, 'first_name': 'Jane', 'last_name': 'Doe', **changes}
        response = self.post('billing_gmail_contact', data)
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def assertRefused(self, code: str, **changes):
        answer = self.create(status=409, **changes)
        self.assertEqual((answer['ok'], answer['detail']), (False, code))
        self.assertFalse(self.zoho_writes())

    def test_a_match_makes_zero_writes(self):
        contact = self.contact(Full_Name='Jane Existing', Phone=None)

        answer = self.create(email=CLIENT.upper())

        self.assertEqual((answer['created'], answer['contact']['id'], answer['contact']['name']),
                         (False, contact['id'], 'Jane Existing'))
        self.assertEqual(answer['invoice_url'], url_of('Contacts', contact['id'], origin='gmail'))
        self.assertFalse(self.zoho_writes())
        self.assertFalse(InvoiceAction.objects.exists())

    def test_a_similar_address_is_no_match(self):
        self.http.queue(FakeResponse(200, {'data': [{'id': '7100000000000000009', 'Email': CLIENT + '.test'}]}))
        self.assertTrue(self.create()['created'])

    def test_created_once_audited_without_client_data(self):
        self.assertEqual(self.context()['contacts'], [])

        answer = self.create(first_name='  Jane ', last_name=' Mary \t Doe ')

        self.assertTrue(answer['created'])
        self.assertEqual(answer['contact']['name'], 'Jane Mary Doe')
        self.assertIn('/tab/Contacts/', answer['contact']['record_url'])
        [call] = self.zoho_writes()
        self.assertEqual(call.json, {'data': [{'Last_Name': 'Mary Doe', 'Email': CLIENT, 'First_Name': 'Jane'}],
                                     'trigger': []})
        action = InvoiceAction.objects.get()
        self.assertEqual((action.kind, action.caller, action.data), ('contact_created', 'gmail', {
            'contact_id': answer['contact']['id'], 'created': True}))
        self.assertEqual(set(action.actor), {'kind', 'gmail_actor_id'})
        # The answer "there is none" is not served any more.
        self.assertEqual([row['id'] for row in self.context()['contacts']], [answer['contact']['id']])

    def test_duplicate_data_returns_that_contact(self):
        self.crm.add('Contacts', id='7100000000000000555', Full_Name='Jane Doe', Email='hidden@index.test')
        duplicate = FakeResponse(400, {'data': [{'code': 'DUPLICATE_DATA', 'status': 'error', 'details': {
            'api_name': 'Email', 'id': '7100000000000000555'}}]})
        self.crm.fail[('POST', 'Contacts')] = [duplicate]
        answer = self.create()
        self.assertEqual((answer['created'], answer['contact']['id'], answer['contact']['name']),
                         (False, '7100000000000000555', 'Jane Doe'))

        self.crm.fail[('POST', 'Contacts')] = [duplicate]
        with override_settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=CLIENT):
            answer = self.create(first_name='ZZ', last_name='TEST Jane', status=409)
            self.assertEqual((answer['detail'], answer['message']), ('test_only', messages.TEST_CONTACT))

    @override_settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS='test@dcmn-test.example')
    def test_test_only_needs_a_test_address(self):
        """As in the panel: a ZZ TEST name alone never makes a production contact for a real client's address."""
        self.assertRefused('test_email', first_name='ZZ', last_name='TEST Jane')
        self.assertNoHttp()
        self.assertEqual(self.context()['create_contact'], {'allowed': False, 'message': messages.TEST_EMAIL})
        self.assertEqual(self.context(**{'from': 'test@dcmn-test.example'})['create_contact'],
                         {'allowed': True, 'message': ''})
        created = self.create(email='TEST@dcmn-test.example', first_name='ZZ', last_name='TEST Jane')
        self.assertTrue(created['created'])

    @override_settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=CLIENT)
    def test_test_only(self):
        self.assertRefused('test_only')
        real = self.contact()
        self.assertRefused('test_only', first_name='ZZ', last_name='TEST Jane')
        del self.crm.records['Contacts'][real['id']]
        self.assertTrue(self.create(first_name='ZZ', last_name='TEST Jane')['created'])

    def test_several_contacts_are_for_a_person_to_choose(self):
        self.contact()
        self.contact(Full_Name='John Doe')
        self.assertRefused('several_contacts')

    def test_only_in_live_and_only_for_clients(self):
        with override_settings(INVOICES_MODE='dry_run'):
            self.assertRefused('dry_run')
        with override_settings(INVOICES_ENABLED='off'):
            self.assertRefused('off')
        with override_settings(INVOICES_GMAIL_ENABLED='off'):
            self.assertRefused('off')
        with override_settings(INVOICES_SOURCES_ALLOWED='Deals'):
            self.assertRefused('module_not_allowed')
        for email in (MANAGER, 'anyone@dcmn.test', 'vlad@gmail.com', 'no-reply@shop.test'):
            cache.clear()
            self.assertRefused('not_client', email=email)
        self.assertNoHttp()

    def test_bad_bodies(self):
        for change in ({'email': 'x'}, {'last_name': ' '}, {'last_name': 'x' * 81}, {'first_name': 'x' * 41}):
            self.assertEqual(self.create(status=400, **change)['detail'], 'bad_request')
        self.assertNoHttp()

    def test_zoho_down(self):
        self.crm.fail[('GET', 'Contacts')].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        self.assertEqual(self.create(status=503)['message'], messages.ZOHO_DOWN)
        self.crm.fail[('POST', 'Contacts')].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        with self.assertLogs('billing.gmail', 'WARNING') as logged:
            self.assertEqual(self.create(status=503)['message'], messages.ZOHO_DOWN_CREATING)
        self.assertNotIn(CLIENT, '\n'.join(logged.output))

    def test_five_a_minute_per_person(self):
        self.contact()
        for _ in range(5):
            self.create()
        self.assertEqual(self.create(status=429)['detail'], 'throttled')


class AccessTests(GmailCase):
    URLS = ('billing_gmail_context', 'billing_gmail_contact')

    def test_identity(self):
        for name in self.URLS:
            self.assertEqual(self.post(name, {}, token='').status_code, 401)
            self.assertEqual(self.post(name, {}, token='no-jwt').status_code, 401)
            with override_settings(CRM_GMAIL_ALLOWED_EMAILS=['other@dcmn.test']):
                self.assertEqual(self.post(name, {}).status_code, 403)
            with override_settings(CRM_ACTION_KEYS='gmail:dummy-gmail-key'):
                key = self.client.post(reverse(name), '{}', content_type='application/json',
                                       HTTP_X_DCMN_KEY='dummy-gmail-key')
                self.assertEqual(key.status_code, 401)
            self.assertEqual(self.client.get(reverse(name)).status_code, 401)
        self.assertNoHttp()

    @override_settings(CRM_GMAIL_ENABLED=False)
    def test_the_integration_flag_is_first(self):
        for name in self.URLS:
            self.assertEqual(self.post(name, {}).status_code, 404)

    def test_thirty_a_minute_per_person(self):
        for _ in range(30):
            self.context(**{'from': MANAGER})
        self.assertEqual(self.context(**{'from': MANAGER}, status=429)['detail'], 'throttled')


class PolicyTests(GmailCase):
    def test_the_engine_policy_is_todays_answer(self):
        policy = CrmGmailPolicy()
        self.assertEqual(policy.modules(), (GAQL_MODULE,))
        self.assertTrue(policy.visible('Deals', 'ZZ TEST Jane'))
        self.assertFalse(policy.visible('Deals', 'Jane Doe'))
        self.assertEqual([policy.stage_class('Deals', stage) for stage in ('New', 'Closed Won', 'Spam', 'Delivered')],
                         ['open', 'hidden', 'hidden', 'hidden'])
        self.assertEqual((policy.record_flags('Deals', '1', 'x'), policy.contact_flags('1', 'x')),
                         ({'actionable': True}, {}))

    def test_the_answers_of_two_configurations_are_not_mixed(self):
        scopes = set()
        for change in ({}, {'INVOICES_MODE': 'dry_run'}, {'INVOICES_TEST_ONLY': 'on'},
                       {'INVOICES_SOURCES_ALLOWED': 'Deals'}, {'INVOICES_GMAIL_ENABLED': 'off'},
                       {'CRM_ENGINE_TEST_ONLY': False}, {'CRM_SOURCES_ALLOWED': ['Deals']}):
            with override_settings(**change):
                scopes.add(repr(gmail.BillingGmailPolicy().cache_scope()))
        self.assertEqual(len(scopes), 7)

    def test_the_addon_has_our_addresses(self):
        addon = Path(gmail_views.__file__).parent / 'gmail_addon'
        code = (addon / 'Code.gs').read_text(encoding='utf-8')
        manifest = json.loads((addon / 'appsscript.json').read_text(encoding='utf-8'))
        api = API_HOST + reverse('billing_gmail_context').removesuffix('gmail/context/')
        panel = API_HOST + reverse('billing_panel')
        self.assertIn(f"const BILLING_API_ROOT = '{api}';", code)
        self.assertIn(f"const BILLING_PANEL_ROOT = '{panel}';", code)
        self.assertIn(api, manifest['urlFetchWhitelist'])
        self.assertIn(panel, manifest['addOns']['common']['openLinkUrlPrefixes'])
        appointments = API_HOST + reverse('booking_panel')
        self.assertIn(f"const BOOKING_PANEL_ROOT = '{appointments}';", code)
        self.assertIn(appointments, manifest['addOns']['common']['openLinkUrlPrefixes'])

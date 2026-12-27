"""A new order from the open email: one card per email and service, the client's open cards first, no second contact."""

from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from billing.messages import gmail as messages
from billing.models import InvoiceAction
from billing.tests.test_gmail import CLIENT, MANAGER, GmailCase, url_of
from crm import email_orders, engine, messages as crm_messages, moves, schema
from crm.models import EngineRequest, ServiceLink
from crm.registry import REGISTRY
from crm.sources import for_quote
from crm.tasks.ops import PII_RETENTION, purge_engine_pii
from crm.testing import FakeResponse
from crm.tests.support import ENGINE_SETTINGS, saved_quote
from crm.writeback import write_back
from crm.zoho import KEY_FIELD
from orders.models import Track
from quotes.models import GAQL_MODULE
from quotes.tasks.maintenance import erase_zoho_record

APOSTILLE = 'Apostille_Services'
LIVE = {**ENGINE_SETTINGS, 'CRM_ENGINE_TEST_ONLY': False,
        'CRM_SOURCES_ALLOWED': [GAQL_MODULE, APOSTILLE, 'Embassy_Legalization']}


@override_settings(**LIVE)
class OrderCase(GmailCase):
    def order_from_email(self, *, status: int = 200, **changes) -> dict:
        data = {'api_version': 'gm.v1', 'message_id': 'msg-f:1', 'service': 'apostille', 'first_name': 'Jane',
                'last_name': 'Doe', 'email': CLIENT, **changes}
        response = self.post('billing_gmail_order', data)
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def cards(self, module: str = APOSTILLE) -> list[dict]:
        return list(self.crm.records[module].values())

    def only_card(self, module: str = APOSTILLE) -> dict:
        card, = self.cards(module)
        return card

    def assertRefused(self, code: str, status: int = 409, **changes) -> dict:
        answer = self.order_from_email(status=status, **changes)
        self.assertEqual((answer['ok'], answer['detail']), (False, code))
        self.assertFalse(self.zoho_writes())
        return answer


class NewClientTests(OrderCase):
    def test_a_new_client_gets_a_contact_and_a_lead(self):
        answer = self.order_from_email(phone='(202) 555-0123', comment='Email subject: Birth certificate')

        contact, = self.crm.records['Contacts'].values()
        self.assertEqual((contact['First_Name'], contact['Last_Name'], contact['Email'], contact['Phone']),
                         ('Jane', 'Doe', CLIENT, '+12025550123'))
        card = self.only_card()
        self.assertEqual({name: card.get(name) for name in (
            'Name', 'Status', 'Client_Name', 'Client_Email', 'Phone_Number', 'Client_Contact')}, {
            'Name': 'Apostille · Jane Doe · Gmail', 'Status': 'APOSTILE LEADS FROM GET QUOTE PIPELINE',
            'Client_Name': 'Jane Doe', 'Client_Email': CLIENT, 'Phone_Number': '+12025550123',
            'Client_Contact': {'id': contact['id']}})
        self.assertEqual(card['Client_Comments'],
                         '[Gmail] Apostille · from customer email\nEmail subject: Birth certificate')
        self.assertEqual((answer['state'], answer['message']),
                         ('created', 'The Apostille order is created in Apostille Services.'))
        row, = answer['orders']
        self.assertEqual((row['id'], row['module'], row['name'], row['actionable'], row['invoice_url']),
                         (card['id'], APOSTILLE, 'Jane Doe', True, url_of(APOSTILLE, card['id'], origin='gmail')))
        self.assertTrue(row['record_url'].endswith(card['id']))
        self.assertTrue(InvoiceAction.objects.filter(kind='contact_created', caller='gmail').exists())
        self.assertTrue(all(call.json['trigger'] == [] for call in self.zoho_writes()))    # no Zoho workflow, no email

    def test_every_service_goes_to_its_pipeline(self):
        for number, service in enumerate(email_orders.SERVICES):
            with self.subTest(service=service):
                email = f'client{number}@clients.test'
                answer = self.order_from_email(service=service, email=email, message_id=f'msg-{number}')
                spec = REGISTRY['apostille' if service == 'fbi' else service]
                self.assertEqual((answer['state'], answer['orders'][0]['module']), ('created', spec.module))
                card = self.crm.records[spec.module][answer['orders'][0]['id']]
                self.assertEqual(card[spec.stage_field], spec.intake_stage())
                self.assertEqual(card[spec.client.emails[0]], email)

    def test_an_fbi_client_is_an_apostille_lead(self):
        answer = self.order_from_email(service='fbi')

        card = self.only_card()
        self.assertEqual((card['Name'], card['Document_Type']),
                         ('Apostille (FBI) · Jane Doe · Gmail', 'FBI background check'))
        self.assertEqual(answer['message'], 'The FBI order is created in Apostille Services.')
        self.assertFalse(self.cards('Deals'))

    def test_the_sidebar_shows_the_new_order_at_once(self):
        self.assertEqual(self.context()['records'], [])
        self.order_from_email()
        self.assertEqual([row['id'] for row in self.context(orders=True)['records']], [self.only_card()['id']])

    def test_the_manager_is_on_the_request_and_no_client_is(self):
        self.order_from_email(phone='2025550123', comment='secret words')
        request = EngineRequest.objects.get()
        self.assertEqual((request.caller, request.trigger, request.actor['email'], request.state),
                         ('gmail', 'gmail', MANAGER, 'done'))
        self.assertNotIn('Jane', str(request.result))
        self.assertNotIn(CLIENT, str(request.result))


class KnownClientTests(OrderCase):
    def test_a_chosen_contact_is_read_and_never_changed(self):
        contact = self.contact(Email='jane.home@clients.test', Phone='+12025550199')
        self.order_from_email(contact_id=contact['id'], first_name='', last_name='', phone='')

        card = self.only_card()
        self.assertEqual((card['Client_Name'], card['Client_Email'], card['Phone_Number'], card['Client_Contact']),
                         ('Jane Doe', CLIENT, '+12025550199', {'id': contact['id']}))
        self.assertEqual(len(self.crm.records['Contacts']), 1)
        self.assertFalse(self.creates('Contacts') + self.puts('Contacts'))

    def test_the_email_of_the_contact_when_none_is_given(self):
        contact = self.contact(Email='jane.home@clients.test')
        self.order_from_email(contact_id=contact['id'], email='')
        self.assertEqual(self.only_card()['Client_Email'], 'jane.home@clients.test')

    def test_a_contact_with_this_email_is_used(self):
        contact = self.contact(Full_Name='J. Doe', Phone='+12025550199')
        self.order_from_email()
        card = self.only_card()
        self.assertEqual((card['Client_Name'], card['Client_Contact'], card['Phone_Number']),
                         ('Jane Doe', {'id': contact['id']}, '+12025550199'))
        self.assertFalse(self.creates('Contacts') + self.puts('Contacts'))

    def test_a_contact_that_is_gone(self):
        self.assertRefused('contact_gone', contact_id='7100000000000099999')


class RepeatTests(OrderCase):
    def test_a_second_click_opens_the_first_order(self):
        self.order_from_email()
        answer = self.order_from_email()
        card = self.only_card()
        self.assertEqual((answer['state'], answer['orders'][0]['id'], answer['after']),
                         ('exists', card['id'], card['id']))

    def test_one_more_from_the_same_email_is_made_once(self):
        first = self.order_from_email()['orders'][0]['id']
        again = {'create_new': True, 'after': first}
        self.assertEqual(self.order_from_email(**again)['state'], 'created')
        self.assertEqual(self.order_from_email(**again)['state'], 'exists')
        self.assertEqual(len(self.cards()), 2)

    def test_two_clicks_at_the_same_time(self):
        inner = []
        real = engine.handle

        def click_again(*args, **kwargs):
            if not inner:
                inner.append(None)
                inner[0] = self.order_from_email()
            return real(*args, **kwargs)

        with patch.object(engine, 'handle', click_again):
            self.assertEqual(self.order_from_email()['state'], 'created')
        self.assertEqual((inner[0]['state'], inner[0]['orders']), ('running', []))
        self.assertEqual(len(self.cards()), 1)

    def test_another_service_from_the_same_email(self):
        self.order_from_email()
        self.assertEqual(self.order_from_email(service='translation')['state'], 'created')
        self.assertEqual(len(self.crm.records['Contacts']), 1)

    def test_check_again_says_created_and_offers_nothing_more(self):
        self.order_from_email()
        answer = self.order_from_email(check=True)
        self.assertEqual((answer['state'], answer['after'], answer['orders'][0]['id']),
                         ('created', '', self.only_card()['id']))

        first = self.only_card()['id']
        again = {'create_new': True, 'after': first}
        self.crm.fail[('POST', APOSTILLE)].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        self.assertEqual(self.order_from_email(**again)['state'], 'running')
        engine.run_link(ServiceLink.objects.get(state='retry').pk)
        answer = self.order_from_email(**again, check=True)
        self.assertEqual(answer['state'], 'created')
        self.assertNotEqual(answer['orders'][0]['id'], first)
        self.assertEqual(len(self.cards()), 2)

    def test_apostille_and_fbi_from_one_email(self):
        for number, (first, second) in enumerate((('apostille', 'fbi'), ('fbi', 'apostille'))):
            one = {'email': f'client{number}@clients.test', 'message_id': f'msg-{number}'}
            card = self.order_from_email(service=first, **one)['orders'][0]['id']
            answer = self.order_from_email(service=second, **one)      # both are worked in Apostille: a question
            self.assertEqual((answer['state'], [row['id'] for row in answer['orders']]), ('decide', [card]))
            self.assertIn('already has an open order in Apostille Services', answer['message'])
            other = self.order_from_email(service=second, create_new=True, **one)
            self.assertEqual(other['state'], 'created')

            for service, made in ((first, card), (second, other['orders'][0]['id'])):       # each opens its own card
                answer = self.order_from_email(service=service, **one)
                self.assertEqual((answer['state'], answer['orders'][0]['id']), ('exists', made))
        self.assertEqual(len(self.cards()), 4)

    def test_fbi_while_the_apostille_order_is_not_made_yet(self):
        self.crm.fail[('POST', APOSTILLE)].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        self.assertEqual(self.order_from_email(comment='Two diplomas')['state'], 'running')
        answer = self.order_from_email(service='fbi', comment='FBI check')
        self.assertEqual((answer['state'], answer['message']), ('busy', email_orders.BUSY))

        engine.run_link(ServiceLink.objects.get(state='retry').pk)
        card = self.only_card()
        self.assertIn('Two diplomas', card['Client_Comments'])
        self.assertTrue(card['Name'].startswith('Apostille · '))
        answer = self.order_from_email(service='fbi', comment='FBI check')
        self.assertEqual((answer['state'], answer['orders'][0]['id']), ('decide', card['id']))

    def test_a_card_that_was_moved(self):
        first = self.order_from_email()['orders'][0]['id']
        for source, target in ((APOSTILLE, 'embassy'), ('Embassy_Legalization', 'translation')):    # moved twice
            with self.captureOnCommitCallbacks(execute=True):
                moves.start(source, self.only_card(source)['id'], target, caller='panel', actor={'initials': 'JD'})
            self.assertFalse(self.cards(source))

        answer = self.order_from_email()
        self.assertEqual((answer['state'], answer['after'], [row['id'] for row in answer['orders']]),
                         ('decide', first, [self.only_card('Translation_Services')['id']]))
        self.assertEqual(answer['message'],
                         'The Apostille order made from this email was moved to Translation Services.')
        self.assertFalse(self.cards())

        self.assertEqual(self.order_from_email(create_new=True, after=first)['state'], 'created')
        self.assertEqual(self.order_from_email(create_new=True, after=first)['state'], 'exists')
        self.assertEqual(len(self.cards()), 1)

    def test_an_order_deleted_as_a_duplicate_of_an_open_one(self):
        first = self.order_from_email()['orders'][0]['id']
        del self.crm.records[APOSTILLE][first]
        order = self.order()
        self.assertEqual(self.order_from_email()['after'], first)
        answer = self.order_from_email(create_new=True, after=first)    # yes to one more, but not to this open card
        self.assertEqual((answer['state'], [row['id'] for row in answer['orders']]), ('decide', [order['id']]))
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(self.order_from_email(create_new=True, after=answer['after'])['state'], 'created')
        self.assertEqual(len(self.cards()), 2)

    def test_one_more_that_was_left_does_not_hide_the_old_card(self):
        moved, deleted = {'message_id': 'msg-f:1'}, {'message_id': 'msg-f:2'}
        first = self.order_from_email(**moved)['orders'][0]['id']
        with self.captureOnCommitCallbacks(execute=True):
            moves.start(APOSTILLE, first, 'embassy', caller='panel', actor={'initials': 'JD'})
        second = self.order_from_email(**deleted)['orders'][0]['id']
        del self.crm.records[APOSTILLE][second]
        self.assertEqual(self.order_from_email(**deleted)['after'], second)
        order = self.order()
        for message, after in ((moved, first), (deleted, second)):
            answer = self.order_from_email(**message, create_new=True, after=after)
            self.assertEqual([row['id'] for row in answer['orders']], [order['id']])        # and she leaves it there

        self.crm.records[APOSTILLE][order['id']]['Status'] = 'Client Lost ❌ (silent or chose another provider)'
        for message, after, word in ((moved, first, 'was moved to Embassy'), (deleted, second, 'was deleted')):
            answer = self.order_from_email(**message)
            self.assertEqual((answer['state'], answer['after']), ('decide', after))
            self.assertIn(word, answer['message'])
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(self.order_from_email(**moved, create_new=True, after=first)['state'], 'created')
        self.assertEqual(self.order_from_email(**moved)['state'], 'exists')
        self.assertEqual(len(self.cards()), 2)

    def test_an_order_deleted_in_zoho(self):
        first = self.order_from_email()['orders'][0]['id']
        del self.crm.records[APOSTILLE][first]
        answer = self.order_from_email()
        self.assertEqual((answer['state'], answer['orders'], answer['after']), ('decide', [], first))
        self.assertIn('deleted in Zoho', answer['message'])
        self.assertEqual(self.order_from_email(create_new=True, after=first)['state'], 'created')
        self.assertEqual(len(self.cards()), 1)


class OpenOrderTests(OrderCase):
    def assertAsked(self, *ids: str, **changes) -> dict:
        before = {module: len(records) for module, records in self.crm.records.items() if module != 'Contacts'}
        answer = self.order_from_email(**changes)
        self.assertEqual((answer['state'], {row['id'] for row in answer['orders']}), ('decide', set(ids)))
        self.assertEqual({module: len(records) for module, records in self.crm.records.items()
                          if module != 'Contacts' and module in before}, before)
        return answer

    def test_the_manager_sees_the_open_order_first(self):
        order = self.order()
        answer = self.assertAsked(order['id'])
        self.assertEqual(answer['message'], 'This client already has an open order in Apostille Services. '
                                            'No new one was created. Is it the same request?')
        self.assertEqual((answer['orders'][0]['stage'], answer['orders'][0]['invoice_url']),
                         ('In Progress', url_of(APOSTILLE, order['id'], origin='gmail')))
        self.assertEqual(ServiceLink.objects.get().state, 'dismissed')      # nothing waits in the daily digest

        self.assertEqual(self.order_from_email(create_new=True)['state'], 'created')
        self.assertEqual(self.order_from_email(create_new=True)['state'], 'exists')
        self.assertEqual(len(self.cards()), 2)

    def test_an_order_of_another_email_or_an_old_one_counts(self):
        first = self.order_from_email()['orders'][0]['id']
        self.assertAsked(first, message_id='msg-f:2')
        self.crm.records[APOSTILLE][first]['Created_Time'] = '2025-01-10T10:00:00-05:00'
        self.assertAsked(first, message_id='msg-f:3')

    def test_an_order_with_the_same_phone_counts(self):
        call = self.order(Client_Email=None, Phone_Number='+12025550123', Status='Phone Call Received')
        self.assertAsked(call['id'], phone='202-555-0123')

    def test_an_order_of_the_contact_with_another_address_counts(self):
        contact = self.contact(Email='jane.home@clients.test')
        order = self.order(Client_Email='jane.home@clients.test', Client_Contact={'id': contact['id'], 'name': 'Jane'})
        self.assertAsked(order['id'], contact_id=contact['id'])

    def test_an_order_under_the_own_email_or_phone_of_the_contact_counts(self):
        contact = self.contact(Email='jane.home@clients.test', Phone='+12025550199')
        by_email = self.order(Client_Email='jane.home@clients.test')        # no contact on these cards
        self.assertAsked(by_email['id'], contact_id=contact['id'])
        by_phone = self.order(Client_Email=None, Phone_Number='+12025550199')
        self.assertAsked(by_email['id'], by_phone['id'], contact_id=contact['id'], phone='202-555-0123',
                         message_id='msg-f:2')

    def test_an_order_the_search_does_not_show_yet(self):
        first = self.order_from_email()['orders'][0]['id']
        real = type(self.crm)._search

        def lagging(crm, module, params):
            return FakeResponse(204) if module == APOSTILLE else real(crm, module, params)

        with patch.object(type(self.crm), '_search', lagging):
            self.assertAsked(first, message_id='msg-f:2')
            ServiceLink.objects.update(done_at=timezone.now() - timedelta(hours=2))
            self.assertEqual(self.order_from_email(message_id='msg-f:3')['state'], 'created')

    def test_an_order_of_another_email_that_is_not_made_yet(self):
        self.crm.fail[('POST', APOSTILLE)].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        self.assertEqual(self.order_from_email()['state'], 'running')
        answer = self.order_from_email(message_id='msg-f:2')
        self.assertEqual((answer['state'], answer['message']), ('busy', email_orders.BUSY))
        self.assertEqual(self.order_from_email(message_id='msg-f:2', service='translation')['state'], 'created')
        engine.run_link(ServiceLink.objects.get(state='retry').pk)
        self.assertAsked(self.only_card()['id'], message_id='msg-f:2')

    def test_a_retry_hours_away_blocks_nobody(self):
        first = self.order_from_email()['orders'][0]['id']
        self.crm.fail[('POST', APOSTILLE)].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        self.assertEqual(self.order_from_email(message_id='msg-f:2', create_new=True)['state'], 'running')
        self.assertEqual(self.order_from_email()['orders'][0]['id'], first)     # its own card is there already
        ServiceLink.objects.filter(state='retry').update(updated_at=timezone.now() - timedelta(minutes=5))
        self.assertAsked(first, message_id='msg-f:3')

    def test_create_anyway_is_for_one_click(self):
        order = self.order()
        self.assertAsked(order['id'])
        self.crm.fail[('POST', APOSTILLE)].append(FakeResponse(400, {'data': [
            {'code': 'INVALID_DATA', 'status': 'error', 'details': {'api_name': 'Client_Name'}}]}))
        self.order_from_email(create_new=True, status=409)
        self.assertAsked(order['id'])

    def test_a_web_quote_sees_the_card_as_one_made_by_hand(self):
        quote = saved_quote('svc_apostille', email=CLIENT)
        self.gaql_record(quote)
        self.order_from_email()
        answer = engine.handle(for_quote(quote), ['apostille'], mode='create', trigger='zoho_button', caller='zoho',
                               actor={})
        self.assertEqual(answer.body['results'][0]['status'], 'needs_decision')
        self.assertEqual(len(self.cards()), 1)

    def test_two_notary_services(self):
        card = self.order_from_email(service='mobile-notary')['orders'][0]['id']
        answer = self.assertAsked(card, service='ron')
        self.assertIn('an open order in Notary Services', answer['message'])

    def test_a_closed_order_does_not(self):
        self.order(Status='Client Lost ❌ (silent or chose another provider)')
        self.assertEqual(self.order_from_email()['state'], 'created')

    def test_an_fbi_client_with_an_fbi_order(self):
        deal = self.crm.add('Deals', Deal_Name='FBI order', Name1='Jane Doe', Email_1=CLIENT, Stage='Order Received')
        answer = self.assertAsked(deal['id'], service='fbi')
        self.assertEqual(answer['orders'][0]['module_label'], 'FBI Background Checks')
        self.assertEqual(self.order_from_email(service='apostille', message_id='msg-f:2')['state'], 'created')


class SlowZohoTests(OrderCase):
    def test_the_worker_finishes_what_the_click_could_not(self):
        self.crm.fail[('POST', APOSTILLE)].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        answer = self.order_from_email(phone='2025550123', comment='From the form')
        self.assertEqual((answer['state'], answer['orders']), ('running', []))

        self.assertEqual(engine.run_link(ServiceLink.objects.get(state='retry').pk), 'created')
        card = self.only_card()
        self.assertEqual((card['Client_Name'], card['Client_Email'], card['Phone_Number']),
                         ('Jane Doe', CLIENT, '+12025550123'))
        self.assertIn('From the form', card['Client_Comments'])
        self.assertEqual(self.order_from_email()['orders'][0]['id'], card['id'])

    def test_check_again_finishes_it_too(self):
        self.crm.fail[('POST', APOSTILLE)].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        self.assertEqual(self.order_from_email()['state'], 'running')
        self.assertEqual(self.order_from_email()['state'], 'created')
        self.assertEqual(len(self.cards()), 1)

    def refuse(self, module: str, field: str):
        self.crm.fail[('POST', module)].append(FakeResponse(400, {'data': [
            {'code': 'INVALID_DATA', 'status': 'error', 'details': {'api_name': field}}]}))

    def test_a_refusal_of_zoho_is_said(self):
        self.refuse(APOSTILLE, 'Client_Name')
        self.assertIn('Zoho said INVALID_DATA (Client_Name)', self.order_from_email(status=409)['message'])
        self.refuse(APOSTILLE, 'Phone_Number')
        self.assertEqual(self.order_from_email(status=400)['message'], email_orders.BAD_PHONE)
        self.assertEqual(self.order_from_email()['state'], 'created')       # after it is put right

    def test_a_contact_zoho_does_not_take(self):
        for field, status, detail in (('Phone', 400, 'bad_phone'), ('Last_Name', 409, 'zoho_refused')):
            self.refuse('Contacts', field)
            self.assertEqual(self.order_from_email(status=status)['detail'], detail)
        self.assertFalse(self.cards())

    def test_an_order_the_worker_could_not_make_is_on_the_open_card(self):
        order = self.order()
        self.crm.fail[('GET', APOSTILLE)].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        self.assertEqual(self.order_from_email(comment='Two diplomas')['state'], 'running')
        link = ServiceLink.objects.get()

        self.assertEqual(engine.run_link(link.pk), 'dismissed')      # not in the daily digest
        note, = self.crm.notes[(APOSTILLE, order['id'])]
        self.assertIn('A new request of this client came by email', note['Note_Content'])
        self.assertIn('Two diplomas', note['Note_Content'])
        self.assertEqual(self.order_from_email(check=True)['state'], 'decide')
        self.assertEqual(len(self.cards()), 1)

        with self.captureOnCommitCallbacks(execute=True):       # the request goes with the card to another pipeline
            moves.start(APOSTILLE, order['id'], 'embassy', caller='panel', actor={'initials': 'JD'})
        moved = self.only_card('Embassy_Legalization')
        self.assertTrue(any('Two diplomas' in row['Note_Content']
                            for row in self.crm.notes[('Embassy_Legalization', moved['id'])]))

    def test_ops_hear_of_it_when_the_note_fails_too(self):
        self.order()
        self.crm.fail[('GET', APOSTILLE)].append(FakeResponse(503, {'code': 'SERVICE_UNAVAILABLE'}))
        self.order_from_email()
        self.crm.fail[('POST', 'Notes')].append(FakeResponse(503, {}))
        with patch.object(email_orders, 'alert_ops') as alert:
            self.assertEqual(engine.run_link(ServiceLink.objects.get().pk), 'dismissed')
        self.assertEqual(alert.call_args.args[0], 'email_order_waiting')

    def test_a_changed_zoho_field(self):
        meta = schema.get_fields(APOSTILLE)
        broken = {**meta, 'Status': {**meta['Status'], 'pick_list_values': ['Other']}}
        with patch.object(schema, 'get_fields', side_effect=lambda module: broken if module == APOSTILLE else
                          cache.get(schema.CACHE_KEY.format(module=module))):
            answer = self.order_from_email(status=409)
        self.assertIn('so this order was not made', answer['message'])
        self.assertNotIn('Nothing was created', answer['message'])      # the contact is new
        self.assertEqual(ServiceLink.objects.get().state, 'failed')     # a click starts it again, not the reconciler
        self.assertEqual(self.order_from_email()['state'], 'created')

    def test_the_circuit_is_open(self):
        with patch.object(email_orders.zoho, 'circuit_is_open', return_value=True):
            self.assertEqual(self.assertRefused('zoho_unavailable', status=503)['message'], email_orders.ZOHO_DOWN)

    def test_zoho_is_down(self):
        self.crm.fail[('GET', 'Contacts')].append(FakeResponse(503, {}))
        self.assertRefused('zoho_down', status=503)


class RefusalTests(OrderCase):
    def test_our_own_and_no_reply_addresses(self):
        for email in ('office@dcmn.test', 'noreply@bank.test'):
            self.assertEqual(self.assertRefused('not_client', email=email)['message'], messages.NOT_CLIENT)

    def test_a_form_that_is_not_complete(self):
        self.assertRefused('needs_client', status=400, last_name=' ')
        self.assertRefused('needs_client', status=400, email='')
        self.assertEqual(self.assertRefused('bad_phone', status=400, phone='call me')['message'], messages.BAD_PHONE)
        self.assertRefused('bad_request', status=400, service='wedding')
        self.assertRefused('bad_request', status=400, message_id='')
        for changes, message in (({'phone': '202-555-0123 / 703-555-0199'}, messages.BAD_PHONE),
                                 ({'phone': '202-555-0123 (cell), 703-555-0199'}, messages.BAD_PHONE),
                                 ({'email': 'jane@clients'}, messages.BAD_EMAIL),
                                 ({'last_name': 'x' * 81}, messages.LONG_NAME)):
            self.assertEqual(self.order_from_email(status=400, **changes)['message'], message)
        self.assertIn('1500 characters', self.order_from_email(status=400, comment='x' * 1501)['message'])

    def test_a_long_comment_is_on_the_card_as_a_whole(self):
        self.order_from_email(comment='x' * 1499 + 'y')
        self.assertTrue(self.only_card()['Client_Comments'].endswith('xy'))

    @override_settings(CRM_ENGINE_TEST_ONLY=True)
    def test_test_mode(self):
        self.assertEqual(self.assertRefused('test_only')['message'], crm_messages.TEST_ONLY)
        contact = self.contact()
        self.assertRefused('test_only', contact_id=contact['id'])
        self.assertEqual(self.order_from_email(first_name='ZZ TEST', email='zz@clients.test')['state'], 'created')
        self.assertTrue(self.only_card()['Name'].startswith('ZZ TEST · Apostille'))

    def test_the_engine_is_off(self):
        for mode in ('off', 'dry_run'):
            with override_settings(CRM_ENGINE_MODE=mode):
                self.assertEqual(self.assertRefused('off')['message'], email_orders.OFF)
                self.assertFalse(self.context()['create_order']['allowed'])

    @override_settings(CRM_CREATE_LIMIT_GLOBAL_HOUR=0)
    def test_the_hourly_limit(self):
        contact = self.contact()
        self.assertEqual(self.assertRefused('rate_limited', status=429, contact_id=contact['id'])['message'],
                         email_orders.PAUSED)

    def test_invoices_that_are_off_do_not_stop_orders(self):
        with override_settings(INVOICES_ENABLED='off'):
            self.assertEqual(self.order_from_email()['state'], 'created')

    def test_a_crash_is_an_answer(self):
        with patch.object(engine, '_handle', side_effect=RuntimeError('boom')), self.assertLogs(level='ERROR'):
            self.assertEqual(self.order_from_email(status=500)['detail'], 'internal')
        self.assertEqual(EngineRequest.objects.get().state, 'failed')


@override_settings(**LIVE)
class ContextTests(GmailCase):
    def offered(self, **changes) -> dict:
        return self.context(**changes)['create_order']

    def test_the_sender_and_the_services(self):
        offered = self.offered()
        self.assertEqual((offered['allowed'], offered['email']), (True, CLIENT))
        self.assertEqual([row['key'] for row in offered['services']], list(email_orders.SERVICES))
        self.assertIn({'key': 'fbi', 'label': 'FBI (goes to Apostille)'}, offered['services'])

    def test_a_client_searched_by_hand_is_not_the_sender(self):
        contact = self.contact(Email='other@clients.test')
        self.assertEqual(self.offered(query='Other@clients.test')['email'], 'other@clients.test')
        self.assertEqual(self.offered(query=f'https://crm.zoho.com/crm/tab/Contacts/{contact["id"]}')['email'], '')
        self.assertEqual(self.offered(query='office@dcmn.test')['email'], '')
        self.assertEqual(self.offered(**{'from': MANAGER})['email'], '')


class AfterwardsTests(OrderCase):
    def test_one_note_on_the_card_and_none_on_the_contact(self):
        self.order_from_email()
        link = ServiceLink.objects.get()
        write_back(link.source_key)
        (place, notes), = [(key, value) for key, value in self.crm.notes.items() if value]
        self.assertEqual(place, (APOSTILLE, self.only_card()['id']))
        self.assertEqual(notes[0]['Note_Content'], 'Created from a customer email · Gmail')

    def test_the_client_is_forgotten_after_90_days(self):
        self.order_from_email(comment='Call after 5')
        ServiceLink.objects.update(updated_at=timezone.now() - PII_RETENTION * 2)
        purge_engine_pii()
        link = ServiceLink.objects.get()
        self.assertFalse({'client', 'comment_append'} & set(link.overrides))
        self.assertEqual(link.actor['email'], '')
        self.assertEqual(self.order_from_email()['state'], 'exists')

        self.order_from_email(message_id='msg-f:2', service='translation')
        ServiceLink.objects.filter(service_key='translation').update(
            state='moved', updated_at=timezone.now() - PII_RETENTION * 2)
        purge_engine_pii()
        self.assertNotIn('client', ServiceLink.objects.get(service_key='translation').overrides)

    def test_the_erase_command_forgets_the_client(self):
        self.order_from_email(comment='Call Jane')
        contact, = self.crm.records['Contacts'].values()
        track = Track.objects.get()
        self.assertEqual(track.data['email'], CLIENT)
        self.assertTrue(erase_zoho_record(contact['id']))
        self.assertFalse({'client', 'comment_append'} & set(ServiceLink.objects.get().overrides))
        track.refresh_from_db()
        self.assertEqual((track.data['name'], track.data['email']), ('', ''))

    def test_the_card_is_an_order_as_any_other(self):
        card = self.only_card() if self.order_from_email() else None
        self.assertTrue(card[KEY_FIELD].startswith('dcmn:gm:'))
        answer = engine.handle((APOSTILLE, card['id']), ['translation'], mode='create', trigger='zoho_button',
                               caller='zoho', actor={})
        self.assertEqual(answer.body['results'][0]['status'], 'created')

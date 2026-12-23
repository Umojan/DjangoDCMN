"""Moving a lead to another pipeline (crm/moves.py): one lead stays one card, and nothing of the old card is lost."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core import mail
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from billing.models import OrderAccount
from booking.models import Appointment
from crm import engine, messages, moves, schema, sources, zoho
from crm.api_views import source_lines
from crm.intake import start_intake
from crm.models import EngineRequest, ServiceLink
from crm.panel.tokens import make_panel_url
from crm.registry import REGISTRY
from crm.tasks.ops import digest_text
from crm.tasks import absorb_phone_lead, reconcile_service_links
from crm.testing import FakeResponse
from crm.tests.support import EngineTestCase, make_link, saved_quote
from crm.tests.test_intake_all import quote_with
from crm.tests.test_panel import PanelTestCase
from crm.zoho import KEY_FIELD, ZohoTransient
from orders.models import PhoneCallLead, Track
from orders.services.phone_lead_matcher import find_apostille_call_of_fbi_order, find_phone_lead_for_order
from orders.services.whatconverts import find_duplicate_phone_lead
from quotes.models import GAQL_MODULE

FINGERPRINT, APOSTILLE, DEALS = 'FINGERPRINT_SERVICES', 'Apostille_Services', 'Deals'
MANAGER = {'kind': 'zoho_user', 'initials': 'JD'}
ALL_MODULES = [GAQL_MODULE, APOSTILLE, 'Embassy_Legalization', 'Translation_Services', FINGERPRINT, 'Notary_Services',
               'I_9_Verification', DEALS, 'Triple_Seal_Apostilles']


@override_settings(CRM_SOURCES_ALLOWED=ALL_MODULES, QUOTE_SERVICE_BUCKETS=True)
class MoveCase(EngineTestCase):
    def quote_lead(self, *services, service='fingerprinting', **fields):
        """A web quote with its lead, as the intake left it, after a manager worked on the card."""
        quote = quote_with(*(services or (service,)))
        self.gaql_record(quote, GET_A_QUOTE_LEADS='Fingerprinting Services')
        with self.captureOnCommitCallbacks(execute=True):
            start_intake(quote.pk)
        link = ServiceLink.objects.get(quote=quote, service_key=service)
        self.crm.records[link.target_module][link.target_record_id].update(fields)
        return quote, link

    def fill(self, module: str, record_id: str) -> None:
        """What managers leave on a card: a Note, a file, a link, an open and a closed task."""
        self.crm.notes[(module, record_id)].append({
            'id': '71', 'Note_Title': 'Call', 'Note_Content': 'Needs an apostille for Italy',
            'Created_By': {'name': 'Jules'}, 'Created_Time': '2026-12-20T10:00:00-05:00'})
        self.crm.add_file(module, record_id, 'passport.pdf', b'%PDF passport')
        self.crm.add_file(module, record_id, 'folder', **{'$link_url': 'https://drive.example.com/1'})
        for closed in (False, True):
            self.crm.add('Tasks', Subject=f'Call back {closed}', closed=closed, What_Id={'id': record_id},
                         **{'$se_module': module})

    def move(self, module: str, record_id: str, target: str, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return moves.start(module, record_id, target, caller='panel', actor=MANAGER, **kwargs)

    def only(self, module: str) -> dict:
        (record,) = self.crm.records[module].values()
        return record

    def reconcile(self) -> str:
        """The beat, after the links have been idle long enough."""
        idle = (timezone.now() - timedelta(minutes=11)).isoformat()
        for link in ServiceLink.objects.filter(overrides__move__isnull=False):
            stored = dict(link.writeback or {})
            if 'beat' in stored.get('move', {}):
                stored['move'] = {**stored['move'], 'beat': idle}
            ServiceLink.objects.filter(pk=link.pk).update(
                writeback=stored, overrides={**link.overrides, 'move': {**link.overrides['move'], 'at': idle}})
        with self.captureOnCommitCallbacks(execute=True):
            return reconcile_service_links()

    def assertMoved(self, link: ServiceLink) -> None:
        self.assertEqual(moves.progress(link).get('state'), 'done')


class QuoteLeadTests(MoveCase):
    def test_everything_goes_along_and_one_card_is_left(self):
        quote, old = self.quote_lead(Client_Comment='Client called: wants an apostille too', Our_Comment='VIP')
        self.fill(FINGERPRINT, old.target_record_id)

        result = self.move(FINGERPRINT, old.target_record_id, 'apostille')

        self.assertTrue(result.body['ok'])
        self.assertEqual(self.crm.records[FINGERPRINT], {})
        self.assertEqual(self.crm.deleted, [(FINGERPRINT, old.target_record_id)])
        new = self.only(APOSTILLE)
        link = ServiceLink.objects.get(quote=quote, service_key='apostille')
        self.assertEqual((link.state, link.target_record_id, link.trigger), ('created', new['id'], 'move'))
        self.assertMoved(link)
        self.assertEqual(new['Client_Email'], quote.email)
        self.assertEqual(new['Client_Comments'], 'Client called: wants an apostille too')
        self.assertEqual(new['Our_Comment'], 'VIP')

        target = (APOSTILLE, new['id'])
        notes = {n['Note_Title']: n['Note_Content'] for n in self.crm.notes[target]}
        self.assertEqual(notes['Call'], 'Needs an apostille for Italy\n— Jules, 20 Dec 2026')
        (about,) = [text for title, text in notes.items() if 'moved from' in title]
        self.assertIn('Moved from Fingerprint Services by JD', about)
        self.assertEqual([(f['File_Name'], f['content']) for f in self.crm.files[target]],
                         [('passport.pdf', b'%PDF passport'), ('https://drive.example.com/1', b'')])
        self.assertEqual({t['What_Id']['id'] for t in self.crm.records['Tasks'].values()}, {new['id']})
        self.assertEqual({t['$se_module'] for t in self.crm.records['Tasks'].values()}, {APOSTILLE})

        old.refresh_from_db()
        self.assertEqual((old.state, old.overrides['moved_to']), ('moved', 'apostille'))
        gaql = self.crm.records[GAQL_MODULE][quote.zoho_record_id]
        self.assertEqual(gaql['GET_A_QUOTE_LEADS'], 'Apostille Service')
        self.assertIn('MOVED → Apostille Services', gaql['Quote_Lines_Text'])
        self.assertEqual((gaql['Service_Progress'], gaql['Lines_Pending']), ('All created', 0))
        self.assertEqual(mail.outbox, [])      # neither the client nor ops hears of a move that went well

    def test_the_intake_does_not_bring_the_old_lead_back(self):
        quote, old = self.quote_lead()
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        EngineRequest.objects.update(created_at=timezone.now() - timedelta(minutes=5))

        with self.captureOnCommitCallbacks(execute=True):
            start_intake(quote.pk)

        self.assertEqual(self.crm.records[FINGERPRINT], {})
        self.assertEqual(len(self.crm.records[APOSTILLE]), 1)

    def test_there_and_back_again(self):
        quote, old = self.quote_lead()
        self.move(FINGERPRINT, old.target_record_id, 'apostille')

        self.move(APOSTILLE, self.only(APOSTILLE)['id'], 'fingerprinting')

        self.assertEqual(self.crm.records[APOSTILLE], {})
        back = ServiceLink.objects.get(quote=quote, service_key='fingerprinting', seq=2)
        self.assertEqual((back.state, back.target_record_id), ('created', self.only(FINGERPRINT)['id']))
        self.assertMoved(back)
        self.assertEqual(self.crm.records[GAQL_MODULE][quote.zoho_record_id]['GET_A_QUOTE_LEADS'],
                         'Fingerprinting Services')

    def test_one_of_two_leads_goes_into_the_other(self):
        """The quote already has a lead in the target: the manager is asked, and the two become one."""
        quote, old = self.quote_lead('fingerprinting', 'mobile-notary')
        notary = ServiceLink.objects.get(quote=quote, service_key='mobile-notary')
        self.fill(FINGERPRINT, old.target_record_id)

        asked = self.move(FINGERPRINT, old.target_record_id, 'notary')
        self.assertEqual(asked['state'], 'needs_decision')
        self.assertEqual([c['id'] for c in asked['results'][0]['candidates']], [notary.target_record_id])
        self.assertEqual(self.crm.deleted, [])

        self.move(FINGERPRINT, old.target_record_id, 'notary', choice=notary.target_record_id)

        self.assertEqual(self.crm.records[FINGERPRINT], {})
        self.assertEqual(self.only('Notary_Services')['id'], notary.target_record_id)
        self.assertIn('Call', self.crm.note_titles('Notary_Services', notary.target_record_id))
        self.assertEqual(len(self.crm.files[('Notary_Services', notary.target_record_id)]), 2)

    def test_client_with_an_open_card_there(self):
        for choice in ('into', 'new'):
            with self.subTest(choice=choice):
                quote, old = self.quote_lead()
                card = self.crm.add(APOSTILLE, Name='By hand', Client_Email=quote.email,
                                    Created_Time=timezone.now().isoformat(),
                                    Status='Initial Contact Made - SEND BY GMAIL')

                asked = self.move(FINGERPRINT, old.target_record_id, 'apostille')
                self.assertEqual([c['id'] for c in asked['results'][0]['candidates']], [card['id']])
                self.assertFalse(ServiceLink.objects.filter(quote=quote, service_key='apostille').exists())

                self.move(FINGERPRINT, old.target_record_id, 'apostille',
                          choice=card['id'] if choice == 'into' else 'new')

                self.assertEqual(self.crm.records[FINGERPRINT], {})
                self.assertEqual(len(self.crm.records[APOSTILLE]), 1 if choice == 'into' else 2)
                link = ServiceLink.objects.get(quote=quote, service_key='apostille')
                self.assertEqual(link.target_record_id == card['id'], choice == 'into')
                self.assertMoved(link)
                self.crm.records[APOSTILLE].clear()

    def test_the_tracking_page_follows(self):
        quote, old = self.quote_lead(service='translation')
        old.refresh_from_db()
        track = Track.objects.get(tid=old.tracking_id)
        self.assertEqual(track.data['record_id'], old.target_record_id)

        self.move('Translation_Services', old.target_record_id, 'embassy')

        new = self.only('Embassy_Legalization')
        track.refresh_from_db()
        self.assertEqual((new['Tracking_ID'], track.data['record_id'], track.data['zoho_module']),
                         (track.tid, new['id'], 'Embassy_Legalization'))
        self.assertEqual(Track.objects.count(), 1)

    def test_a_confirmed_client_goes_to_the_fbi_pipeline(self):
        quote, _ = self.quote_lead('fbi', service='apostille')
        lead = self.only(APOSTILLE)

        self.move(APOSTILLE, lead['id'], 'fbi')

        self.assertEqual(self.crm.records[APOSTILLE], {})
        self.assertEqual(self.only(DEALS)['Stage'], 'Order Received')


class OneMoveAtATimeTests(MoveCase):
    """Two cards of one lead exist while it is copied: neither may enter another move (review findings 1, 2, 17)."""

    def half_moved(self, *services, target='apostille', choice='', **kwargs):
        quote, old = self.quote_lead(*services, **kwargs)
        self.fill(FINGERPRINT, old.target_record_id)
        self.crm.fail[('PUT', 'Tasks')] += [FakeResponse(503, {'code': 'INTERNAL_ERROR'})] * 40
        self.move(FINGERPRINT, old.target_record_id, target, choice=choice)
        self.crm.fail.clear()
        return quote, old

    def assertBusy(self, *args, **kwargs):
        with self.assertRaises(moves.Refused) as caught:
            self.move(*args, **kwargs)
        self.assertEqual(caught.exception.code, 'busy')

    def test_the_new_card_waits_until_it_is_complete(self):
        self.half_moved()
        new = self.only(APOSTILLE)

        self.assertBusy(APOSTILLE, new['id'], 'embassy')
        self.assertEqual(self.crm.deleted, [])

        self.reconcile()
        self.assertEqual(self.crm.records[FINGERPRINT], {})
        self.move(APOSTILLE, new['id'], 'embassy')
        last = self.only('Embassy_Legalization')
        self.assertEqual(self.crm.records[APOSTILLE], {})
        self.assertEqual(len(self.crm.files[('Embassy_Legalization', last['id'])]), 2)

    def test_a_second_lead_into_the_same_card_waits(self):
        quote = quote_with('fingerprinting', 'mobile-notary', 'translation')
        self.gaql_record(quote)
        with self.captureOnCommitCallbacks(execute=True):
            start_intake(quote.pk)
        ids = dict(ServiceLink.objects.filter(quote=quote).values_list('service_key', 'target_record_id'))
        self.fill(FINGERPRINT, ids['fingerprinting'])
        self.crm.fail[('PUT', 'Tasks')] += [FakeResponse(503, {'code': 'INTERNAL_ERROR'})] * 40
        self.move(FINGERPRINT, ids['fingerprinting'], 'notary', choice=ids['mobile-notary'])
        self.crm.fail.clear()

        self.assertBusy('Translation_Services', ids['translation'], 'notary', choice=ids['mobile-notary'])

        self.reconcile()
        self.move('Translation_Services', ids['translation'], 'notary', choice=ids['mobile-notary'])
        self.assertEqual((self.crm.records[FINGERPRINT], self.crm.records['Translation_Services']), ({}, {}))
        titles = self.crm.note_titles('Notary_Services', ids['mobile-notary'])
        self.assertEqual(len([t for t in titles if 'moved from' in t]), 2)

    def test_many_finished_moves_do_not_hide_an_open_one(self):
        quote, _ = self.half_moved()
        old = timezone.now() - timedelta(days=1)
        for number in range(105):
            ServiceLink.objects.create(
                source_kind='zoho', source_key=f'rel:fpr:{number}', source_module=FINGERPRINT, service_key='apostille',
                source_record_id=str(number), seq=1, external_key=f'k{number}', state='created',
                target_module=APOSTILLE, target_record_id=f'9{number}',
                overrides={'move': {'module': FINGERPRINT, 'id': str(number), 'label': 'x'}},
                writeback={'move': {'state': 'done'}})
        ServiceLink.objects.filter(external_key__startswith='k').update(updated_at=old)
        self.reconcile()
        self.assertEqual(self.crm.records[FINGERPRINT], {})


class NothingLostTests(MoveCase):
    def note(self, module: str, record_id: str) -> str:
        return '\n'.join(n['Note_Content'] for n in self.crm.notes[(module, record_id)] if 'moved from' in n['Note_Title'])

    def test_yes_and_small_numbers_are_listed(self):
        quote, old = self.quote_lead(Translation_Needed='YES', Apostille_Needed='YES', Number_of_Cards=2)
        create = self.crm._create
        self.crm._create = lambda module, data: create(module, {
            **data, '$editable': True, **({'Number_of_copies': '2'} if module == APOSTILLE else {})})

        self.move(FINGERPRINT, old.target_record_id, 'apostille')

        note = self.note(APOSTILLE, self.only(APOSTILLE)['id'])
        for row in ('Translation Needed: YES', 'Apostille Needed: YES', 'Number of Cards: 2'):
            self.assertIn(row, note)
        self.assertNotIn(quote.email, note)       # it is on the card, in a field with another name

    def test_the_note_of_an_earlier_move_goes_along(self):
        quote, old = self.quote_lead(Number_of_Cards=7)
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.move(APOSTILLE, self.only(APOSTILLE)['id'], 'embassy')

        last = self.only('Embassy_Legalization')['id']
        self.assertIn('Number of Cards: 7', self.note('Embassy_Legalization', last))

    def test_what_is_added_during_the_copy_is_copied_too(self):
        quote, old = self.quote_lead(Client_Comment='first')
        card = (FINGERPRINT, old.target_record_id)
        self.fill(*card)
        attach = zoho.attach_file

        def attach_and_edit(*args, **kwargs):
            if not any(n['Note_Title'] == 'Paid' for n in self.crm.notes[card]):
                self.crm.notes[card].append({'id': '72', 'Note_Title': 'Paid', 'Note_Content': 'client paid cash'})
                self.crm.records[FINGERPRINT][card[1]]['Client_Comment'] = 'second'
                self.crm.add('Tasks', Subject='New', What_Id={'id': card[1]}, **{'$se_module': FINGERPRINT})
            return attach(*args, **kwargs)

        with patch('crm.moves.zoho.attach_file', side_effect=attach_and_edit):
            self.move(FINGERPRINT, card[1], 'apostille')

        new = (APOSTILLE, self.only(APOSTILLE)['id'])
        self.assertEqual(self.crm.records[FINGERPRINT], {})
        self.assertIn('Paid', self.crm.note_titles(*new))
        self.assertIn('Client Comment: second', self.note(*new))
        self.assertEqual({t['What_Id']['id'] for t in self.crm.records['Tasks'].values()}, {new[1]})
        self.assertEqual(len(self.crm.files[new]), 2)

    def test_an_invoice_made_during_the_copy_keeps_the_card(self):
        quote, old = self.quote_lead()
        self.fill(FINGERPRINT, old.target_record_id)
        attach = zoho.attach_file

        def attach_and_invoice(*args, **kwargs):
            OrderAccount.objects.get_or_create(module=FINGERPRINT, record_id=old.target_record_id, status='Sent')
            return attach(*args, **kwargs)

        with patch('crm.moves.zoho.attach_file', side_effect=attach_and_invoice):
            self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.assertEqual((self.crm.deleted, len(mail.outbox)), ([], 1))

    def test_a_failed_delete_is_repeated_with_the_later_edits(self):
        quote, old = self.quote_lead()
        self.crm.fail[('DELETE', FINGERPRINT)] += [FakeResponse(503, {'code': 'INTERNAL_ERROR'})] * 40
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.crm.records[FINGERPRINT][old.target_record_id]['Client_Comment'] = 'edited while it waited'
        self.crm.fail.clear()

        self.reconcile()

        self.assertEqual(self.crm.records[FINGERPRINT], {})
        self.assertIn('edited while it waited', self.note(APOSTILLE, self.only(APOSTILLE)['id']))

    def test_the_old_card_deleted_by_hand_before_the_copy(self):
        quote, old = self.quote_lead()
        self.fill(FINGERPRINT, old.target_record_id)
        self.crm.fail[('PUT', 'Tasks')] += [FakeResponse(503, {'code': 'INTERNAL_ERROR'})] * 40
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.crm.fail.clear()
        self.crm.records[FINGERPRINT].clear()

        self.reconcile()

        (alert,) = mail.outbox
        self.assertIn('Recycle Bin', alert.body)
        link = ServiceLink.objects.get(quote=quote, service_key='apostille')
        self.assertIn('somebody deleted the Fingerprint Services card',
                      messages.message_for([engine.link_result(link)], mode='create', ref='ENG-1', ref_label=''))

    def test_the_alert_is_repeated_until_it_is_sent(self):
        quote, old = self.quote_lead()
        self.crm.add_file(FINGERPRINT, old.target_record_id, 'scan.zip', b'x', Size=str(moves.MAX_FILE_BYTES + 1))
        with patch('crm.moves.alert_ops', return_value=False):
            self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.assertEqual(mail.outbox, [])

        self.reconcile()
        self.reconcile()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('file_too_big', digest_text(timezone.now().date()))

    def test_a_refused_quote_column_is_not_a_failed_move(self):
        quote, old = self.quote_lead()
        real = zoho.update

        def update(module, record_id, fields, **kwargs):
            if 'GET_A_QUOTE_LEADS' in fields:
                raise zoho.ZohoPermanent('no', code='INVALID_DATA')
            return real(module, record_id, fields, **kwargs)

        with patch('crm.moves.zoho.update', side_effect=update):
            self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.assertMoved(ServiceLink.objects.get(quote=quote, service_key='apostille'))
        self.assertEqual(mail.outbox, [])


class IntoACardTests(MoveCase):
    def test_the_card_keeps_what_it_says_and_gets_the_tracking_page(self):
        quote, old = self.quote_lead(service='translation')
        old.refresh_from_db()
        card = self.crm.add('Embassy_Legalization', Name='By hand', Client_Name='ZZ TEST Kept', Email=quote.email,
                            Client_Comment='their own words', Status='In progress',
                            Quote_Request={'id': '555'}, Created_From='https://example.com/own',
                            Created_Time=timezone.now().isoformat())

        self.move('Translation_Services', old.target_record_id, 'embassy', choice=card['id'])

        now = self.only('Embassy_Legalization')
        self.assertEqual((now['Client_Name'], now['Client_Comment'], now['Status'], now['Quote_Request'],
                          now['Created_From']),
                         ('ZZ TEST Kept', 'their own words', 'In progress', {'id': '555'}, 'https://example.com/own'))
        track = Track.objects.get(tid=old.tracking_id)
        self.assertEqual((now['Tracking_ID'], track.data['record_id'], track.service),
                         (track.tid, card['id'], 'embassy_legalization'))

    def test_a_paid_order_and_a_card_of_another_quote_are_offered(self):
        quote, _ = self.quote_lead('fbi', service='apostille')
        deal = self.crm.add(DEALS, Deal_Name='FBI order', Name1='ZZ', Email_1=quote.email, Stage='Order Received',
                            Created_Time=timezone.now().isoformat(), **{KEY_FIELD: 'dcmn:fbi:12'})
        lead = self.only(APOSTILLE)
        asked = self.move(APOSTILLE, lead['id'], 'fbi')
        self.assertEqual([c['id'] for c in asked['results'][0]['candidates']], [deal['id']])

        self.move(APOSTILLE, lead['id'], 'fbi', choice=deal['id'])
        self.assertEqual((self.only(DEALS)[KEY_FIELD], self.crm.records[APOSTILLE]), ('dcmn:fbi:12', {}))

        first, _ = self.quote_lead('apostille', service='apostille', Client_Email='two@example.com')
        second, prints = self.quote_lead(Email='two@example.com')
        asked = self.move(FINGERPRINT, prints.target_record_id, 'apostille')
        self.assertEqual([c['id'] for c in asked['results'][0]['candidates']], [self.only(APOSTILLE)['id']])


class AfterTheMoveTests(MoveCase):
    def click(self, src, service: str, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return engine.handle(src, [service], mode='create', trigger='zoho_button', caller='zoho', actor=MANAGER,
                                 **kwargs)

    def test_the_services_a_moved_lead_carried_stay_with_it(self):
        quote, _ = self.quote_lead('apostille', 'translation', 'fingerprinting', service='apostille')
        self.move(APOSTILLE, self.only(APOSTILLE)['id'], 'embassy')
        EngineRequest.objects.update(created_at=timezone.now() - timedelta(minutes=5))

        gaql = self.crm.records[GAQL_MODULE][quote.zoho_record_id]
        self.assertEqual((gaql['Service_Progress'], gaql['Lines_Pending']), ('All created', 0))
        self.assertIn('WITH THE EMBASSY LEGALIZATION LEAD', gaql['Quote_Lines_Text'])
        with self.captureOnCommitCallbacks(execute=True):
            start_intake(quote.pk)
            engine.handle(sources.for_quote(quote), ['*'], mode='create', trigger='create_all', caller='zoho',
                          actor=MANAGER)
        self.assertEqual((self.crm.records['Translation_Services'], self.crm.records[FINGERPRINT]), ({}, {}))

    def test_services_made_from_the_old_card_are_known_on_the_new_one(self):
        card = self.crm.add(APOSTILLE, Name='By hand', Client_Name='ZZ TEST Hand', Client_Email='hand@example.com',
                            Status='In progress')
        self.click(sources.resolve(APOSTILLE, card['id']), 'translation')
        self.assertEqual(len(self.crm.records['Translation_Services']), 1)

        self.move(APOSTILLE, card['id'], 'embassy')
        new = self.only('Embassy_Legalization')
        again = self.click(sources.resolve('Embassy_Legalization', new['id']), 'translation')

        self.assertEqual(again.body['results'][0]['status'], 'exists')
        self.assertEqual(len(self.crm.records['Translation_Services']), 1)

    def test_a_later_click_does_not_report_or_repeat_the_move(self):
        quote, old = self.quote_lead()
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        said = self.click(sources.for_quote(quote), 'apostille').body['message']
        self.assertIn('already exists', said)
        self.assertNotIn('Moved', said)

    def test_a_failed_move_leaves_nothing_behind(self):
        quote, old = self.quote_lead()
        self.crm.fail[('POST', 'Embassy_Legalization')].append(FakeResponse(400, {'data': [
            {'code': 'INVALID_DATA', 'status': 'error', 'details': {'api_name': 'Status'}}]}))
        self.move(FINGERPRINT, old.target_record_id, 'embassy')
        failed = ServiceLink.objects.get(quote=quote, service_key='embassy')
        self.assertEqual(failed.state, 'failed')

        self.click(sources.for_quote(quote), 'embassy')          # the plain button: a card of its own, no move
        self.assertEqual((len(self.crm.records['Embassy_Legalization']), self.crm.deleted), (1, []))

    def test_a_failed_move_is_replaced_by_the_next_one(self):
        quote, old = self.quote_lead()
        self.crm.fail[('POST', 'Embassy_Legalization')].append(FakeResponse(400, {'data': [
            {'code': 'INVALID_DATA', 'status': 'error', 'details': {'api_name': 'Status'}}]}))
        self.move(FINGERPRINT, old.target_record_id, 'embassy')
        self.move(FINGERPRINT, old.target_record_id, 'apostille')

        self.assertEqual(ServiceLink.objects.get(quote=quote, service_key='embassy').state, 'dismissed')
        self.click(sources.for_quote(quote), 'embassy')
        self.assertEqual(len(self.crm.records['Embassy_Legalization']), 1)

    def test_an_undecided_link_is_used_not_left_open(self):
        quote, old = self.quote_lead()
        waiting = make_link(quote, 'apostille', state='needs_decision', candidates=[{'id': '1', 'url': 'u'}])
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        waiting.refresh_from_db()
        self.assertEqual((waiting.state, waiting.candidates), ('created', []))
        self.assertEqual(ServiceLink.objects.filter(quote=quote, service_key='apostille').count(), 1)

    def test_a_stuck_move_can_be_repeated(self):
        quote, old = self.quote_lead()
        big = self.crm.add_file(FINGERPRINT, old.target_record_id, 'scan.zip', b'x', Size=str(moves.MAX_FILE_BYTES + 1))
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.crm.files[(FINGERPRINT, old.target_record_id)].remove(big)

        result = self.move(FINGERPRINT, old.target_record_id, 'apostille', choice=self.only(APOSTILLE)['id'])

        self.assertEqual(result.body['results'][0]['status'], 'queued')
        self.assertEqual((self.crm.records[FINGERPRINT], len(self.crm.records[APOSTILLE])), ({}, 1))
        self.assertMoved(ServiceLink.objects.get(quote=quote, service_key='apostille'))

    def test_the_tracking_page_follows_a_repeated_move(self):
        quote, old = self.quote_lead(service='translation')
        old.refresh_from_db()
        lead = ('Translation_Services', old.target_record_id)
        big = self.crm.add_file(*lead, 'scan.zip', b'x', Size=str(moves.MAX_FILE_BYTES + 1))
        self.move(*lead, 'embassy')
        self.crm.files[lead].remove(big)

        self.move(*lead, 'embassy', choice=self.only('Embassy_Legalization')['id'])

        track = Track.objects.get(tid=old.tracking_id)
        self.assertEqual((track.service, track.data['zoho_module'], track.data['record_id']),
                         ('embassy_legalization', 'Embassy_Legalization', self.only('Embassy_Legalization')['id']))

    def test_two_cards_of_one_pipeline_have_different_names(self):
        quote, old = self.quote_lead('mobile-notary', service='mobile-notary')
        self.click(sources.for_quote(quote), 'ron')
        labels = [lead.label for lead in moves.movable(sources.for_quote(quote))]
        self.assertEqual(len(set(labels)), 2)
        self.assertTrue(all(label.startswith('Notary Services · ') for label in labels), labels)

    def test_the_link_of_a_classic_quote_opens_the_new_card(self):
        record = self.crm.add(GAQL_MODULE, Client_Name='ZZ TEST Classic', Client_Email='c@example.com',
                              GET_A_QUOTE_LEADS='Apostille Service')
        self.click(sources.resolve(GAQL_MODULE, record['id']), 'apostille')
        self.move(APOSTILLE, self.only(APOSTILLE)['id'], 'embassy')
        (line,) = [l for l in source_lines(sources.resolve(GAQL_MODULE, record['id'])) if l['service'] == 'apostille']
        self.assertEqual((line['state'], line['target_url']),
                         ('moved', REGISTRY['embassy'].url(self.only('Embassy_Legalization')['id'])))


DOWN = FakeResponse(503, {'code': 'INTERNAL_ERROR'})
REFUSED = FakeResponse(400, {'data': [{'code': 'INVALID_DATA', 'status': 'error', 'details': {'api_name': 'Status'}}]})


class WaitingMoveTests(MoveCase):
    """What people do while Zoho keeps a move waiting, or after it refused one (second review, 2026-12-22)."""

    def click(self, quote, *services, caller='zoho', **options):
        with self.captureOnCommitCallbacks(execute=True):
            return engine.handle(sources.for_quote(quote), list(services), mode='create', trigger='zoho_button',
                                 caller=caller, actor=MANAGER, options=options)

    def try_to_embassy(self, answer, **kwargs):
        """The lead's move to Embassy whose create got this answer from Zoho."""
        quote, old = self.quote_lead(**kwargs)
        self.crm.fail[('POST', 'Embassy_Legalization')] += [answer]
        self.move(old.target_module, old.target_record_id, 'embassy')
        self.crm.fail.clear()
        return quote, old, ServiceLink.objects.get(quote=quote, service_key='embassy')

    def run_again(self, link):
        ServiceLink.objects.filter(pk=link.pk).update(next_attempt_at=timezone.now())
        with self.captureOnCommitCallbacks(execute=True):
            state = engine.run_link(link.pk)
        link.refresh_from_db()
        return state

    def test_a_card_linked_by_hand_after_a_refused_move_starts_no_move(self):
        quote, old, link = self.try_to_embassy(REFUSED)
        card = self.crm.add('Embassy_Legalization', Name='By hand')

        said = self.click(quote, 'embassy', caller='staff', link_existing=card['id']).body

        self.assertNotIn('Moved', said['message'])
        self.assertIn('moves=0', self.reconcile())
        self.assertEqual(self.crm.deleted, [])
        link.refresh_from_db()
        self.assertEqual((link.state, link.target_record_id, link.overrides), ('adopted', card['id'], {}))
        self.move(FINGERPRINT, old.target_record_id, 'apostille')           # the lead is free
        self.assertEqual(self.crm.records[FINGERPRINT], {})

    def test_a_card_linked_by_hand_after_a_finished_move(self):
        quote, old = self.quote_lead()
        self.move(FINGERPRINT, old.target_record_id, 'embassy')
        card = self.crm.add('Embassy_Legalization', Name='By hand')
        said = self.click(quote, 'embassy', caller='staff', link_existing=card['id']).body
        self.assertIn('Linked it to', said['message'])

    def test_a_create_click_does_not_replace_a_waiting_move(self):
        for service in ('embassy', '*'):
            with self.subTest(service=service):
                quote, old, link = self.try_to_embassy(DOWN, Client_Comment='edited by hand')
                self.assertEqual(link.state, 'retry')

                self.click(quote, service)
                self.click(quote, 'embassy', caller='staff', link_existing=old.target_record_id)
                self.assertEqual(self.crm.records['Embassy_Legalization'], {})

                self.assertEqual(self.run_again(link), 'created')
                self.assertMoved(link)
                self.assertEqual(self.only('Embassy_Legalization')['Client_Comment'], 'edited by hand')
                self.assertEqual(self.crm.records[FINGERPRINT], {})
                self.crm.records['Embassy_Legalization'].clear()

    def test_a_create_click_on_the_card_that_is_leaving(self):
        """The card's own buttons have the card as their source, not the quote whose link waits."""
        quote, old, link = self.try_to_embassy(DOWN, Client_Name={'name': 'ZZ TEST Hand', 'id': '900'})
        with self.captureOnCommitCallbacks(execute=True):
            result = engine.handle(sources.resolve(FINGERPRINT, old.target_record_id), ['embassy'], mode='create',
                                   trigger='zoho_button', caller='zoho', actor=MANAGER)
        self.assertEqual((result.http_status, result.body['message']), (409, messages.LEAVING))
        self.run_again(link)
        self.assertEqual((len(self.crm.records['Embassy_Legalization']), self.crm.records[FINGERPRINT]), (1, {}))

    def test_a_refused_move_changes_nothing_on_the_quote(self):
        cases = {('fingerprinting', 'translation'): ('fingerprinting', 'embassy'),
                 ('apostille', 'translation'): ('apostille', 'translation'),
                 ('embassy', 'apostille'): ('embassy', 'apostille')}
        for services, (lead, target) in cases.items():
            with self.subTest(services=services):
                quote, old = self.quote_lead(*services, service=lead)
                before = {module: len(cards) for module, cards in self.crm.records.items() if cards}
                self.crm.fail[('POST', REGISTRY[target].module)] += [REFUSED]
                self.move(old.target_module, old.target_record_id, target)

                gaql = self.crm.records[GAQL_MODULE][quote.zoho_record_id]
                self.assertEqual((gaql['Service_Progress'], gaql['Lines_Pending']), ('All created', 0))
                self.assertNotIn('FAILED', gaql['Quote_Lines_Text'])
                self.click(quote, '*')
                EngineRequest.objects.update(created_at=timezone.now() - timedelta(minutes=5))
                with self.captureOnCommitCallbacks(execute=True):
                    start_intake(quote.pk)
                self.assertEqual({module: len(cards) for module, cards in self.crm.records.items() if cards}, before)

    def test_a_refused_move_back(self):
        quote, old = self.quote_lead()
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.crm.fail[('POST', FINGERPRINT)] += [REFUSED]
        self.move(APOSTILLE, self.only(APOSTILLE)['id'], 'fingerprinting')
        gaql = self.crm.records[GAQL_MODULE][quote.zoho_record_id]
        self.assertEqual((gaql['Service_Progress'], gaql['Lines_Pending']), ('All created', 0))
        self.click(quote, '*')
        self.assertEqual((self.crm.records[FINGERPRINT], len(self.crm.records[APOSTILLE])), ({}, 1))

    def test_a_lead_closed_while_its_move_waited_stays_closed(self):
        quote, old, link = self.try_to_embassy(DOWN)
        card = self.crm.records[FINGERPRINT][old.target_record_id]
        card[moves.STAGE_FIELDS[FINGERPRINT]] = 'Completed'

        self.assertEqual(self.run_again(link), 'failed')

        self.assertEqual((self.crm.records['Embassy_Legalization'], self.crm.deleted), ({}, []))
        said = messages.message_for([engine.link_result(link)], mode='create', ref='ENG-1')
        self.assertIn('was not moved: somebody closed it meanwhile', said)

    def test_a_lead_closed_after_it_was_copied_is_kept(self):
        quote, old = self.quote_lead()
        self.crm.fail[('DELETE', FINGERPRINT)] += [DOWN] * 40
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.crm.records[FINGERPRINT][old.target_record_id][moves.STAGE_FIELDS[FINGERPRINT]] = 'Client Lost'
        self.crm.fail.clear()

        self.reconcile()

        self.assertEqual((self.crm.deleted, len(mail.outbox)), ([], 1))
        self.assertIn('closed the old card meanwhile', mail.outbox[0].body)

    def test_a_lead_that_got_an_appointment_meanwhile_is_kept(self):
        quote, old = self.quote_lead()
        self.crm.fail[('DELETE', FINGERPRINT)] += [DOWN] * 40
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        account = OrderAccount.objects.create(module=FINGERPRINT, record_id=old.target_record_id)
        Appointment.objects.create(environment='fake', stage='booked', square_status='ACCEPTED', kind='office',
                                   account=account, start_at=timezone.now() + timedelta(days=2), minutes=60)
        self.crm.fail.clear()

        self.reconcile()

        self.assertEqual((self.crm.deleted, len(mail.outbox)), ([], 1))
        self.assertIn('an appointment was booked on the old card meanwhile', mail.outbox[0].body)

    def test_a_stage_changed_after_the_copy_is_in_the_note(self):
        quote, old = self.quote_lead()
        self.crm.fail[('DELETE', FINGERPRINT)] += [DOWN] * 40
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.crm.records[FINGERPRINT][old.target_record_id][moves.STAGE_FIELDS[FINGERPRINT]] = 'Waiting for the client'
        self.crm.fail.clear()
        self.reconcile()
        new = (APOSTILLE, self.only(APOSTILLE)['id'])
        self.assertEqual(self.crm.records[FINGERPRINT], {})
        self.assertIn('Waiting for the client', self.crm.notes[new][-1]['Note_Content'])

    def test_a_move_blocked_by_a_changed_zoho_never_runs_by_itself(self):
        quote, old = self.quote_lead()
        blocked = schema.GuardResult(payload={}, dropped=[], blocked=['Status'])
        with patch('crm.engine.schema.guard', return_value=blocked):
            said = self.move(FINGERPRINT, old.target_record_id, 'embassy')
        link = ServiceLink.objects.select_related('request').get(quote=quote, service_key='embassy')
        self.assertEqual((link.state, link.last_error_code), ('failed', 'schema_drift'))
        self.assertIn('It is still where it was', link.request.result['message'])
        self.assertEqual(said.http_status, 202)

        self.crm.add('Embassy_Legalization', Name='By hand', Email=quote.email)
        self.assertIn('rearmed=0', self.reconcile())
        self.assertEqual((len(self.crm.records['Embassy_Legalization']), self.crm.deleted), (1, []))

    def test_a_failing_write_back_does_not_hide_an_interrupted_move(self):
        quote, old = self.quote_lead()
        self.fill(FINGERPRINT, old.target_record_id)
        self.crm.fail[('PUT', 'Tasks')] += [DOWN] * 40
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.crm.fail.clear()
        for link in ServiceLink.objects.filter(quote=quote):
            stored = {**(link.writeback or {}), 'source_lines': {'state': 'failed'}}
            if 'move' in stored:
                stored['move'] = {**stored['move'], 'beat': (timezone.now() - timedelta(minutes=11)).isoformat()}
            ServiceLink.objects.filter(pk=link.pk).update(writeback=stored, updated_at=timezone.now())  # just touched

        with self.captureOnCommitCallbacks(execute=True):
            self.assertIn('moves=1', reconcile_service_links())
        self.assertEqual(self.crm.records[FINGERPRINT], {})

    def test_an_error_of_our_own_ends_with_an_alert_too(self):
        quote, old = self.quote_lead()
        with patch('crm.engine._schedule_move'):
            self.move(FINGERPRINT, old.target_record_id, 'apostille')
        link = ServiceLink.objects.get(quote=quote, service_key='apostille')
        with patch('crm.moves._copy_notes', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                moves.finish(link.pk)
            with patch('crm.moves.GIVE_UP_AFTER', timedelta(0)):
                self.assertEqual(moves.finish(link.pk), 'stuck')
        self.assertEqual((self.crm.deleted, len(mail.outbox)), ([], 1))

    def test_a_refused_move_gives_the_tracking_page_back(self):
        quote, old, link = self.try_to_embassy(REFUSED, service='translation')
        old.refresh_from_db()
        track = Track.objects.get(tid=old.tracking_id)
        self.assertEqual((link.state, link.tracking_id), ('failed', ''))

        self.click(quote, 'embassy')            # a card of its own gets a page of its own

        new = self.only('Embassy_Legalization')
        self.assertNotIn(new['Tracking_ID'], ('', track.tid))
        track.refresh_from_db()
        self.assertEqual((track.data['record_id'], track.service), (old.target_record_id, 'translation'))
        self.assertEqual(Track.objects.get(tid=new['Tracking_ID']).data['record_id'], new['id'])


class CarriedValuesTests(MoveCase):
    """What a card holds and a module next door shows another way (second review, 2026-12-22)."""

    def note(self, module: str, record_id: str) -> str:
        return '\n'.join(n['Note_Content'] for n in self.crm.notes[(module, record_id)] if 'moved from' in n['Note_Title'])

    def by_hand(self, module: str, **fields) -> dict:
        return self.crm.add(module, **{'Name': 'By hand', 'Client_Name': 'ZZ TEST Hand',
                                       moves.STAGE_FIELDS[module]: 'In progress', **fields})

    def test_a_manager_answer_wins_over_the_quote(self):
        quote, _ = self.quote_lead('apostille', 'translation', service='apostille',
                                   Translation_Required='No - Translation')
        self.move(APOSTILLE, self.only(APOSTILLE)['id'], 'embassy')
        self.assertEqual(self.only('Embassy_Legalization')['Translation_Required'], 'No - Translation')

        card = self.by_hand(APOSTILLE, Translation_Required='No - Translation', Translation_Source_Language='Spanish')
        self.move(APOSTILLE, card['id'], 'fbi')
        self.assertEqual(self.only(DEALS)['Translation_Required'], 'No - Translation')

    def test_opt_out_tags_numbers_and_checklists(self):
        card = self.by_hand(APOSTILLE, Client_Email='hand@example.com', Email_Opt_Out=True,
                            Tag=[{'name': 'VIP', 'id': '5'}])
        self.crm.lists[(APOSTILLE, card['id'], 'CheckLists')] = [{'id': '8', 'Name': 'Call the embassy', 'Done': True}]
        self.crm.lists[(APOSTILLE, card['id'], 'messages__s')] = [{'id': '9', 'Content': 'See you at 5', '$x': 1}]
        self.move(APOSTILLE, card['id'], 'embassy')
        new = self.only('Embassy_Legalization')
        self.assertIs(new['Email_Opt_Out'], True)
        note = self.note('Embassy_Legalization', new['id'])
        for row in ('Tags: VIP', 'Checklist: Name: Call the embassy · Done: Yes', 'Message: Content: See you at 5'):
            self.assertIn(row, note)

        self.crm.records[APOSTILLE].clear()
        deal = self.crm.add(DEALS, Deal_Name='By hand', Name1='ZZ TEST Deal', Stage='In progress', Order_ID='5021',
                            Closing_Date='2026-12-31')
        self.move(DEALS, deal['id'], 'apostille')
        note = self.note(APOSTILLE, self.only(APOSTILLE)['id'])
        self.assertIn('Order ID: 5021', note)
        self.assertIn('Closing Date: 2026-12-31', note)

    def test_an_opt_out_reaches_the_card_moved_into(self):
        card = self.by_hand(FINGERPRINT, Client_Name={'name': 'ZZ TEST Hand', 'id': '900'}, Email='hand@example.com',
                            Email_Opt_Out=True)
        there = self.by_hand(APOSTILLE, Client_Email='hand@example.com', Email_Opt_Out=False,
                             Created_Time=timezone.now().isoformat())
        self.move(FINGERPRINT, card['id'], 'apostille', choice=there['id'])
        self.assertIs(self.only(APOSTILLE)['Email_Opt_Out'], True)

    def test_the_opt_out_reaches_the_other_lead_of_the_quote(self):
        quote, old = self.quote_lead('fingerprinting', 'translation', Email_Opt_Out=True)
        there = ServiceLink.objects.get(quote=quote, service_key='translation').target_record_id
        self.move(FINGERPRINT, old.target_record_id, 'translation', choice=there)
        self.assertIs(self.only('Translation_Services')['Email_Opt_Out'], True)

    def test_the_corrected_email_wins(self):
        card = self.by_hand(APOSTILLE, Client_Email='right@example.com', Email='old@example.com')
        self.move(APOSTILLE, card['id'], 'embassy')
        new = self.only('Embassy_Legalization')
        self.assertEqual(new['Email'], 'right@example.com')
        self.assertIn('Email: old@example.com', self.note('Embassy_Legalization', new['id']))

    def test_a_long_thread_fills_several_notes(self):
        card = self.by_hand(APOSTILLE)
        texts = [f'message {number} ' + 'x' * 400 for number in range(150)] + ['long ' + 'y' * 31000]
        self.crm.lists[(APOSTILLE, card['id'], 'messages__s')] = [{'id': str(n), 'Content': t} for n, t in enumerate(texts)]
        self.move(APOSTILLE, card['id'], 'embassy')
        notes = self.crm.notes[('Embassy_Legalization', self.only('Embassy_Legalization')['id'])]
        self.assertTrue(all(len(n['Note_Content']) <= moves.NOTE_MAX for n in notes))
        self.assertEqual([t for t in texts[:150] if not any(t in n['Note_Content'] for n in notes)], [])
        self.assertEqual(sum(n['Note_Content'].count('y') for n in notes if 'yyy' in n['Note_Content']) >= 31000, True)

    def test_the_email_of_a_call_or_web_order_card(self):
        """`orders` writes Apostille cards with `Email` only."""
        card = self.crm.add(APOSTILLE, Name='Apostille (FBI) Phone Lead — ZZ', Client_Name='ZZ TEST Caller',
                            Email='caller@example.com', Status='Phone Call Received')
        there = self.by_hand('Embassy_Legalization', Email='caller@example.com', Created_Time=timezone.now().isoformat())

        asked = self.move(APOSTILLE, card['id'], 'embassy')
        self.assertEqual([c['id'] for c in asked['results'][0]['candidates']], [there['id']])

        self.move(APOSTILLE, card['id'], 'fbi')
        self.assertEqual(self.only(DEALS)['Email_1'], 'caller@example.com')

    def test_a_caller_without_an_email_is_known_by_the_phone(self):
        for source, field in ((DEALS, 'Stage'), (GAQL_MODULE, 'GET_A_QUOTE_LEADS')):
            with self.subTest(source=source):
                name = {'Deal_Name': 'Call', 'Name1': 'ZZ TEST Caller'} if source == DEALS else {'Client_Name': 'ZZ TEST Caller'}
                phone = sources.SOURCE_FIELD_MAPS[source]['phone']
                card = self.crm.add(source, **name, **{phone: '+12025550168', field: 'Phone Call Received'})
                there = self.by_hand(APOSTILLE, Phone_Number='(202) 555-0168', Created_Time=timezone.now().isoformat())
                self.by_hand(APOSTILLE, Phone_Number='(202) 555-0199', Created_Time=timezone.now().isoformat())

                asked = self.move(source, card['id'], 'apostille')

                self.assertEqual([c['id'] for c in asked['results'][0]['candidates']], [there['id']])
                self.move(source, card['id'], 'apostille', choice=there['id'])
                self.assertEqual((len(self.crm.records[APOSTILLE]), self.crm.records[source]), (2, {}))
                self.crm.records[APOSTILLE].clear()

    @override_settings(CRM_ENGINE_TEST_ONLY=False)
    def test_a_name_that_is_only_in_the_title_goes_along(self):
        for title, name in (('Maria Fernandez', 'Maria Fernandez'), ('ZZ TEST Move', 'ZZ TEST Move'),
                            ('Notary Phone Lead — José de la Cruz', 'José de la Cruz'),
                            ('Notary Phone Lead — Wireless Caller', None), ('Notary Phone Lead — Phone Lead', None),
                            ('Notary Phone Lead — +12025550168', None), ('Notary Service', None), ('Rush', None)):
            with self.subTest(title=title):
                card = self.crm.add('Notary_Services', Name=title, Client_Phone_Number='+12025550168',
                                    Notary_Stages='Phone Call Received')
                self.move('Notary_Services', card['id'], 'apostille')
                new = self.only(APOSTILLE)
                self.assertEqual(new.get('Client_Name'), name)
                self.assertEqual(name is not None, bool(name and name in new['Name']))
                self.crm.records[APOSTILLE].clear()

    def test_the_phone_of_an_embassy_card_in_any_format(self):
        for typed in ('+12025550168', '2025550168', '12025550168', '(202) 555-0168', '202-555-0168'):
            with self.subTest(typed=typed):
                card = self.crm.add(DEALS, Deal_Name='Call', Name1='ZZ TEST Caller', Phone='+1 202 555 0168',
                                    Stage='Phone Call Received')
                there = self.by_hand('Embassy_Legalization', Phone=typed, Created_Time=timezone.now().isoformat())
                asked = self.move(DEALS, card['id'], 'embassy')
                self.assertEqual([c['id'] for c in asked['results'][0].get('candidates', [])], [there['id']])
                self.crm.records['Embassy_Legalization'].clear()

    def test_a_confirmed_client_is_tracked_in_the_fbi_pipeline(self):
        for tracking_id in ('AAAA111122', ''):
            with self.subTest(tracking_id=tracking_id):
                self.crm.records[DEALS].clear()
                card = self.by_hand(APOSTILLE, Tracking_ID=tracking_id)
                if tracking_id:
                    Track.objects.create(tid=tracking_id, service='state_apostille', data={
                        'record_id': card['id'], 'zoho_module': APOSTILLE, 'current_stage': 'document_received'})

                self.move(APOSTILLE, card['id'], 'fbi')

                deal = self.only(DEALS)
                track = Track.objects.get(tid=deal['Tracking_ID'])
                self.assertEqual(tracking_id or track.tid, track.tid)
                self.assertEqual((track.service, track.data['zoho_module'], track.data['record_id']),
                                 ('fbi_apostille', DEALS, deal['id']))

    def test_a_card_with_a_tracking_page_keeps_both_pages_apart(self):
        quote, old = self.quote_lead(service='translation')
        old.refresh_from_db()
        card = self.by_hand('Embassy_Legalization', Email=quote.email, Tracking_ID='OWN1',
                            Created_Time=timezone.now().isoformat())
        before = {'name': '', 'current_stage': 'translated', 'service': 'translation', 'origin': 'crm',
                  'record_id': old.target_record_id, 'zoho_module': 'Translation_Services'}
        Track.objects.filter(tid=old.tracking_id).update(data=before)

        self.move('Translation_Services', old.target_record_id, 'embassy', choice=card['id'])

        self.assertEqual(Track.objects.get(tid=old.tracking_id).data, before)
        self.assertEqual(self.only('Embassy_Legalization')['Tracking_ID'], 'OWN1')
        self.assertEqual(ServiceLink.objects.get(quote=quote, service_key='embassy').tracking_id, 'OWN1')
        self.assertIn(f'Tracking ID: {old.tracking_id}', self.note('Embassy_Legalization', card['id']))

    def test_records_made_from_the_old_card_open_the_new_one(self):
        call = self.crm.add(GAQL_MODULE, Client_Name='ZZ TEST Caller', Client_Email='call@example.com',
                            GET_A_QUOTE_LEADS='Phone Call Received')
        with self.captureOnCommitCallbacks(execute=True):
            engine.handle(sources.resolve(GAQL_MODULE, call['id']), ['translation'], mode='create',
                          trigger='panel', caller='panel', actor=MANAGER)
        self.assertIn(call['id'], self.only('Translation_Services')['Created_From'])

        self.move(GAQL_MODULE, call['id'], 'embassy')

        made, new = self.only('Translation_Services'), self.only('Embassy_Legalization')
        self.assertEqual(made['Created_From'], REGISTRY['embassy'].url(new['id']))
        self.assertIsNone(made['Quote_Request'])

    def test_the_call_belongs_to_the_order_of_the_card_it_went_into(self):
        """Else the client's next FBI order would be written over this one's deal."""
        card = self.crm.add(APOSTILLE, Name='Call', Client_Name='ZZ TEST Caller', Email='c@example.com',
                            Status='In progress')
        call = PhoneCallLead.objects.create(
            whatconverts_lead_id='wc-9', contact_phone='2025550168', zoho_module=APOSTILLE, zoho_lead_id=card['id'],
            zoho_synced=True, detected_service='fbi', raw_webhook_data={})
        deal = self.crm.add(DEALS, Deal_Name='FBI order', Name1='ZZ TEST Caller', Email_1='c@example.com',
                            Stage='Order Received', Created_Time=timezone.now().isoformat(), **{KEY_FIELD: 'dcmn:fbi:1'})

        self.move(APOSTILLE, card['id'], 'fbi', choice=deal['id'])

        call.refresh_from_db()
        self.assertEqual((call.zoho_lead_id, call.matched_with_form, call.matched_order_type, call.matched_order_id),
                         (deal['id'], True, 'fbi', 1))
        self.assertIsNone(find_phone_lead_for_order('2025550168', 'fbi'))

    def test_the_next_order_of_the_client_finds_the_moved_call(self):
        card = self.crm.add(GAQL_MODULE, Client_Name='ZZ TEST Caller', GET_A_QUOTE_LEADS='Phone Call Received')
        call = PhoneCallLead.objects.create(
            whatconverts_lead_id='wc-8', contact_phone='2025550168', zoho_module=GAQL_MODULE, zoho_lead_id=card['id'],
            zoho_synced=True, detected_service='', raw_webhook_data={})
        self.move(GAQL_MODULE, card['id'], 'apostille')
        self.assertEqual(find_phone_lead_for_order('2025550168', 'apostille'), call)
        self.assertEqual(find_duplicate_phone_lead(phone='2025550168', service_type='apostille'), call)

    def test_a_moved_call_is_still_the_call_of_its_own_page(self):
        card = self.crm.add(APOSTILLE, Client_Name='ZZ TEST Caller', Status='Phone Call Received')
        call = PhoneCallLead.objects.create(
            whatconverts_lead_id='wc-7', contact_phone='2025550168', zoho_module=APOSTILLE, zoho_lead_id=card['id'],
            zoho_synced=True, detected_service='fbi', raw_webhook_data={})
        self.assertIsNone(find_phone_lead_for_order('2025550168', 'apostille'))    # an FBI call at home in Apostille
        self.move(APOSTILLE, card['id'], 'embassy')
        for service in ('fbi', 'embassy'):
            self.assertEqual(find_duplicate_phone_lead(phone='2025550168', service_type=service), call)
        self.assertIsNone(find_duplicate_phone_lead(phone='2025550168', service_type='apostille'))

    def test_an_old_fbi_call_moved_out_of_deals_is_found_by_the_paid_order(self):
        deal = self.crm.add(DEALS, Deal_Name='Call', Name1='ZZ TEST Caller', Stage='Phone Call Received')
        call = PhoneCallLead.objects.create(
            whatconverts_lead_id='wc-6', contact_phone='2025550168', zoho_module=DEALS, zoho_lead_id=deal['id'],
            zoho_synced=True, detected_service='fbi', raw_webhook_data={})
        self.move(DEALS, deal['id'], 'apostille')
        order = SimpleNamespace(id=77, phone='202-555-0168', created_at=timezone.now())
        self.assertEqual(find_apostille_call_of_fbi_order(order), call)


class HandMadeCardTests(MoveCase):
    def test_a_phone_call_lead(self):
        """A call has no quote: the card itself is the source, and the call then names the new card."""
        card = self.crm.add(FINGERPRINT, Name='Fingerprint Phone Lead — ZZ', Client_Name={'name': 'ZZ TEST Caller',
                            'id': '900'}, Email='caller@example.com',
                            **{moves.STAGE_FIELDS[FINGERPRINT]: 'Phone Call Received'})
        call = PhoneCallLead.objects.create(whatconverts_lead_id='wc-1', contact_phone='2025550168',
                                            zoho_module=FINGERPRINT, zoho_lead_id=card['id'], zoho_synced=True,
                                            detected_service='fingerprinting', raw_webhook_data={})
        self.fill(FINGERPRINT, card['id'])

        self.move(FINGERPRINT, card['id'], 'apostille')

        new = self.only(APOSTILLE)
        self.assertEqual(self.crm.records[FINGERPRINT], {})
        self.assertEqual((new['Status'], new['Client_Name'], new['Client_Email']),
                         ('Phone Call Received', 'ZZ TEST Caller', 'caller@example.com'))
        call.refresh_from_db()
        self.assertEqual((call.zoho_module, call.zoho_lead_id), (APOSTILLE, new['id']))
        self.assertEqual(sorted(self.crm.note_titles(APOSTILLE, new['id']))[0], 'Call')

    def test_refusals_change_nothing(self):
        stage = moves.STAGE_FIELDS[APOSTILLE]
        base = {'Name': 'x', 'Client_Name': 'ZZ TEST One', 'Client_Email': 'one@example.com', stage: 'In progress'}
        invoiced = self.crm.add(APOSTILLE, **base)
        OrderAccount.objects.create(module=APOSTILLE, record_id=invoiced['id'], status='sent')
        cases = {
            'has_invoice': (APOSTILLE, invoiced, 'embassy'),
            'closed': (APOSTILLE, self.crm.add(APOSTILLE, **{**base, stage: 'Completed'}), 'embassy'),
            'same_pipeline': (APOSTILLE, self.crm.add(APOSTILLE, **base), 'apostille'),
            'paid_order': (DEALS, self.crm.add(DEALS, Deal_Name='x', Name1='ZZ TEST Two', Stage='Order Received',
                                               **{KEY_FIELD: 'dcmn:fbi:12'}), 'apostille'),
            'quote_card': (GAQL_MODULE, self.crm.add(GAQL_MODULE, Client_Name='ZZ TEST Three',
                                                     GET_A_QUOTE_LEADS='Apostille Service'), 'apostille'),
            'unknown_target': (APOSTILLE, self.crm.add(APOSTILLE, **base), 'retrieval'),
        }
        for code, (module, record, target) in cases.items():
            with self.subTest(code):
                with self.assertRaises(moves.Refused) as caught:
                    self.move(module, record['id'], target)
                self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.zoho_writes(), [])
        self.assertFalse(ServiceLink.objects.exists())


class FinishTests(MoveCase):
    def test_an_outage_half_way_leaves_both_cards_and_is_finished_later(self):
        quote, old = self.quote_lead()
        self.fill(FINGERPRINT, old.target_record_id)
        self.crm.fail[('PUT', 'Tasks')] += [FakeResponse(503, {'code': 'INTERNAL_ERROR'})] * 40

        result = self.move(FINGERPRINT, old.target_record_id, 'apostille')

        self.assertEqual(self.crm.deleted, [])
        self.assertEqual((len(self.crm.records[FINGERPRINT]), len(self.crm.records[APOSTILLE])), (1, 1))
        link = ServiceLink.objects.get(quote=quote, service_key='apostille')
        self.assertTrue(moves.is_open(link))
        with self.assertRaises(moves.Refused) as caught:        # a second click while it runs
            self.move(FINGERPRINT, old.target_record_id, 'embassy')
        self.assertEqual(caught.exception.code, 'busy')

        self.crm.fail.clear()
        self.assertIn('moves=1', self.reconcile())

        new = (APOSTILLE, link.target_record_id)
        self.assertEqual(self.crm.records[FINGERPRINT], {})
        self.assertEqual(len(self.crm.files[new]), 2)                                   # nothing was copied twice
        self.assertEqual(self.crm.note_titles(*new).count('Call'), 1)
        link.refresh_from_db()
        self.assertMoved(link)
        self.assertEqual(self.crm.notes[new][-1]['Note_Title'].count('moved from'), 1)
        self.assertEqual(result.body['results'][0]['status'], 'queued')

    def test_an_endless_outage_ends_with_an_alert(self):
        quote, old = self.quote_lead()
        self.fill(FINGERPRINT, old.target_record_id)
        self.crm.fail[('PUT', 'Tasks')] += [FakeResponse(503, {'code': 'INTERNAL_ERROR'})] * 40
        self.move(FINGERPRINT, old.target_record_id, 'apostille')
        link = ServiceLink.objects.get(quote=quote, service_key='apostille')

        with patch('crm.moves.GIVE_UP_AFTER', timedelta(0)):
            self.assertEqual(moves.finish(link.pk), 'stuck')

        self.assertEqual((self.crm.deleted, len(mail.outbox)), ([], 1))

    def test_a_file_that_cannot_be_copied_keeps_the_old_card(self):
        quote, old = self.quote_lead()
        self.crm.add_file(FINGERPRINT, old.target_record_id, 'scan.zip', b'x', Size=str(moves.MAX_FILE_BYTES + 1))

        self.move(FINGERPRINT, old.target_record_id, 'apostille')

        self.assertEqual(self.crm.deleted, [])
        link = ServiceLink.objects.select_related('request').get(quote=quote, service_key='apostille')
        self.assertEqual(moves.progress(link)['state'], 'stuck')
        old.refresh_from_db()
        self.assertEqual(old.state, 'created')
        (alert,) = mail.outbox
        self.assertIn('the old card is still there', alert.subject)
        self.assertNotIn(quote.email, alert.body)
        self.assertIn('both exist', messages.HALF_MOVED)
        self.assertEqual(link.request.result['results'][0]['move_problem'], 'file_too_big')

    def test_the_new_card_is_checked_before_the_old_one_is_deleted(self):
        quote, old = self.quote_lead()
        with patch('crm.engine._schedule_move'):
            self.move(FINGERPRINT, old.target_record_id, 'apostille')
        self.crm.records[APOSTILLE].clear()

        link = ServiceLink.objects.get(quote=quote, service_key='apostille')
        self.assertEqual(moves.finish(link.pk), 'stuck')
        self.assertEqual(self.crm.deleted, [])

    def test_off_and_dry_run_never_delete(self):
        quote, old = self.quote_lead()
        with patch('crm.engine._schedule_move'):
            self.move(FINGERPRINT, old.target_record_id, 'apostille')
        link = ServiceLink.objects.get(quote=quote, service_key='apostille')
        for mode in ('off', 'dry_run'):
            with self.subTest(mode), override_settings(CRM_ENGINE_MODE=mode):
                self.assertEqual(moves.finish(link.pk), 'skipped')
        self.assertEqual(self.crm.deleted, [])


class PaidFbiOrderTests(MoveCase):
    def call(self, stage: str = 'Phone Call Received', **fields):
        card = self.crm.add(APOSTILLE, Name='Apostille (FBI) Phone Lead — ZZ', Client_Name='ZZ TEST Caller',
                            Client_Comments='AI Summary: needs an FBI check', Status=stage)
        lead = PhoneCallLead.objects.create(**{
            'whatconverts_lead_id': 'wc-2', 'contact_phone': '2025550168', 'zoho_module': APOSTILLE,
            'zoho_lead_id': card['id'], 'zoho_synced': True, 'detected_service': 'fbi', 'raw_webhook_data': {},
            **fields})
        deal = self.crm.add(DEALS, Deal_Name='FBI order', Name1='ZZ TEST Caller', Stage='Order Received',
                            **{KEY_FIELD: 'dcmn:fbi:12'})
        return card, lead, deal

    def test_the_call_goes_into_the_deal(self):
        card, lead, deal = self.call()

        self.assertEqual(absorb_phone_lead(lead.pk, 12, deal['id']), 'done')
        self.assertEqual(absorb_phone_lead(lead.pk, 12, deal['id']), 'skipped')

        self.assertEqual(self.crm.records[APOSTILLE], {})
        self.assertEqual(list(self.crm.records[DEALS]), [deal['id']])
        (note,) = self.crm.notes[(DEALS, deal['id'])]
        self.assertIn('AI Summary: needs an FBI check', note['Note_Content'])
        lead.refresh_from_db()
        self.assertEqual((lead.zoho_module, lead.zoho_lead_id), (DEALS, deal['id']))
        self.assertEqual(mail.outbox, [])

    def test_a_lead_in_work_stays_with_a_note_on_both(self):
        card, lead, deal = self.call(stage='In progress')

        for _ in range(2):
            self.assertEqual(absorb_phone_lead(lead.pk, 12, deal['id']), 'noted')

        self.assertEqual(self.crm.deleted, [])
        self.assertEqual(len(self.crm.notes[(APOSTILLE, card['id'])]), 1)
        self.assertEqual(len(self.crm.notes[(DEALS, deal['id'])]), 1)
        lead.refresh_from_db()
        self.assertEqual(lead.zoho_lead_id, card['id'])

    def test_a_lead_taken_into_work_during_an_outage_is_not_deleted(self):
        card, lead, deal = self.call()
        self.fill(APOSTILLE, card['id'])
        self.crm.fail[('PUT', 'Tasks')] += [FakeResponse(503, {'code': 'INTERNAL_ERROR'})] * 40
        with self.assertRaises(ZohoTransient):
            moves.absorb(lead.pk, 12, deal['id'])
        self.crm.fail.clear()
        self.crm.records[APOSTILLE][card['id']]['Status'] = 'In progress'

        self.assertIn('moves=1', self.reconcile())
        self.assertIn('moves=0', self.reconcile())

        self.assertEqual(self.crm.deleted, [])
        self.assertIn('DCMN · FBI order · 12', self.crm.note_titles(APOSTILLE, card['id']))

    def test_refused_notes_do_not_leave_a_cancelled_move_open(self):
        card, lead, deal = self.call()
        self.fill(APOSTILLE, card['id'])
        self.crm.fail[('PUT', 'Tasks')] += [DOWN] * 40
        with self.assertRaises(ZohoTransient):
            moves.absorb(lead.pk, 12, deal['id'])
        self.crm.fail.clear()
        self.crm.records[APOSTILLE][card['id']]['Status'] = 'In progress'
        self.crm.fail[('POST', 'Notes')] += [REFUSED] * 40

        self.assertIn('moves=1', self.reconcile())
        self.assertIn('moves=0', self.reconcile())

        self.assertEqual((self.crm.deleted, len(mail.outbox)), ([], 1))
        self.assertFalse(moves.in_open_move(APOSTILLE, card['id']))

    def test_a_card_that_is_also_a_quote_lead_stays(self):
        card, lead, deal = self.call()
        quote = saved_quote()
        make_link(quote, 'apostille', state='adopted', target_record_id=card['id'])
        self.assertEqual(absorb_phone_lead(lead.pk, 12, deal['id']), 'noted')
        self.assertEqual(self.crm.deleted, [])

    def test_gives_up_with_an_alert(self):
        _, lead, deal = self.call(zoho_lead_id='')
        self.assertEqual(absorb_phone_lead.apply(args=(lead.pk, 12, deal['id'])).get(), 'given_up')
        self.assertEqual(len(mail.outbox), 1)

    def test_waits_for_the_call_to_reach_zoho(self):
        _, lead, deal = self.call(zoho_lead_id='')
        with self.assertRaises(moves.NotYet):
            moves.absorb(lead.pk, 12, deal['id'])


class PanelTests(PanelTestCase):
    """The "Move a lead" card of the Add service… panel, on the web quote and on the lead itself."""

    def setUp(self):
        super().setUp()
        flags = override_settings(CRM_SOURCES_ALLOWED=ALL_MODULES, QUOTE_SERVICE_BUCKETS=True)
        flags.enable()
        self.addCleanup(flags.disable)
        record = self.crm.add('Notary_Services', Name='Notary · web', Client_Name={'name': self.quote.full_name},
                              Client_Email=self.quote.email, Created_Time=timezone.now().isoformat())
        self.link = make_link(self.quote, 'mobile-notary', state='created', target_record_id=record['id'],
                              target_url=REGISTRY['mobile-notary'].url(record['id']))
        self.lead = f"Notary_Services:{record['id']}"

    def open_on_the_lead(self):
        url = make_panel_url({'module': 'Notary_Services', 'id': self.link.target_record_id}, {'zoho_user_id': '1'})
        response = self.client.get(url.removeprefix(settings.BASE_URL))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.panel_ref = response.context['urls']['ref']
        return response

    def test_from_the_lead_itself(self):
        page = self.open_on_the_lead()
        self.assertContains(page, 'Move a lead to another pipeline')
        self.assertContains(page, f'name="move_lead" value="{self.lead}"')
        self.assertContains(page, '<option value="apostille">Apostille</option>')
        self.assertNotContains(page, '<option value="notary">')

        done = self.act(op='move', move_lead=self.lead, move_to='apostille', initials='JD')

        self.assertContains(done, 'Moving the lead to Apostille Services', status_code=202)
        self.assertEqual(self.crm.records['Notary_Services'], {})
        self.assertEqual(len(self.crm.records['Apostille_Services']), 1)
        job = EngineRequest.objects.order_by('pk').last()
        poll = self.client.get('/crm/panel/', {'job': str(job.public_id), 'ref': self.panel_ref})
        self.assertEqual(poll.status_code, 200)
        self.assertIn('Moved to Apostille Services', poll.json()['message'])

    def test_from_the_web_quote_with_a_choice(self):
        card = self.crm.add('Apostille_Services', Name='By hand', Client_Email=self.quote.email,
                            Status='Initial Contact Made - SEND BY GMAIL', Created_Time=timezone.now().isoformat())
        self.assertContains(self.open_panel(), 'Move a lead to another pipeline')

        asked = self.act(op='move', move_lead=self.lead, move_to='apostille', initials='JD')
        self.assertContains(asked, 'Move into this card')
        self.assertContains(asked, f'value="move_into:apostille:{card["id"]}"')

        self.act(op=f'move_into:apostille:{card["id"]}', move_lead=self.lead, move_to='apostille', initials='JD')

        self.assertEqual(self.crm.records['Notary_Services'], {})
        self.assertEqual(list(self.crm.records['Apostille_Services']), [card['id']])

    def test_only_a_lead_of_the_opened_card(self):
        other = self.crm.add('Notary_Services', Name='Another client', Client_Email='other@example.com')
        self.open_panel()

        for data in ({'move_lead': f"Notary_Services:{other['id']}", 'move_to': 'apostille'},
                     {'move_lead': self.lead, 'move_to': ''}, {'move_lead': 'x', 'move_to': 'apostille'}):
            with self.subTest(**data):
                response = self.act(op='move', initials='JD', **data)
                self.assertGreaterEqual(response.status_code, 400)
        self.assertEqual(self.crm.deleted, [])
        self.assertEqual(len(self.crm.records['Notary_Services']), 2)

    def test_the_note_is_kept_through_the_choice(self):
        card = self.crm.add('Apostille_Services', Name='By hand', Client_Email=self.quote.email, Status='In progress',
                            Created_Time=timezone.now().isoformat())
        self.open_panel()
        asked = self.act(op='move', move_lead=self.lead, move_to='apostille', initials='JD', comment='Wants it by Friday')
        self.assertContains(asked, 'name="comment" value="Wants it by Friday"')
        self.act(op='move_new', move_lead=self.lead, move_to='apostille', initials='JD', comment='Wants it by Friday')
        (new,) = [r for key, r in self.crm.records['Apostille_Services'].items() if key != card['id']]
        self.assertIn('Wants it by Friday', new['Client_Comments'])

    def test_the_staff_owner_is_kept_through_the_choice(self):
        card = self.crm.add('Apostille_Services', Name='By hand', Client_Email=self.quote.email, Status='In progress',
                            Created_Time=timezone.now().isoformat())
        user = User.objects.create_user('lead', password='x', is_staff=True)
        user.groups.add(Group.objects.get_or_create(name='crm_panel')[0])
        self.client.force_login(user)
        url = f'{reverse("crm_panel_zoho")}?module={GAQL_MODULE}&id={self.quote.zoho_record_id}'
        asked = self.act(url=url, op='move', move_lead=self.lead, move_to='apostille', initials='JD', owner_id='222')
        self.assertContains(asked, 'name="owner_id" value="222"')
        self.act(url=url, op='move_new', move_lead=self.lead, move_to='apostille', initials='JD', owner_id='222')
        (new,) = [r for key, r in self.crm.records['Apostille_Services'].items() if key != card['id']]
        self.assertEqual(new['Owner'], {'id': '222'})

    def test_a_card_of_two_quotes_is_polled_from_the_opened_one(self):
        other = saved_quote(zoho_record_id='6686316000033717077')
        self.gaql_record(other)
        make_link(other, 'mobile-notary', state='adopted', target_record_id=self.link.target_record_id)
        url = make_panel_url({'module': GAQL_MODULE, 'id': other.zoho_record_id}, {'zoho_user_id': '1'})
        self.panel_ref = self.client.get(url.removeprefix(settings.BASE_URL)).context['urls']['ref']
        self.act(op='move', move_lead=self.lead, move_to='apostille', initials='JD')
        job = EngineRequest.objects.order_by('pk').last()
        poll = self.client.get('/crm/panel/', {'job': str(job.public_id), 'ref': self.panel_ref})
        self.assertEqual(poll.status_code, 200)

    def test_needs_initials(self):
        self.open_on_the_lead()
        self.act(op='move', move_lead=self.lead, move_to='apostille')
        self.assertEqual(self.crm.deleted, [])

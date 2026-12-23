"""QUOTE_AUTO_INTAKE=all (DESIGN §7.3): every requested service gets its record, one per Zoho module, each link on
its own; and `quote_create_pending`, the backfill of the services earlier quotes left on their Create buttons."""

import copy
import io
from datetime import timedelta

from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone

from crm import sources
from crm.engine import handle
from crm.intake import INTAKE_LEFT_ALONE, SKIP_NO_TARGET, intake_services, plan_services, select_services, \
    start_intake
from crm.models import EngineRequest, ServiceLink
from crm.registry import REGISTRY
from crm.testing import FakeResponse
from crm.tests.support import EngineTestCase, make_link, saved_quote
from crm.zoho import KEY_FIELD
from quotes import flags as quote_flags
from quotes import pipeline
from quotes.contract import SERVICE_DISPLAY
from quotes.models import GAQL_MODULE, QuoteSubmission
from quotes.tests.test_contract import load_fixture

ELEVEN = {entry['service']: entry for entry in load_fixture('max_11_services')['body']['services']}
MODULES = {'apostille': 'Apostille_Services', 'translation': 'Translation_Services', 'fbi': 'Deals',
           'mobile-notary': 'Notary_Services', 'office-notary': 'Notary_Services',
           'fingerprinting': 'FINGERPRINT_SERVICES', 'embassy': 'Embassy_Legalization'}

NOTARY = REGISTRY['mobile-notary']


def with_services(*keys):
    """`body_changes` keeping only these services of the 11-service fixture, in this order."""
    def change(body):
        entries = []
        for key in keys:
            entry = copy.deepcopy(ELEVEN[key])
            if entry['source'] == 'addon' and entry['addon_of'] not in keys:
                entry.update(source='user', addon_of=None)
            entry['addons'] = [addon for addon in entry.get('addons') or [] if addon in keys]
            entries.append(entry)
        for position, entry in enumerate(entries, start=1):
            entry['position'] = position
        body['services'] = entries
    return change


def quote_with(*keys, **fields):
    fields.setdefault('intake_mode', 'all')
    return saved_quote('max_11_services', body_changes=with_services(*keys), **fields)


class AllIntakeTests(EngineTestCase):
    def run_intake(self, quote) -> list[int]:
        with self.captureOnCommitCallbacks(execute=True):
            return start_intake(quote.pk)

    def links(self, quote) -> dict[str, ServiceLink]:
        return {link.service_key: link for link in ServiceLink.objects.filter(source_key=f'qr:{quote.pk}')}

    def created_modules(self) -> list[str]:
        return sorted(call.url.rsplit('/', 1)[-1] for call in self.zoho_writes()
                      if call.method == 'POST' and call.url.rsplit('/', 1)[-1] in set(MODULES.values()))

    def test_two_services_two_records(self):
        """No apostille in the quote: each service gets its lead in its own pipeline (Jules, 2026-12-22)."""
        quote = quote_with('mobile-notary', 'translation')
        self.gaql_record(quote)

        ids = self.run_intake(quote)

        links = self.links(quote)
        self.assertEqual(sorted(links), ['mobile-notary', 'translation'])
        self.assertEqual(ids, [links['mobile-notary'].pk, links['translation'].pk])
        for link in links.values():
            self.assertEqual((link.state, link.trigger, link.caller, link.reason), ('created', 'intake', 'system',
                                                                                    'intake'))
        self.assertEqual(self.created_modules(), ['Notary_Services', 'Translation_Services'])
        (request,) = EngineRequest.objects.all()   # one engine call for the whole quote
        self.assertEqual((request.client_request_id, request.services_requested),
                         (f'qr:{quote.pk}:intake', ['mobile-notary', 'translation']))
        gaql = self.crm.records[GAQL_MODULE][quote.zoho_record_id]
        self.assertEqual((gaql['Lines_Pending'], gaql['Service_Progress']), (0, 'All created'))
        self.assertEqual(len(gaql['Services_Created']), 2)

    def test_an_apostille_or_fbi_quote_is_one_apostille_lead(self):
        for keys in (('apostille', 'translation'), ('translation', 'apostille'), ('fingerprinting', 'apostille'),
                     ('mobile-notary', 'translation', 'apostille'), ('apostille', 'fbi', 'translation'),
                     ('fbi',), ('fbi', 'fingerprinting')):
            with self.subTest(services=keys):
                quote = quote_with(*keys)
                self.gaql_record(quote)
                before = len(self.created_modules())

                ids = self.run_intake(quote)

                links = self.links(quote)
                self.assertEqual({key: link.state for key, link in links.items()}, {'apostille': 'created'})
                self.assertEqual(ids, [links['apostille'].pk])
                self.assertEqual(self.created_modules()[before:], ['Apostille_Services'])
                gaql = self.crm.records[GAQL_MODULE][quote.zoho_record_id]
                self.assertEqual((gaql['Lines_Pending'], gaql['Service_Progress']), (0, 'All created'))
                comments = self.creates('Apostille_Services')[-1].json['data'][0]['Client_Comments']
                for key in set(keys) - {'apostille', 'fbi'}:
                    self.assertIn(f'Also asked for: {SERVICE_DISPLAY[key]}', comments)
                self.crm.records['Apostille_Services'].clear()      # the next quote is the same test client

    def test_an_open_fbi_card_of_the_client_is_named_on_the_lead(self):
        quote = quote_with('fbi')
        self.gaql_record(quote)
        deal = self.crm.add('Deals', Deal_Name='FBI · by hand', Email_1=quote.email, Stage='In progress',
                            Created_Time=timezone.now().isoformat())
        self.run_intake(quote)
        (create,) = self.creates('Apostille_Services')
        self.assertIn(f'This client already has a card in {REGISTRY["fbi"].module_label}: ',
                      create.json['data'][0]['Client_Comments'])
        self.assertIn(deal['id'], create.json['data'][0]['Client_Comments'])

    def test_services_sent_along_are_written_on_the_card_of_an_earlier_quote(self):
        quote = quote_with('apostille', 'fingerprinting')
        self.gaql_record(quote)
        card = self.crm.add('Apostille_Services', Name='Apostille · earlier', Client_Email=quote.email,
                            Status='In progress', Client_Comments='[Q-111111] old request',
                            Created_Time=timezone.now().isoformat())
        self.run_intake(quote)
        with self.captureOnCommitCallbacks(execute=True):
            handle(sources.for_quote(quote), ['apostille'], mode='create', trigger='panel', caller='panel',
                   actor={'initials': 'JD'}, options={'link_existing': card['id']})
        comments = self.crm.records['Apostille_Services'][card['id']]['Client_Comments']
        self.assertTrue(comments.startswith('[Q-111111] old request'))
        self.assertIn(f'[{quote.reference}] Also asked for: Fingerprinting', comments)

    def test_an_fbi_check_is_written_on_the_card_of_an_earlier_quote(self):
        for earlier in ('[Q-111111] Apostille · birth certificate', '[Q-111111] ' + 'x' * 1960):
            with self.subTest(length=len(earlier)):
                quote = quote_with('fbi')
                self.gaql_record(quote)
                card = self.crm.add('Apostille_Services', Name='Apostille · earlier', Client_Email=quote.email,
                                    Status='In progress', Client_Comments=earlier,
                                    Created_Time=timezone.now().isoformat())
                self.run_intake(quote)
                with self.captureOnCommitCallbacks(execute=True):
                    handle(sources.for_quote(quote), ['apostille'], mode='create', trigger='panel', caller='panel',
                           actor={'initials': 'JD'}, options={'link_existing': card['id']})
                comments = self.crm.records['Apostille_Services'][card['id']]['Client_Comments']
                self.assertEqual('Also asked for: FBI' in comments, len(earlier) < 100)
                self.assertTrue(comments.startswith(earlier))
                (note,) = self.crm.notes[('Apostille_Services', card['id'])]
                self.assertIn('This quote asks for:\n- FBI', note['Note_Content'])
                self.crm.records['Apostille_Services'].clear()

    def test_an_unfinished_fbi_link_from_before_the_rules_makes_one_lead(self):
        for state in ('failed', 'retry', 'degraded'):
            with self.subTest(state=state):
                quote = quote_with('fbi', 'translation')
                self.gaql_record(quote)
                make_link(quote, 'fbi', state=state)
                self.run_intake(quote)
                self.assertEqual((len(self.crm.records['Apostille_Services']), self.crm.records['Deals'],
                                  self.crm.records['Translation_Services']), (1, {}, {}))
                gaql = self.crm.records['Get_A_Quote_Leads'][quote.zoho_record_id]
                self.assertEqual((gaql['Service_Progress'], gaql['Lines_Pending']), ('All created', 0))
                self.crm.records['Apostille_Services'].clear()

    def test_create_all_makes_the_apostille_that_was_only_suggested(self):
        quote = quote_with('fbi', 'translation', intake_mode='none')
        self.gaql_record(quote)
        make_link(quote, 'apostille', state='suggested')
        with self.captureOnCommitCallbacks(execute=True):
            handle(sources.for_quote(quote), ['*'], mode='create', trigger='create_all', caller='zoho',
                   actor={'initials': 'JD'})
        self.assertEqual((len(self.crm.records['Apostille_Services']), self.crm.records['Deals']), (1, {}))

    def test_primary_mode_keeps_a_dismissed_or_moved_fbi_request_closed(self):
        for state in ('dismissed', 'moved'):
            with self.subTest(state=state):
                quote = quote_with('fbi', intake_mode='primary')
                self.gaql_record(quote)
                make_link(quote, 'apostille', state=state)
                self.assertEqual(self.run_intake(quote), [])
        self.assertEqual(self.creates('Deals'), [])

    def test_embassy_legalization_beats_an_apostille(self):
        for keys in (('embassy', 'translation'), ('apostille', 'embassy'), ('fbi', 'embassy', 'translation')):
            with self.subTest(services=keys):
                quote = quote_with(*keys)
                self.gaql_record(quote)

                self.run_intake(quote)

                self.assertEqual({key: link.state for key, link in self.links(quote).items()}, {'embassy': 'created'})
                self.crm.records['Embassy_Legalization'].clear()
        self.assertEqual(set(self.created_modules()), {'Embassy_Legalization'})

    def test_one_record_per_module(self):
        quote = quote_with('mobile-notary', 'office-notary')
        self.gaql_record(quote)
        self.assertEqual(select_services(['mobile-notary', 'office-notary']),
                         (['mobile-notary'], [('office-notary', 'same Zoho module as mobile-notary')]))

        self.run_intake(quote)

        self.assertEqual(sorted(self.links(quote)), ['mobile-notary'])
        self.assertEqual(self.created_modules(), ['Notary_Services'])
        gaql = self.crm.records[GAQL_MODULE][quote.zoho_record_id]
        self.assertEqual((gaql['Lines_Pending'], gaql['Service_Progress']), (1, 'Partially created'))

    def test_no_target_primary_still_creates_the_others(self):
        quote = quote_with('other', 'apostille', 'retrieval')
        self.gaql_record(quote)
        self.assertEqual(quote.lines.get(is_primary=True).service_key, 'other')
        self.assertEqual(select_services(['other', 'apostille', 'retrieval'])[1],
                         [('other', SKIP_NO_TARGET), ('retrieval', SKIP_NO_TARGET)])

        self.run_intake(quote)

        self.assertEqual(sorted(self.links(quote)), ['apostille'])
        self.assertEqual(self.created_modules(), ['Apostille_Services'])

    def test_primary_first_then_position(self):
        quote = quote_with('translation', 'office-notary', 'mobile-notary')
        quote.lines.update(is_primary=False)
        quote.lines.filter(service_key='mobile-notary').update(is_primary=True)

        self.assertEqual(intake_services(quote), ['mobile-notary', 'translation'])

    def test_suspect_quote_creates_nothing(self):
        quote = quote_with('apostille', 'translation', spam_status='suspect', spam_reasons=['turnstile_failed'])
        self.gaql_record(quote)

        self.assertEqual(self.run_intake(quote), [])

        self.assertFalse(ServiceLink.objects.exists())
        self.assertFalse(EngineRequest.objects.exists())
        self.assertEqual(self.crm.note_titles(GAQL_MODULE, quote.zoho_record_id),
                         [f'DCMN · qr:{quote.pk} · possible spam'])

    def test_needs_decision_does_not_stop_the_other_service(self):
        quote = quote_with('mobile-notary', 'translation')
        self.gaql_record(quote)
        open_record = self.crm.add('Notary_Services', Name='Notary · by hand', Client_Email=quote.email,
                                   **{NOTARY.stage_field: 'In progress'})

        self.run_intake(quote)

        links = self.links(quote)
        self.assertEqual((links['mobile-notary'].state, links['translation'].state), ('needs_decision', 'created'))
        self.assertEqual([c['id'] for c in links['mobile-notary'].candidates], [open_record['id']])
        self.assertEqual(self.created_modules(), ['Translation_Services'])
        self.assertEqual(EngineRequest.objects.get().state, 'needs_decision')

    def test_rerun_is_idempotent(self):
        quote = quote_with('mobile-notary', 'fingerprinting', 'translation')
        self.gaql_record(quote)

        with self.captureOnCommitCallbacks():   # the queued tasks are lost
            queued = start_intake(quote.pk)
            self.assertEqual(start_intake(quote.pk), queued)   # a retry while the first request is running
        self.assertEqual(EngineRequest.objects.order_by('pk').last().error_code, 'duplicate_request')
        self.assertEqual(ServiceLink.objects.count(), 3)
        EngineRequest.objects.update(created_at=timezone.now() - timedelta(minutes=3))

        rerun = self.run_intake(quote)   # the admin's "Re-run intake": the pending links are queued again
        self.assertEqual({link.state for link in ServiceLink.objects.all()}, {'created'})
        again = self.run_intake(quote)   # done links answer `exists`

        self.assertEqual(sorted(rerun), sorted(queued))
        self.assertEqual(sorted(again), sorted(queued))
        self.assertEqual(ServiceLink.objects.count(), 3)
        self.assertEqual(self.created_modules(), ['FINGERPRINT_SERVICES', 'Notary_Services', 'Translation_Services'])
        self.assertEqual({r['status'] for r in EngineRequest.objects.order_by('pk').last().result['results']},
                         {'exists'})

    def test_primary_mode_unchanged(self):
        quote = quote_with('apostille', 'translation', intake_mode='primary')

        with self.captureOnCommitCallbacks() as callbacks:
            ids = start_intake(quote.pk)

        link = ServiceLink.objects.get()
        self.assertEqual(ids, [link.pk])
        self.assertEqual((link.service_key, link.state, link.reason), ('apostille', 'pending', 'intake'))
        self.assertEqual(link.request.client_request_id, f'qr:{quote.pk}:intake')
        self.assertEqual(link.request.services_requested, ['apostille'])
        self.assertTrue(callbacks)
        self.assertNoHttp()

    def test_snapshot_by_mode(self):
        expected = {('none', 'live'): 'none', ('primary', 'live'): 'primary', ('all', 'live'): 'all',
                    ('everything', 'live'): 'none'}
        for intake in ('none', 'primary', 'all', 'everything'):
            for engine in ('off', 'dry_run', 'live'):
                with self.subTest(intake=intake, engine=engine), \
                        override_settings(QUOTE_AUTO_INTAKE=intake, CRM_ENGINE_MODE=engine):
                    want = expected.get((intake, engine), 'none')
                    self.assertEqual(quote_flags.intake_mode_snapshot(), want)
                    self.assertEqual(saved_quote().intake_mode, want)
        with override_settings(QUOTE_AUTO_INTAKE='ALL'):
            self.assertEqual(quote_flags.auto_intake(), 'all')


class CreatePendingCommandTests(EngineTestCase):
    def command(self, *args) -> str:
        out = io.StringIO()
        call_command('quote_create_pending', *args, stdout=out)
        return out.getvalue()

    def half_done_quote(self, **fields):
        """A `primary` quote: notary created at intake, translation, fingerprints and other left for the buttons."""
        quote = quote_with('mobile-notary', 'translation', 'fingerprinting', 'other', intake_mode='primary', **fields)
        self.gaql_record(quote)
        record = self.crm.add('Notary_Services', Name='Notary · intake')
        make_link(quote, 'mobile-notary', state='created', caller='system', trigger='intake',
                  target_record_id=record['id'])
        return quote

    def test_dry_run_creates_nothing(self):
        quote = self.half_done_quote()

        out = self.command('--refs', quote.reference.lower(), '--include-test')

        self.assertIn(f'{quote.reference} create: translation, fingerprinting · skip: mobile-notary (already created), '
                      f'other ({SKIP_NO_TARGET})', out)
        self.assertIn('dry run: 1 quote(s), 2 service(s) to create, nothing changed', out)
        self.assertIn(f'to apply after checking: --refs {quote.reference} --apply', out)
        self.assertEqual(ServiceLink.objects.count(), 1)
        self.assertFalse(EngineRequest.objects.exists())
        self.assertEqual(self.zoho_writes(), [])   # reads only: the GAQL record and one client search per service
        self.assertEqual(sorted(call.url.rsplit('/v2/', 1)[-1] for call in self.http.calls),
                         ['FINGERPRINT_SERVICES/search', 'Get_A_Quote_Leads/' + quote.zoho_record_id, 'Translation_Services/search'])
        for private in (quote.full_name, quote.email, quote.phone_e164, quote.phone_raw):
            if private:
                self.assertNotIn(private, out)

    def test_apply_creates_the_missing_ones_only(self):
        quote = self.half_done_quote()

        with self.captureOnCommitCallbacks(execute=True):
            out = self.command('--refs', quote.reference, '--include-test', '--apply')

        request = EngineRequest.objects.get()
        self.assertEqual((request.caller, request.trigger, request.actor, request.services_requested),
                         ('admin', 'backfill', {'kind': 'system'}, ['translation', 'fingerprinting']))
        self.assertTrue(request.client_request_id.startswith(f'qr:{quote.pk}:backfill:'))
        self.assertIn(f'{quote.reference} {request.ref} running: translation=queued, fingerprinting=queued', out)
        links = {link.service_key: link for link in ServiceLink.objects.all()}
        self.assertEqual({key: link.state for key, link in links.items()},
                         {'mobile-notary': 'created', 'translation': 'created', 'fingerprinting': 'created'})
        self.assertEqual((links['translation'].trigger, links['translation'].reason), ('backfill', 'requested'))
        self.assertEqual(self.creates('Notary_Services'), [])
        self.assertEqual((len(self.creates('Translation_Services')), len(self.creates('FINGERPRINT_SERVICES'))), (1, 1))

        again = self.command('--refs', quote.reference, '--include-test', '--apply')

        self.assertIn(f'{quote.reference} create: - · skip: mobile-notary (already created), '
                      'translation (already created), fingerprinting (already created)', again)
        self.assertEqual(EngineRequest.objects.count(), 1)
        self.assertEqual(ServiceLink.objects.count(), 3)

    def test_decisions_dismissals_and_modules_are_respected(self):
        quote = quote_with('mobile-notary', 'office-notary', 'apostille', 'translation', intake_mode='primary')
        self.gaql_record(quote)
        make_link(quote, 'mobile-notary', state='needs_decision')
        make_link(quote, 'apostille', state='dismissed')

        out = self.command('--refs', quote.reference, '--include-test')

        self.assertIn(f'{quote.reference} create: translation · skip: mobile-notary (needs a decision), '
                      'office-notary (same Zoho module as mobile-notary), apostille (dismissed)', out)

    def test_selection_leaves_out_test_suspect_and_unknown(self):
        real = self.half_done_quote()
        suspect = self.half_done_quote(spam_status='suspect', zoho_record_id='6686316000099999999')

        out = self.command('--refs', real.reference, suspect.reference, 'Q-000000')

        self.assertIn(f'{real.reference} left out: test quote (use --include-test)', out)
        self.assertIn('Q-000000 not found', out)
        out = self.command('--refs', suspect.reference, '--include-test')
        self.assertIn(f'{suspect.reference} left out: spam status suspect', out)

        self.assertNoHttp()   # left-out quotes are never read from Zoho
        out = self.command('--since', real.created_at.date().isoformat(), '--include-test')
        self.assertIn(f'{real.reference} create: translation, fingerprinting', out)
        self.assertNotIn(suspect.reference, out)
        self.assertIn('1 quote(s) left out', out)
        self.assertEqual(self.zoho_writes(), [])

    def test_refused_without_live_engine_or_selection(self):
        with override_settings(CRM_ENGINE_MODE='dry_run'), self.assertRaises(CommandError):
            self.command('--since', '2026-01-01', '--apply')
        with self.assertRaises(CommandError):
            self.command('--since', 'yesterday')
        with self.assertRaises(CommandError):
            self.command('--include-test')

    def test_apply_takes_refs_only(self):
        quote = self.half_done_quote()

        with self.assertRaisesMessage(CommandError, '--apply takes --refs only'):
            self.command('--since', quote.created_at.date().isoformat(), '--include-test', '--apply')

        self.assertEqual(ServiceLink.objects.count(), 1)
        self.assertFalse(EngineRequest.objects.exists())
        self.assertNoHttp()


class CreatePendingZohoChecksTests(EngineTestCase):
    """The command reads the GAQL record and the client's records before it plans a create (review findings)."""

    def command(self, *args) -> str:
        out = io.StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command('quote_create_pending', *args, stdout=out)
        return out.getvalue()

    def half_done_quote(self, *, days_old: int = 0, **gaql_fields):
        """A `primary` quote, `days_old` days old: notary created at intake, translation left for its button."""
        quote = quote_with('mobile-notary', 'translation', intake_mode='primary')
        if days_old:
            QuoteSubmission.objects.filter(pk=quote.pk).update(created_at=timezone.now() - timedelta(days=days_old))
            quote.refresh_from_db()
        self.gaql_record(quote, **gaql_fields)
        record = self.crm.add('Notary_Services', Name='Notary · intake')
        make_link(quote, 'mobile-notary', state='created', caller='system', trigger='intake',
                  target_record_id=record['id'])
        return quote

    def translation_record(self, quote, *, days_ago: int, stage: str) -> dict:
        moment = (timezone.now() - timedelta(days=days_ago)).isoformat()
        return self.crm.add('Translation_Services', Name='Translation · by hand', Email=quote.email,
                            Translation_Status=stage, Created_Time=moment, Modified_Time=moment)

    def assert_nothing_created(self, quote):
        self.assertEqual(self.creates('Translation_Services'), [])
        self.assertFalse(ServiceLink.objects.filter(service_key='translation').exists())
        self.assertFalse(EngineRequest.objects.exists())

    def test_spam_in_zoho_is_left_out(self):
        for fields in ({'Quote_Status': 'Spam'}, {'GET_A_QUOTE_LEADS': 'Useless/Spam Call Leads'}):
            with self.subTest(**fields):
                quote = self.half_done_quote(**fields)

                out = self.command('--refs', quote.reference, '--include-test', '--apply')

                self.assertIn(f'{quote.reference} left out: marked spam in Zoho', out)
                self.assertIn('0 service(s) to create, 0 sent to the engine; 1 quote(s) left out', out)
                self.assert_nothing_created(quote)
                ServiceLink.objects.all().delete()

    def test_deleted_or_rekeyed_gaql_record_is_left_out(self):
        quote = self.half_done_quote()
        del self.crm.records[GAQL_MODULE][quote.zoho_record_id]

        out = self.command('--refs', quote.reference, '--include-test', '--apply')

        self.assertIn(f'{quote.reference} left out: GAQL record not found in Zoho', out)
        self.assert_nothing_created(quote)

        self.gaql_record(quote, **{KEY_FIELD: ''})
        out = self.command('--refs', quote.reference, '--include-test', '--apply')
        self.assertIn(f'{quote.reference} left out: GAQL record does not hold the key dcmn:qr:{quote.pk}', out)
        self.assert_nothing_created(quote)

    def test_zoho_unavailable_sends_nothing(self):
        quote = self.half_done_quote()
        self.crm.fail[('GET', GAQL_MODULE)].append(FakeResponse(500, {'code': 'INTERNAL_ERROR'}))

        out = self.command('--refs', quote.reference, '--include-test', '--apply')

        self.assertIn(f'{quote.reference} error: Zoho did not answer', out)
        self.assert_nothing_created(quote)

    def test_client_records_since_the_quote_are_not_duplicated(self):
        """Records the engine's adoption misses (closed, or older than INTAKE_CANDIDATE_DAYS): made since the quote
        in any stage, or open at any age."""
        cases = {   # name: (quote age in days, record age in days, record stage)
            'open, 45 days old, after a 60-day-old quote': (60, 45, 'In progress'),
            'completed, 5 days old, after a 60-day-old quote': (60, 5, 'Completed'),
            'open, 40 days before a 60-day-old quote': (60, 100, 'In progress'),
            'open, 45 days old, new quote': (0, 45, 'In progress'),
        }
        for name, (quote_days, days_ago, stage) in cases.items():
            with self.subTest(name):
                quote = self.half_done_quote(days_old=quote_days)
                record = self.translation_record(quote, days_ago=days_ago, stage=stage)

                dry = self.command('--refs', quote.reference, '--include-test')
                out = self.command('--refs', quote.reference, '--include-test', '--apply')

                skip = (f"translation (client has Translation_Services record {record['id']}, open or made since "
                        'the quote: check it, then use the Create button)')
                self.assertIn(f'{quote.reference} create: - · skip: mobile-notary (already created), {skip}', dry)
                self.assertIn(skip, out)
                self.assert_nothing_created(quote)
                ServiceLink.objects.all().delete()
                self.crm.records['Translation_Services'].clear()

    def test_an_fbi_request_looks_in_the_fbi_pipeline_too(self):
        quote = quote_with('fbi', intake_mode='primary')
        self.gaql_record(quote)
        deal = self.crm.add('Deals', Deal_Name='FBI · by hand', Email_1=quote.email, Stage='In progress',
                            Created_Time=timezone.now().isoformat())
        out = self.command('--refs', quote.reference, '--include-test')
        self.assertIn(f"{quote.reference} create: -", out)
        self.assertIn(f"client has Deals record {deal['id']}", out)

    def test_closed_earlier_orders_do_not_stop_the_create(self):
        quote = self.half_done_quote(days_old=60)
        self.translation_record(quote, days_ago=70, stage='Completed')    # earlier orders, closed before the quote
        self.translation_record(quote, days_ago=200, stage='Cancelled')
        self.crm.add('Translation_Services', Name='Translation · this quote', Email=quote.email,
                     Translation_Status='In progress', **{KEY_FIELD: f'dcmn:qr:{quote.pk}:translation'})

        out = self.command('--refs', quote.reference, '--include-test', '--apply')

        self.assertIn(f'{quote.reference} create: translation · skip: mobile-notary (already created)', out)
        link = ServiceLink.objects.get(service_key='translation')
        self.assertEqual((link.state, link.origin), ('adopted', 'adopted_key'))   # the engine adopts its own key
        self.assertEqual(self.creates('Translation_Services'), [])

    def test_apply_passes_the_record_it_read_to_the_engine(self):
        quote = self.half_done_quote()

        out = self.command('--refs', quote.reference, '--include-test', '--apply')

        request = EngineRequest.objects.get()
        self.assertIn(f'{quote.reference} {request.ref} running: translation=queued', out)
        self.assertEqual(ServiceLink.objects.get(service_key='translation').state, 'created')
        self.assertEqual(len(self.creates('Translation_Services')), 1)
        gaql_reads = [call for call in self.http.calls
                      if call.method == 'GET' and call.url.endswith(f'/{GAQL_MODULE}/{quote.zoho_record_id}')]
        self.assertEqual(len(gaql_reads), 1)   # read once by the command, not again by the engine


class RerunAfterDismissalTests(EngineTestCase):
    """The admin "Re-run intake" never undoes a manager's dismissal (review finding)."""

    def rerun(self, quote):
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(pipeline.rerun_intake(quote))

    def scenario(self, mode: str, *keys):
        quote = quote_with(*keys, intake_mode=mode)
        self.gaql_record(quote)
        return quote

    def test_dismissed_service_stays_dismissed_in_every_mode(self):
        for mode in ('primary', 'all'):
            with self.subTest(mode=mode):
                quote = self.scenario(mode, 'apostille', 'translation')
                record = self.crm.add('Apostille_Services', Name='Apostille · intake')
                make_link(quote, 'apostille', state='created', caller='system', trigger='intake',
                          target_record_id=record['id'])
                make_link(quote, 'translation', state='dismissed')

                self.rerun(quote)

                links = {link.service_key: link.state for link in ServiceLink.objects.filter(quote=quote)}
                self.assertEqual(links, {'apostille': 'created', 'translation': 'dismissed'})
                self.assertEqual(self.creates('Translation_Services'), [])
                self.assertEqual(self.creates('Apostille_Services'), [])

    def test_rerun_retries_a_failed_service_and_keeps_the_dismissal(self):
        quote = self.scenario('all', 'mobile-notary', 'translation', 'fingerprinting')
        make_link(quote, 'mobile-notary', state='failed', last_error_code='INTERNAL')
        make_link(quote, 'translation', state='dismissed')

        self.rerun(quote)

        links = {link.service_key: link.state for link in ServiceLink.objects.filter(quote=quote)}
        self.assertEqual(links, {'mobile-notary': 'created', 'translation': 'dismissed', 'fingerprinting': 'created'})
        self.assertEqual(EngineRequest.objects.get().services_requested, ['mobile-notary', 'fingerprinting'])
        self.assertEqual(self.creates('Translation_Services'), [])

    def test_dismissed_link_keeps_its_module(self):
        quote = self.scenario('all', 'mobile-notary', 'office-notary', 'translation')
        make_link(quote, 'mobile-notary', state='dismissed')

        self.assertEqual(plan_services(quote, INTAKE_LEFT_ALONE),
                         (['translation'], [('mobile-notary', 'dismissed'),
                                          ('office-notary', 'same Zoho module as mobile-notary')]))
        self.rerun(quote)

        self.assertEqual(self.creates('Notary_Services'), [])
        self.assertEqual(len(self.creates('Translation_Services')), 1)

    def test_created_link_holds_its_module_before_a_failed_one(self):
        quote = self.scenario('all', 'office-notary', 'mobile-notary')
        make_link(quote, 'office-notary', state='failed')
        make_link(quote, 'mobile-notary', state='created', target_record_id='7100000000000000099')

        self.assertEqual(intake_services(quote), ['mobile-notary'])

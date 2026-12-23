"""Canonical sources (DESIGN §7.2): qr / form / rel keys, requested services, the allow-list."""

from unittest.mock import patch

from django.test import override_settings

from crm import sources
from crm.facts import SOURCE_FIELD_MAPS
from crm.models import ServiceSignal
from crm.registry import stage_kind
from crm.sources import SourceNotAllowed, SourceNotFound, SourceRef
from crm.tests.support import GAQL_ID, EngineTestCase, saved_quote
from crm.zoho import KEY_FIELD
from quotes.models import GAQL_MODULE


class ResolveTests(EngineTestCase):
    def test_qr_key_resolves_to_quote(self):
        quote = saved_quote('v5_success')
        self.gaql_record(quote)

        source = sources.resolve(GAQL_MODULE, GAQL_ID)

        self.assertEqual((source.kind, source.key, source.module, source.record_id),
                         ('quote', f'qr:{quote.pk}', GAQL_MODULE, GAQL_ID))
        self.assertEqual(source.requested, ['apostille', 'translation'])
        self.assertEqual(source.ref_label, quote.reference)
        self.assertEqual(source.quote, quote)
        self.assertEqual(source.record[KEY_FIELD], f'dcmn:qr:{quote.pk}')
        self.assertEqual(len(self.http.calls), 1)   # one GET, Django's own token

    def test_form_key_resolves_to_form_source(self):
        record = self.crm.add('Apostille_Services', **{KEY_FIELD: 'dcmn:apostille:943', 'Client_Name': 'ZZ TEST'})
        ServiceSignal.objects.create(dedupe_key='translation_requested:form:apostille:943:translation',
                                     kind='translation_requested', source_kind='form',
                                     source_key='form:apostille:943', service_key='translation')

        with override_settings(CRM_SOURCES_ALLOWED=[GAQL_MODULE, 'Apostille_Services']), \
                patch.dict(SOURCE_FIELD_MAPS, {'Apostille_Services': {'client_name': 'Client_Name'}}):
            source = sources.resolve('Apostille_Services', record['id'])
            facts = sources.facts_for(source, 'translation')

        self.assertEqual((source.kind, source.key), ('form', 'form:apostille:943'))
        self.assertEqual(source.form_order, ('apostille', 943))
        self.assertEqual(source.requested, ['translation'])
        self.assertEqual(source.ref_label, 'Apostille order #943')
        self.assertEqual(facts.source['ref_label'], 'Apostille order #943')

    def test_legacy_gaql_bucket_maps_requested_service(self):
        cases = {'Apostille Service': ['apostille'], 'Notary Service': ['notary'],
                 'Translation Service': ['translation'], 'Embassy Legalization Services': ['embassy'],
                 'I-9 Employment Verification Services': ['i9'], 'Fingerprinting Services': ['fingerprinting'],
                 'Web Quote Request': [], 'Phone Call Leads': []}
        for bucket, requested in cases.items():
            with self.subTest(bucket=bucket):
                record = self.crm.add(GAQL_MODULE, **{KEY_FIELD: 'dcmn:quote:12', 'GET_A_QUOTE_LEADS': bucket})
                source = sources.resolve(GAQL_MODULE, record['id'])
                self.assertEqual((source.kind, source.key), ('zoho', f'rel:gaql:{record["id"]}'))
                self.assertEqual(source.requested, requested)
                self.assertEqual(source.ref_label, 'Get A Quote record')
        # A record without any key, and a qr key whose quote is not in Django, are legacy sources too.
        bare = self.crm.add(GAQL_MODULE, GET_A_QUOTE_LEADS='Apostille Service')
        self.assertEqual(sources.resolve(GAQL_MODULE, bare['id']).key, f'rel:gaql:{bare["id"]}')
        orphan = self.crm.add(GAQL_MODULE, **{KEY_FIELD: 'dcmn:qr:999999'})
        self.assertEqual(sources.resolve(GAQL_MODULE, orphan['id']).kind, 'zoho')

    def test_module_not_allowed_raises(self):
        with self.assertRaises(SourceNotAllowed):
            sources.resolve('Deals', '6686316000012345678')
        with override_settings(CRM_SOURCES_ALLOWED=[GAQL_MODULE, 'Contacts']), self.assertRaises(SourceNotAllowed):
            sources.resolve('Contacts', '6686316000012345678')    # allowed, but no SOURCE_FIELD_MAPS row
        with override_settings(CRM_SOURCES_ALLOWED=[]), self.assertRaises(SourceNotAllowed):
            sources.resolve(GAQL_MODULE, GAQL_ID)
        self.assertNoHttp()
        with self.assertRaises(SourceNotFound):
            sources.resolve(GAQL_MODULE, '6686316000000000404')

    @override_settings(CRM_SOURCES_ALLOWED=[GAQL_MODULE, 'Deals', 'Leads'])
    def test_deal_and_lead_sources_resolve(self):
        deal = self.crm.add('Deals', Name1='ZZ TEST Deal', Translation_Source_Language='Spanish')
        lead = self.crm.add('Leads', Full_Name='ZZ TEST Lead', Email='zz-lead@example.com')
        cases = {'Deals': (deal, 'deal', 'Potentials', 'ZZ TEST Deal'),
                 'Leads': (lead, 'lead', 'Leads', 'ZZ TEST Lead')}
        for module, (record, code, tab, name) in cases.items():
            with self.subTest(module=module):
                source = sources.resolve(module, record['id'])
                facts = sources.facts_for(source, 'translation')

                self.assertEqual((source.kind, source.key, source.ref_label, source.requested),
                                 ('zoho', f'rel:{code}:{record["id"]}', module, []))
                self.assertEqual(source.url, f'https://crm.zoho.com/crm/org882204370/tab/{tab}/{record["id"]}')
                self.assertTrue(sources.is_test(source))
                self.assertEqual((facts.client['name'], facts.source['key'], facts.source['ref_label']),
                                 (name, source.key, module))
        self.assertEqual(facts.client['email'], 'zz-lead@example.com')

    def test_new_source_modules_are_refused_until_allowed(self):
        for module in ('Apostille_Services', 'Embassy_Legalization', 'Deals', 'Triple_Seal_Apostilles',
                       'FINGERPRINT_SERVICES', 'Notary_Services', 'Leads'):
            with self.subTest(module=module):
                self.assertIn(module, SOURCE_FIELD_MAPS)
                with self.assertRaises(SourceNotAllowed):
                    sources.resolve(module, '6686316000012345678')
        self.assertNoHttp()

    def test_stage_kind_of_each_source_module(self):
        """A rel key's module code picks the stage column: Leads shares the GAQL one, Deals has its own."""
        expected = {GAQL_MODULE: 'gaql', 'Leads': 'gaql', 'Deals': 'deal', 'Apostille_Services': 'service',
                    'Embassy_Legalization': 'service', 'Triple_Seal_Apostilles': 'service',
                    'FINGERPRINT_SERVICES': 'service', 'Notary_Services': 'service',
                    'Translation_Services': 'service', 'I_9_Verification': 'service'}
        self.assertEqual(set(expected), set(SOURCE_FIELD_MAPS))
        for module, kind in expected.items():
            with self.subTest(module=module):
                self.assertEqual(stage_kind('zoho', f'rel:{sources.MODULE_CODES[module]}:1'), kind)

    def test_is_test_unwraps_a_lookup_client_name(self):
        for name, expected in (('ZZ TEST Print', True), ('Jane Client', False)):
            with self.subTest(name=name):
                record = {'id': '1', 'Client_Name': {'name': name, 'id': '6686316000000900001'}}
                source = SourceRef('zoho', 'rel:fpr:1', 'FINGERPRINT_SERVICES', '1', '', 'FINGERPRINT SERVICES', [],
                                   record)
                self.assertIs(sources.is_test(source), expected)

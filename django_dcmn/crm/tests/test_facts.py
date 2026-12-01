"""Facts (DESIGN §7.2): one normalised view of a v5 quote, a Zoho record or a legacy form order; no HTTP."""

from crm import schema
from crm.facts import SOURCE_FIELD_MAPS, from_form_order, from_quote, from_zoho_record
from crm.models import ServiceSignal
from crm.registry import REGISTRY, build
from crm.tests.support import CONTACT_ID, GAQL_ID, EngineTestCase, saved_quote
from crm.tests.test_registry import metadata
from crm.tests.test_schema_command import baseline_fields
from quotes.models import GAQL_MODULE

ATTRIBUTION_ID = '6686316000000800001'


class FactsTests(EngineTestCase):
    def test_from_quote_client_source_quote_and_typed(self):
        quote = saved_quote('v5_success', zoho_attribution_id='6686316000000800001')

        facts = from_quote(quote, quote.lines.get(service_key='apostille'))

        self.assertEqual(facts.client, {'name': 'Maria Fernández', 'email': 'maria@example.com',
                                        'phone_e164': '+12025550147', 'phone_raw': quote.phone_raw,
                                        'contact_id': CONTACT_ID, 'address': None})
        self.assertEqual(facts.attribution_id, '6686316000000800001')
        self.assertEqual(facts.source, {
            'kind': 'quote', 'key': f'qr:{quote.pk}', 'module': GAQL_MODULE, 'id': GAQL_ID,
            'url': f'https://crm.zoho.com/crm/org882204370/tab/CustomModule7/{GAQL_ID}', 'ref_label': quote.reference,
            'is_test': False})
        self.assertEqual((facts.quote['n_services'], facts.quote['services_label']), (2, 'Apostille + Translation'))
        self.assertEqual(facts.line['service_key'], 'apostille')
        self.assertEqual(facts.line['addons'], ['translation'])
        self.assertEqual(facts.typed['doc_kind'], 'fbi_report')
        self.assertEqual(facts.typed['doc_label'], 'FBI background check')
        self.assertEqual(facts.typed['country_name'], 'Spain')
        # The translation add-on carries the languages of the translation line.
        self.assertTrue(facts.typed['translation_addon'])
        self.assertEqual((facts.typed['lang_from'], facts.typed['lang_to']), ('English', 'Spanish'))
        self.assertEqual(facts.typed['channel_label'], 'WhatsApp (opted in)')
        self.assertEqual(facts.typed['when_label'], 'As soon as possible')
        self.assertNoHttp()

    def test_translation_line_facts(self):
        quote = saved_quote('svc_translation')

        facts = from_quote(quote, quote.lines.get())

        self.assertEqual(facts.typed['translation_kind'], 'certified_digital')
        self.assertEqual(facts.typed['pages'], 4)
        self.assertEqual((facts.typed['lang_from'], facts.typed['lang_to']), ('English', 'Portuguese'))
        self.assertNotIn('translation_addon', facts.typed)

    def test_from_zoho_record_reads_the_field_map(self):
        record = {'id': GAQL_ID, 'Client_Name': '  ZZ TEST   Legacy ', 'Client_Email': 'zz-test@example.com',
                  'Client_Phone': '202 555 0147', 'Client_Address_Location': '1 Example St',
                  'Client_Comments': 'Call me', 'Name_of_Client': {'id': CONTACT_ID, 'name': 'x'},
                  'Attribution_Record': {'id': '66863160000008'}, 'Number_Of_Documents': 3,
                  'Document_Type': 'Diploma', 'Country_of_Use': 'Italy'}

        facts = from_zoho_record(GAQL_MODULE, record)

        self.assertEqual(facts.client, {'name': 'ZZ TEST Legacy', 'email': 'zz-test@example.com', 'phone_e164': None,
                                        'phone_raw': '202 555 0147', 'contact_id': CONTACT_ID,
                                        'address': '1 Example St'})
        self.assertEqual(facts.attribution_id, '66863160000008')
        self.assertEqual(facts.source['key'], f'rel:gaql:{GAQL_ID}')
        self.assertEqual(facts.source['ref_label'], 'Get A Quote record')
        self.assertTrue(facts.source['is_test'])
        self.assertEqual(facts.typed, {'doc_label': 'Diploma', 'country_name': 'Italy', 'count': 3,
                                       'message': 'Call me'})
        with self.assertRaises(KeyError):
            from_zoho_record('Contacts', {'id': '1'})   # not a source module: no field map

    def test_from_form_order_ref_label_and_signal_languages(self):
        signal = ServiceSignal(kind='translation_requested', source_kind='form', source_key='form:apostille:943',
                               service_key='translation', data={'lang_from': 'Spanish', 'lang_to': 'English'})

        facts = from_form_order('apostille', 943, {'id': '1', 'Client_Name': 'ZZ TEST Form'}, signal,
                                module='Apostille_Services')

        self.assertEqual(facts.source['kind'], 'form')
        self.assertEqual(facts.source['key'], 'form:apostille:943')
        self.assertEqual(facts.source['ref_label'], 'Apostille order #943')
        self.assertEqual((facts.typed['lang_from'], facts.typed['lang_to']), ('Spanish', 'English'))

    def test_no_contact_details_line(self):
        facts = from_zoho_record(GAQL_MODULE, {'id': GAQL_ID, 'Client_Name': 'ZZ TEST Nobody'})

        payload = build(REGISTRY['apostille'], facts, source_kind='zoho', key=f'dcmn:rel:gaql:{GAQL_ID}:apostille')

        self.assertIn('No contact details on the source record', payload['Client_Comments'])
        self.assertFalse({'Client_Email', 'Email', 'Phone_Number', 'Client_Contact'} & set(payload))


class SourceFieldMapTests(EngineTestCase):
    """The SOURCE_FIELD_MAPS rows (sprint 14 E1/E4/E5): real API names, lookups unwrapped, languages carried."""

    def test_every_row_names_real_fields(self):
        fields_by_module = metadata()   # the schema cache after ZOHO-SETUP (Translation_* languages included)
        fields_by_module['Leads'] = schema.by_api_name(schema.normalise(baseline_fields('Leads')))   # dump only
        types = {'contact_lookup': 'lookup', 'attribution': 'lookup', 'count': 'integer', 'email': 'email',
                 'lang_from': 'text', 'lang_to': 'text'}
        for module, row in SOURCE_FIELD_MAPS.items():
            for name, api_name in row.items():
                with self.subTest(module=module, name=name):
                    field = fields_by_module[module].get(api_name)
                    self.assertIsNotNone(field, f'{module}.{api_name}')
                    if name in types:
                        self.assertEqual(field['data_type'], types[name])

    def test_rows_per_module(self):
        cases = {
            'Apostille_Services': (
                {'Client_Name': 'ZZ TEST Apo', 'Client_Email': 'zz-apo@example.com', 'Phone_Number': '202 555 0101',
                 'Address': '1 Apo St', 'Client_Comments': 'apo note', 'Client_Contact': {'id': CONTACT_ID},
                 'Attribution_Record': {'id': ATTRIBUTION_ID}, 'Document_Type': 'Diploma', 'Country_of_Use': 'Italy',
                 'Number_of_copies': '3', 'Translation_Source_Language': ' Spanish ',
                 'Translation_Target_Language': 'English'},
                ('ZZ TEST Apo', 'zz-apo@example.com', '202 555 0101', '1 Apo St', CONTACT_ID, ATTRIBUTION_ID),
                {'doc_label': 'Diploma', 'country_name': 'Italy', 'message': 'apo note', 'lang_from': 'Spanish',
                 'lang_to': 'English'}),   # Number_of_copies is text: no count
            'Embassy_Legalization': (
                {'Client_Name': 'ZZ TEST Emb', 'Email': 'zz-emb@example.com', 'Phone': '202 555 0102',
                 'Address': '2 Emb St', 'Client_Comment': 'emb note', 'Client_Contact': {'id': CONTACT_ID},
                 'Document_Type': 'Diploma', 'Country_of_Legalization': 'Qatar'},
                ('ZZ TEST Emb', 'zz-emb@example.com', '202 555 0102', '2 Emb St', CONTACT_ID, None),
                {'doc_label': 'Diploma', 'country_name': 'Qatar', 'message': 'emb note'}),
            'Deals': (
                {'Name1': 'ZZ TEST Deal', 'Email_1': 'zz-deal@example.com', 'Phone': '202 555 0103',
                 'Address': '3 Deal St', 'Client_Comment': 'deal note', 'Client_Contact': {'id': CONTACT_ID},
                 'Attribution_Record': {'id': ATTRIBUTION_ID}, 'Apostille_Document_Type': 'FBI Background Check',
                 'Country_of_Use': 'Spain', 'Translation_Source_Language': 'Spanish',
                 'Translation_Target_Language': 'English'},
                ('ZZ TEST Deal', 'zz-deal@example.com', '202 555 0103', '3 Deal St', CONTACT_ID, ATTRIBUTION_ID),
                {'doc_label': 'FBI Background Check', 'country_name': 'Spain', 'message': 'deal note',
                 'lang_from': 'Spanish', 'lang_to': 'English'}),
            'Triple_Seal_Apostilles': (
                {'Client_Name': 'ZZ TEST Seal', 'Client_Email': 'zz-tsa@example.com', 'Client_Phone': '202 555 0104',
                 'Client_Address': '4 Seal St', 'Client_Notes_Comments': 'tsa note', 'Number_of_Copies': 2,
                 'Translation_Target_Language': 'French'},
                ('ZZ TEST Seal', 'zz-tsa@example.com', '202 555 0104', '4 Seal St', None, None),
                {'count': 2, 'message': 'tsa note', 'lang_to': 'French'}),
            'FINGERPRINT_SERVICES': (
                {'Client_Name': {'name': ' ZZ TEST  Print ', 'id': CONTACT_ID}, 'Email': 'zz-fpr@example.com',
                 'Phone': '202 555 0105', 'Service_Address_for_mobile': '5 Print St', 'Client_Comment': 'fpr note',
                 'Number_of_Cards': 3, 'Translation_Source_Language': 'Arabic'},
                ('ZZ TEST Print', 'zz-fpr@example.com', '202 555 0105', '5 Print St', CONTACT_ID, None),
                {'count': 3, 'message': 'fpr note', 'lang_from': 'Arabic'}),
            'Notary_Services': (
                {'Client_Name': {'name': 'ZZ TEST Notary', 'id': CONTACT_ID}, 'Client_Email': 'zz-nty@example.com',
                 'Client_Phone_Number': '202 555 0106', 'Client_Address_Location': '6 Notary St',
                 'Client_Comments': 'nty note', 'Attribution_Record': {'id': ATTRIBUTION_ID},
                 'Document_Type': 'Power of Attorney', 'Translation_Source_Language': 'Spanish'},   # not mapped
                ('ZZ TEST Notary', 'zz-nty@example.com', '202 555 0106', '6 Notary St', CONTACT_ID, ATTRIBUTION_ID),
                {'doc_label': 'Power of Attorney', 'message': 'nty note'}),
            'Leads': (
                {'Full_Name': 'ZZ TEST Lead', 'Email': 'zz-lead@example.com', 'Phone': '202 555 0107',
                 'Street': '7 Lead St', 'Description': 'lead note', 'Country': 'Peru'},
                ('ZZ TEST Lead', 'zz-lead@example.com', '202 555 0107', '7 Lead St', None, None),
                {'country_name': 'Peru', 'message': 'lead note'}),
        }
        for module, (record, client, typed) in cases.items():
            with self.subTest(module=module):
                facts = from_zoho_record(module, {'id': '6686316000077700001', **record}, key='rel:x:1',
                                         ref_label=module.replace('_', ' '))

                self.assertEqual((facts.client['name'], facts.client['email'], facts.client['phone_raw'],
                                  facts.client['address'], facts.client['contact_id'], facts.attribution_id), client)
                self.assertEqual(facts.typed, typed)
                self.assertTrue(facts.source['is_test'])
                self.assertTrue(facts.source['url'].endswith('/6686316000077700001'))
        self.assertNoHttp()

    def test_deal_source_add_translation_carries_its_languages(self):
        record = {'id': '6686316000077700002', 'Name1': 'ZZ TEST Deal', 'Email_1': 'zz-deal@example.com',
                  'Translation_Source_Language': 'Spanish', 'Translation_Target_Language': 'English'}
        facts = from_zoho_record('Deals', record, key=f'rel:deal:{record["id"]}', ref_label='Deals')

        payload = build(REGISTRY['translation'], facts, source_kind='zoho',
                        key=f'dcmn:rel:deal:{record["id"]}:translation')

        self.assertEqual(payload['Languages'], 'Spanish → English')
        self.assertEqual(payload['Translation_Status'], 'FROM FBI TRANSLATION REQUETS')
        apostille = build(REGISTRY['apostille'], facts, source_kind='zoho',
                          key=f'dcmn:rel:deal:{record["id"]}:apostille')
        self.assertEqual(apostille[REGISTRY['apostille'].stage_field], 'FBI - Federal Apostille Requests')

    def test_source_languages_only_reach_add_translation(self):
        """E3: a source record's languages fill Languages of "Add translation" and nothing on the other targets."""
        record = {'id': '6686316000077700003', 'Client_Name': 'ZZ TEST Apostille', 'Client_Email': 'zz-apo@example.com',
                  'Translation_Source_Language': 'English', 'Translation_Target_Language': 'Spanish'}
        facts = from_zoho_record('Apostille_Services', record, key=f'rel:apo:{record["id"]}',
                                 ref_label='Apostille Services')
        language_fields = {'Translation_Required', 'Translation_Source_Language', 'Translation_Target_Language',
                           'Translated_Language'}

        for key in ('apostille', 'embassy', 'fbi-apostille-deal'):
            with self.subTest(key=key):
                payload = build(REGISTRY[key], facts, source_kind='zoho', key=f'dcmn:rel:apo:{record["id"]}:{key}')
                self.assertEqual(language_fields & payload.keys(), set())
        payload = build(REGISTRY['translation'], facts, source_kind='zoho',
                        key=f'dcmn:rel:apo:{record["id"]}:translation')
        self.assertEqual((payload['Languages'], payload['Translation_Status']),
                         ('English → Spanish', 'Client Placed Request'))

    def test_form_signal_languages_win_over_the_record(self):
        record = {'id': '1', 'Client_Name': 'ZZ TEST Form', 'Translation_Source_Language': 'French',
                  'Translation_Target_Language': 'English'}
        signal = ServiceSignal(kind='translation_requested', source_kind='form', source_key='form:apostille:944',
                               service_key='translation', data={'lang_from': 'Spanish'})

        from_record = from_form_order('apostille', 944, record, None, module='Apostille_Services')
        from_signal = from_form_order('apostille', 944, record, signal, module='Apostille_Services')

        self.assertEqual((from_record.typed['lang_from'], from_record.typed['lang_to']), ('French', 'English'))
        self.assertEqual((from_signal.typed['lang_from'], from_signal.typed['lang_to']), ('Spanish', 'English'))

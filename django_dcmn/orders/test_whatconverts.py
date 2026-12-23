"""WhatConverts phone-call webhook: payloads that are not shaped as documented must still be saved and synced.

Production sent lead_analysis as a list (and null fields) and the parse raised, so the webhook answered 500
and the call never reached Zoho.
"""
import copy
import json
from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from .models import PhoneCallLead, ZohoSyncJob
from .services import whatconverts
from .services.whatconverts import (
    find_duplicate_phone_lead,
    find_matching_order,
    parse_lead_analysis,
    parse_whatconverts_webhook,
    safe_int,
)
from .services.whatconverts_zoho import build_zoho_lead_payload, sync_phone_lead_to_zoho

WEBHOOK_URL = '/api/webhook/whatconverts/'
SUMMARY = 'Client needs an FBI apostille for a job abroad and asked about turnaround.'


def payload(**overrides):
    """A phone call as WhatConverts documents it (Receive Phone Call Data with Webhooks)."""
    data = {
        'trigger': 'new',
        'lead_id': 13451345,
        'lead_type': 'Phone Call',
        'lead_status': 'Unique',
        'lead_analysis': {
            'Keyword Detection': 'buy,quote,test',
            'Lead Summary': SUMMARY,
            'Intent Detection': 'Ready to order',
            'Sentiment Detection': 'Positive',
            'Topic Detection': 'fbi apostille,pricing',
        },
        'spotted_keywords': 'buy,quote',
        'lead_score': 50,
        'date_created': '2016-02-01T14:09:01Z',
        'call_duration': '3 minutes and 22 seconds',
        'call_duration_seconds': 202,
        'play_recording': 'https://app.whatconverts.com/recording/13451345/play',
        'recording': 'https://app.whatconverts.com/recording/13451345/download',
        'contact_name': 'Pat Example',
        'contact_company_name': 'Example Co',
        'contact_email_address': 'pat@example.com',
        'contact_phone_number': '+12025550188',
        'landing_url': 'https://www.dcmobilenotary.com/apostille-fbi',
        'lead_url': 'https://www.dcmobilenotary.com/apostille-fbi-form',
        'lead_source': 'google',
        'lead_medium': 'cpc',
        'lead_campaign': 'fbi apostille',
        'lead_keyword': 'fbi apostille near me',
        'gclid': 'test-gclid',
        'city': 'Washington',
        'state': 'DC',
        'zip': '20001',
        'country': 'US',
        'device_type': 'Smartphone',
        'device_make': 'Apple iPhone',
        'operating_system': 'iOS',
        'browser': 'Safari Mobile',
        'spam': False,
    }
    data.update(overrides)
    return data


class LeadAnalysisShapeTests(SimpleTestCase):
    def assertAnalysis(self, value, summary='', sentiment='', intent=''):
        self.assertEqual(parse_lead_analysis(value),
                         {'lead_summary': summary, 'sentiment': sentiment, 'intent': intent})

    def test_documented_object(self):
        self.assertAnalysis(payload()['lead_analysis'], SUMMARY, 'Positive', 'Ready to order')

    def test_list_of_name_value_objects(self):
        self.assertAnalysis(
            [{'name': 'Lead Summary', 'value': SUMMARY},
             {'name': 'Sentiment Detection', 'value': 'Neutral'},
             {'name': 'Keyword Detection', 'value': 'buy'},
             {'label': 'Intent Detection', 'result': 'Gathering information'}],
            SUMMARY, 'Neutral', 'Gathering information')

    def test_list_of_single_key_objects(self):
        self.assertAnalysis(
            [{'Lead Summary': SUMMARY}, {'Sentiment Detection': 'Negative'}, {'Topic Detection': 'fees'}],
            SUMMARY, 'Negative')

    def test_empty_list_and_empty_values(self):
        self.assertAnalysis([])
        self.assertAnalysis({})
        self.assertAnalysis({'Lead Summary': None, 'Sentiment Detection': ''})

    def test_list_of_strings_and_pairs(self):
        self.assertAnalysis(['Lead Summary: ' + SUMMARY, 'Sentiment Detection: Positive', 'no label here'],
                            SUMMARY, 'Positive')
        self.assertAnalysis([['Intent Detection', 'Book an appointment']], intent='Book an appointment')

    def test_strings(self):
        self.assertAnalysis(json.dumps({'Lead Summary': SUMMARY}), SUMMARY)
        self.assertAnalysis('Lead Summary: ' + SUMMARY + '\nIntent Detection: Order', SUMMARY, intent='Order')
        self.assertAnalysis('free text without any label')
        self.assertAnalysis('[]')
        self.assertAnalysis('')

    def test_none_and_other_types(self):
        for value in (None, 0, 7.5, True):
            self.assertAnalysis(value)

    def test_documented_label_wins_over_alias(self):
        self.assertAnalysis({'Summary': 'short', 'Lead Summary': SUMMARY}, SUMMARY)

    def test_non_text_values_become_text(self):
        self.assertAnalysis({'Lead Summary': ['Needs', 'an apostille'], 'Sentiment Detection': 3},
                            'Needs, an apostille', '3')


class ParseTests(SimpleTestCase):
    def test_documented_payload_is_unchanged(self):
        data = payload()
        before = copy.deepcopy(data)
        parsed = parse_whatconverts_webhook(data)

        self.assertIs(parsed['raw_webhook_data'], data)
        self.assertEqual(data, before)
        self.assertEqual(parsed['whatconverts_lead_id'], '13451345')
        self.assertEqual((parsed['lead_summary'], parsed['sentiment'], parsed['intent']),
                         (SUMMARY, 'Positive', 'Ready to order'))
        self.assertEqual(parsed['spotted_keywords'], 'buy,quote')
        self.assertEqual(parsed['lead_score'], 50)
        self.assertEqual(parsed['call_duration'], 202)
        self.assertEqual(parsed['call_recording_url'], 'https://app.whatconverts.com/recording/13451345/play')
        self.assertEqual((parsed['detected_service'], parsed['zoho_module']), ('fbi', 'Apostille_Services'))
        self.assertEqual(parsed['contact_email'], 'pat@example.com')
        self.assertEqual(parsed['contact_phone'], '+12025550188')
        self.assertEqual(parsed['zip_code'], '20001')
        self.assertEqual(parsed['whatconverts_created_at'], datetime(2016, 2, 1, 14, 9, 1, tzinfo=dt_timezone.utc))

    def test_list_lead_analysis_does_not_raise(self):
        data = payload(lead_analysis=[{'name': 'Lead Summary', 'value': SUMMARY}])
        with self.assertLogs('orders.services.whatconverts', 'WARNING') as logs:
            parsed = parse_whatconverts_webhook(data)
        self.assertEqual(parsed['lead_summary'], SUMMARY)
        self.assertEqual(parsed['sentiment'], '')
        self.assertIs(parsed['raw_webhook_data'], data)
        warning = '\n'.join(logs.output)
        self.assertIn('13451345', warning)
        self.assertIn('lead_analysis=list', warning)
        for pii in ('Pat Example', 'pat@example.com', '2025550188', SUMMARY):
            self.assertNotIn(pii, warning)

    def test_lead_score(self):
        cases = {50: 50, 0: 0, '50': 50, ' 75 ': 75, '50.5': 50, 49.9: 49, 80.0: 80, '': None, 'n/a': None,
                 None: None, True: None, 10 ** 12: None, '1e400': None, 'nan': None}
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(safe_int(raw), expected)
        self.assertIsNone(safe_int([50]))
        self.assertIsNone(safe_int({'score': 50}))
        self.assertEqual(parse_whatconverts_webhook(payload(lead_score='88'))['lead_score'], 88)
        with self.assertLogs('orders.services.whatconverts', 'WARNING'):
            self.assertIsNone(parse_whatconverts_webhook(payload(lead_score=[50]))['lead_score'])

    def test_spotted_keywords_list(self):
        with self.assertLogs('orders.services.whatconverts', 'WARNING') as logs:
            parsed = parse_whatconverts_webhook(payload(spotted_keywords=['apostille', 'fbi', None, '']))
        self.assertIn('spotted_keywords=list', logs.output[0])
        self.assertEqual(parsed['spotted_keywords'], 'apostille, fbi')

    def test_null_and_missing_fields(self):
        data = payload(contact_name=None, landing_url=None, lead_url=None, city=None, lead_status=None,
                       spotted_keywords=None, lead_analysis=None, lead_score=None, date_created=None,
                       play_recording=None, recording=None, call_duration_seconds=None, call_duration=None)
        parsed = parse_whatconverts_webhook(data)
        for field in ('contact_name', 'landing_url', 'lead_url', 'city', 'lead_status', 'spotted_keywords',
                      'lead_summary', 'sentiment', 'intent', 'detected_service', 'zoho_module'):
            self.assertEqual(parsed[field], '', field)
        for field in ('lead_score', 'whatconverts_created_at', 'call_recording_url', 'call_duration'):
            self.assertIsNone(parsed[field], field)
        self.assertEqual(parse_whatconverts_webhook({'lead_id': 7})['contact_phone'], '')

    def test_numbers_and_nul_in_text_fields(self):
        with self.assertLogs('orders.services.whatconverts', 'WARNING') as logs:
            parsed = parse_whatconverts_webhook(payload(zip=20001, contact_phone_number=2025550188,
                                                        contact_name='Pat\x00 Example'))
        self.assertIn('contact_phone_number=int, zip=int', logs.output[0])
        self.assertNotIn('2025550188', logs.output[0])
        self.assertEqual(parsed['zip_code'], '20001')
        self.assertEqual(parsed['contact_phone'], '2025550188')
        self.assertEqual(parsed['contact_name'], 'Pat Example')

    def test_values_longer_than_the_column_are_cut(self):
        long_url = 'https://www.dcmobilenotary.com/apostille-fbi?gclid=' + 'x' * 900
        with self.assertLogs('orders.services.whatconverts', 'WARNING') as logs:
            parsed = parse_whatconverts_webhook(payload(
                landing_url=long_url, lead_url=long_url, spotted_keywords='k,' * 400,
                lead_analysis={'Sentiment Detection': 'The caller was calm, then upset about the price. ' * 3,
                               'Lead Summary': 'S' * 5000}))
        self.assertEqual(len(parsed['landing_url']), 500)
        self.assertEqual(len(parsed['lead_url']), 500)
        self.assertEqual(len(parsed['spotted_keywords']), 500)
        self.assertEqual(len(parsed['sentiment']), 50)
        self.assertEqual(len(parsed['lead_summary']), 5000)   # TextField: no limit
        self.assertEqual(parsed['detected_service'], 'fbi')
        self.assertIn('WhatConverts lead 13451345: landing_url cut from', '\n'.join(logs.output))

    def test_date_formats(self):
        utc = dt_timezone.utc
        moment = datetime(2026, 12, 11, 15, 30, tzinfo=utc)
        cases = [
            ('2026-12-11T15:30:00Z', moment),
            ('2026-12-11T10:30:00-05:00', moment),
            ('2026-12-11 15:30:00', moment),
            ('2026-12-11 15:30:00 UTC', moment),
            ('12/11/2026 3:30 PM', moment),
            (1797003000, moment),
            ('1797003000000', moment),
            ('yesterday', None),
            ('2026-02-30T10:00:00Z', None),
            ('', None),
            (None, None),
            (['2026-12-11'], None),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(whatconverts._parse_created_at(raw), expected)

    def test_parse_failure_still_returns_the_call(self):
        data = payload(lead_analysis=[1, 2])
        with patch.object(whatconverts, 'parse_lead_analysis', side_effect=RuntimeError('boom')), \
                self.assertLogs('orders.services.whatconverts', 'WARNING') as logs:
            parsed = parse_whatconverts_webhook(data)
        self.assertEqual(parsed['whatconverts_lead_id'], '13451345')
        self.assertEqual((parsed['contact_name'], parsed['contact_phone']), ('Pat Example', '+12025550188'))
        self.assertIs(parsed['raw_webhook_data'], data)
        warning = '\n'.join(logs.output)
        self.assertIn('WhatConverts lead 13451345: parse failed (RuntimeError', warning)
        self.assertNotIn('Pat Example', warning)


class MatchingTests(TestCase):
    def test_phone_without_usable_digits_matches_nothing(self):
        PhoneCallLead.objects.create(whatconverts_lead_id='wc-1', contact_phone='+12025550188',
                                     detected_service='fbi', raw_webhook_data={})
        for phone in ('Restricted', '+1', '555-01'):
            with self.subTest(phone=phone):
                self.assertIsNone(find_duplicate_phone_lead(phone=phone, email='', service_type='fbi'))
                self.assertIsNone(find_matching_order(phone=phone, email='', service_type='fbi'))
        self.assertIsNotNone(find_duplicate_phone_lead(phone='(202) 555-0188', service_type='fbi'))


class WebhookTests(TestCase):
    def post(self, data):
        body = data if isinstance(data, (str, bytes)) else json.dumps(data)
        with patch('orders.tasks.sync_order_to_zoho_task.delay') as delay, \
                self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(WEBHOOK_URL, data=body, content_type='application/json')
        return response, delay

    def assertQueued(self, response, delay):
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()['status'], 'queued')
        lead = PhoneCallLead.objects.get(pk=response.json()['phone_lead_id'])
        delay.assert_called_once_with(lead.id, 'phone', tracking_id=None)
        self.assertTrue(ZohoSyncJob.objects.filter(order_type='phone', order_id=lead.id).exists())
        return lead

    def test_documented_payload(self):
        lead = self.assertQueued(*self.post(payload()))
        self.assertEqual((lead.lead_summary, lead.sentiment, lead.lead_score), (SUMMARY, 'Positive', 50))

    def test_list_lead_analysis_is_saved_and_queued(self):
        data = payload(lead_analysis=[{'name': 'Lead Summary', 'value': SUMMARY},
                                      {'name': 'Sentiment Detection', 'value': 'Positive'}],
                       spotted_keywords=['apostille', 'fbi'], lead_score='72.0')
        with self.assertLogs('orders.services.whatconverts', 'WARNING') as logs:
            lead = self.assertQueued(*self.post(data))
        self.assertEqual(lead.whatconverts_lead_id, '13451345')
        self.assertEqual((lead.lead_summary, lead.sentiment, lead.intent), (SUMMARY, 'Positive', ''))
        self.assertEqual(lead.spotted_keywords, 'apostille, fbi')
        self.assertEqual(lead.lead_score, 72)
        self.assertEqual(lead.raw_webhook_data, data)
        self.assertNotIn('pat@example.com', '\n'.join(logs.output))

    def test_empty_list_and_nulls_are_saved_and_queued(self):
        with self.assertLogs('orders.services.whatconverts', 'WARNING') as logs:
            lead = self.assertQueued(*self.post(payload(lead_analysis=[], landing_url=None, lead_url=None,
                                                        contact_name=None, lead_score='', date_created='n/a')))
        self.assertIn('lead_analysis=list, date_created=str', logs.output[0])
        self.assertEqual((lead.lead_summary, lead.landing_url, lead.contact_name), ('', '', ''))
        self.assertEqual(lead.zoho_module, '')   # no service: sync falls back to Get_A_Quote_Leads

    def test_string_lead_analysis_is_saved_and_queued(self):
        with self.assertLogs('orders.services.whatconverts', 'WARNING'):
            lead = self.assertQueued(*self.post(payload(lead_analysis='Lead Summary: ' + SUMMARY)))
        self.assertEqual(lead.lead_summary, SUMMARY)

    def test_parse_failure_still_saves_and_queues(self):
        with patch.object(whatconverts, 'parse_lead_analysis', side_effect=RuntimeError('boom')), \
                self.assertLogs('orders.services.whatconverts', 'WARNING'):
            lead = self.assertQueued(*self.post(payload()))
        self.assertEqual(lead.contact_phone, '+12025550188')

    def test_repeat_with_list_analysis_updates_the_same_lead(self):
        first = self.assertQueued(*self.post(payload()))
        with self.assertLogs('orders.services.whatconverts', 'WARNING'):
            response, _ = self.post(payload(trigger='update', lead_analysis=[{'Lead Summary': 'Updated'}]))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['phone_lead_id'], first.id)
        first.refresh_from_db()
        self.assertEqual(first.lead_summary, 'Updated')
        self.assertEqual(PhoneCallLead.objects.count(), 1)

    def test_tracking_and_non_object_bodies(self):
        response, delay = self.post(payload(landing_url='https://www.dcmobilenotary.com/tracking?tid=1'))
        self.assertEqual(response.json()['status'], 'skipped')
        for body in ('[1, 2]', '"text"', b'\xff\xfe{', 'not json'):
            with self.subTest(body=body), self.assertLogs('orders.views.webhooks', 'WARNING'):
                response, delay = self.post(body)
                self.assertEqual(response.status_code, 400)
        delay.assert_not_called()
        self.assertFalse(PhoneCallLead.objects.exists())

    @patch('orders.zoho_sync.get_or_create_contact_id', return_value=None)
    @patch('orders.zoho_sync.update_record_fields', return_value=True)
    @patch('orders.zoho_sync.create_attribution_record', return_value='attr-1')
    @patch('orders.zoho_sync.create_record_idempotently', return_value='lead-1')
    def test_zoho_sync_of_a_lead_from_a_list_payload(self, create_record, create_attribution, *_):
        with self.assertLogs('orders.services.whatconverts', 'WARNING'):
            lead = self.assertQueued(*self.post(payload(
                lead_analysis=[{'name': 'Lead Summary', 'value': SUMMARY}],
                spotted_keywords=['fbi', 'apostille'], lead_score='91')))
        record = build_zoho_lead_payload(lead)
        self.assertTrue(record['Name'].startswith('Apostille (FBI) Phone Lead'))
        self.assertEqual((record['Status'], record['Document_Type']), ('Phone Call Received', 'FBI background check'))
        self.assertIn(f'AI Summary: {SUMMARY}', record['Client_Comments'])
        self.assertIn('Keywords: fbi, apostille', record['Client_Comments'])
        self.assertEqual(record['Rating'], 'Hot')

        self.assertTrue(sync_phone_lead_to_zoho(lead))
        self.assertEqual(create_record.call_args.kwargs['module_name'], 'Apostille_Services')
        lead.refresh_from_db()
        self.assertTrue(lead.zoho_synced)

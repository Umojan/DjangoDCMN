"""The contact address and ZIP: validation, hash and amendments, the area, Zoho texts, the staff email, admin."""

import json
import re

from django.contrib.auth.models import User
from django.core import mail

from crm import schema
from crm.facts import from_quote
from crm.registry import REGISTRY, build
from crm.schema_spec import GAQL
from crm.testing import NoNetworkTestCase
from quotes import contract, emails, gaql, geo, pipeline
from quotes.models import QuoteSubmission
from quotes.render import address_line, comments_text, receipt_text
from quotes.tests.test_contract import enabled, load_fixture, make_body, normalised, post
from quotes.tests.test_emails import staff_messages
from quotes.tests.test_pipeline import PipelineTestCase, v5_quote
from quotes.validation import ContractError, hash_of

ADDRESS = '1500 Example Blvd, Apt 4, Arlington, VA'
HOSTILE = '<script>alert("x")</script> & Co'


def with_address(address=ADDRESS, zip_code='22201', **contact) -> dict:
    return make_body(contact={'address': address, 'zip': zip_code, **contact})


def mobile_notary_body(*, step2_zip: str | None = '20001', **contact) -> dict:
    """The svc_mobile-notary fixture: an older page sends the step-2 ZIP and no contact address."""
    body = load_fixture('svc_mobile-notary')['body']
    body['contact'].update(contact)
    if step2_zip is None:
        del body['services'][0]['answers']['zip']
    else:
        body['services'][0]['answers']['zip'] = step2_zip
    return make_body(contact=body['contact'], services=body['services'])


class AreaTests(NoNetworkTestCase):
    def test_area_boundaries(self):
        for zip_code, area in (
            ('20001', 'DC'), ('20101', 'VA'), ('20202', 'DC'), ('20599', 'DC'), ('20601', 'MD'),
            ('21999', 'MD'), ('22001', 'VA'), ('24699', 'VA'), ('24701', 'other'), ('56901', 'DC'),
            ('99999', 'other'), ('10001', 'other'), ('20001-1234', 'DC'), ('22201-0001', 'VA'),
        ):
            with self.subTest(zip=zip_code):
                self.assertEqual(geo.zip_area(zip_code), area)

    def test_labels_and_no_zip(self):
        self.assertEqual([geo.area_label(z) for z in ('20001', '20601', '22201', '99999')],
                         ['DC', 'Maryland', 'Virginia', 'outside DC, MD and VA'])
        for value in ('', None, '2000', '200011', 'ABCDE', '20001-12', '٢٠٠٠١'):
            with self.subTest(value=value):
                self.assertEqual((geo.zip_area(value), geo.area_label(value)), ('', ''))

    def test_location_text(self):
        self.assertEqual(geo.location_text(ADDRESS, '22201'), f'{ADDRESS}, 22201')
        self.assertEqual(geo.location_text('1 Main St, Arlington, VA 22201', '22201'), '1 Main St, Arlington, VA 22201')
        self.assertEqual(geo.location_text('1 Main St, VA 22201-1234', '22201'), '1 Main St, VA 22201-1234')
        self.assertEqual(geo.location_text('Unit 122201', '22201'), 'Unit 122201, 22201')   # not a whole number
        self.assertEqual(geo.location_text('', '20001-1234'), 'ZIP 20001-1234')
        self.assertEqual(geo.location_text('Calle Mayor 1, Madrid', ''), 'Calle Mayor 1, Madrid')
        self.assertEqual(geo.location_text('', ''), '')
        self.assertEqual(geo.location_text(None, None), '')


class ValidationTests(NoNetworkTestCase):
    def test_absent_null_and_empty_are_blank(self):
        absent = make_body()
        self.assertNotIn('address', absent['contact'])
        for body in (absent, with_address(None, None), with_address('', ''), with_address('   ', '  ')):
            with self.subTest(contact=body['contact'].get('address')):
                core = normalised(body).core
                self.assertEqual((core['address'], core['zip_code']), ('', ''))

    def test_address_cleaned_to_one_line(self):
        core = normalised(with_address('  1 Main St\n  Apt 2\t\x07 Arlington  ')).core
        self.assertEqual(core['address'], '1 Main St Apt 2 Arlington')

        abroad = normalised(with_address('Calle de Alcalá 1, 28014 Madrid, España', None)).core
        self.assertEqual((abroad['address'], abroad['zip_code']), ('Calle de Alcalá 1, 28014 Madrid, España', ''))

    def test_address_up_to_200_characters(self):
        self.assertEqual(len(normalised(with_address('a' * 200)).core['address']), 200)

        with self.assertRaises(ContractError) as raised:
            normalised(with_address('a' * 201))
        self.assertEqual(raised.exception.errors, {'contact.address': ['too_long']})
        self.assertEqual(raised.exception.detail, 'Address must be 200 characters or fewer.')

    def test_zip_and_zip_plus_4_kept_as_typed(self):
        for typed, stored in (('20001', '20001'), (' 22201 ', '22201'), ('20001-1234', '20001-1234')):
            with self.subTest(zip=typed):
                self.assertEqual(normalised(with_address(zip_code=typed)).core['zip_code'], stored)

    def test_invalid_zip(self):
        for typed in ('2000', '200011', 'ABCDE', '20001-12', '20001 1234', '٢٠٠٠١', 'DC 20001'):
            with self.subTest(zip=typed):
                with self.assertRaises(ContractError) as raised:
                    normalised(with_address(zip_code=typed))
                self.assertEqual(raised.exception.errors, {'contact.zip': ['invalid']})
                self.assertEqual(raised.exception.detail, 'Enter a 5-digit ZIP code, like 20001.')

    def test_step2_zip_still_accepted_from_old_pages(self):
        lines = normalised(mobile_notary_body()).lines
        self.assertEqual(lines[0]['answers']['zip'], '20001')


@enabled
class EndpointTests(NoNetworkTestCase):
    def test_saved_on_the_submission(self):
        response = post(self.client, with_address(zip_code='20001-1234'))

        self.assertEqual(response.status_code, 201, response.content)
        quote = QuoteSubmission.objects.get(reference=response.json()['reference'])
        self.assertEqual((quote.address, quote.zip_code), (ADDRESS, '20001-1234'))
        self.assertEqual(quote.raw_payload['contact']['address'], ADDRESS)

    def test_400_with_field_copy(self):
        response = post(self.client, with_address(zip_code='123'))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {'ok': False, 'detail': 'Enter a 5-digit ZIP code, like 20001.',
                                           'errors': {'contact.zip': ['invalid']}})
        self.assertEqual(QuoteSubmission.objects.count(), 0)

        response = post(self.client, with_address('x' * 201, 'nope'))
        self.assertEqual(response.json()['errors'], {'contact.address': ['too_long'], 'contact.zip': ['invalid']})
        self.assertEqual(response.json()['detail'], 'Address must be 200 characters or fewer.')


@enabled
class HashAndAmendmentTests(NoNetworkTestCase):
    def test_hash_without_address_is_unchanged(self):
        """A body without address or ZIP hashes exactly as before the fields existed (soft dedupe across deploy)."""
        body = make_body()
        nq = normalised(body)
        core = nq.core
        before = {
            'contact': {'full_name': core['full_name'].casefold(), 'email': core['email_normalized'],
                        'phone': re.sub(r'\D', '', core['phone_raw']), 'preferred_channel': core['preferred_channel'],
                        'when': core['when'], 'deadline': None},
            'message': core['message'],
            'services': [{'service': line['service_key'], 'answers': line['answers']} for line in nq.lines],
        }
        self.assertEqual(nq.core_hash, hash_of(before))

    def test_address_and_zip_change_the_hash(self):
        body = make_body()
        hashes = {normalised({**body, 'contact': {**body['contact'], **extra}}).core_hash for extra in (
            {}, {'address': ADDRESS}, {'zip': '22201'}, {'address': ADDRESS, 'zip': '22201'},
            {'address': ADDRESS, 'zip': '22202'},
        )}
        self.assertEqual(len(hashes), 5)

    def test_resubmission_with_new_address_is_an_amendment(self):
        body = make_body()
        reference = post(self.client, body).json()['reference']

        again = post(self.client, {**body, 'contact': {**body['contact'], 'address': ADDRESS, 'zip': '22201'}})

        self.assertEqual((again.status_code, again.json()['reference']), (200, reference))
        quote = QuoteSubmission.objects.get()
        (amendment,) = quote.amendments
        self.assertEqual(amendment['changed'], ['contact.address', 'contact.zip'])
        self.assertEqual((quote.address, quote.zip_code), ('', ''))          # the first version stands
        text = pipeline.amendment_text(quote, amendment)
        self.assertIn(f'contact.address: {ADDRESS}', text)
        self.assertIn('contact.zip: 22201', text)

    def test_removed_address_is_a_change(self):
        body = with_address()
        post(self.client, body)

        post(self.client, {**body, 'contact': {**body['contact'], 'address': None}})

        (amendment,) = QuoteSubmission.objects.get().amendments
        self.assertEqual(amendment['changed'], ['contact.address'])


class GaqlTests(PipelineTestCase):
    def test_address_and_zip(self):
        record = gaql.build_gaql_record(v5_quote(with_address()))
        self.assertEqual(record['Client_Address_Location'], f'{ADDRESS}, 22201')

    def test_zip_already_in_address(self):
        quote = v5_quote(with_address('1 Main St, Arlington, VA 22201', '22201'))
        self.assertEqual(gaql.build_gaql_record(quote)['Client_Address_Location'], '1 Main St, Arlington, VA 22201')

    def test_zip_only_and_address_only(self):
        self.assertEqual(gaql.build_gaql_record(v5_quote(with_address('', '20001-1234')))['Client_Address_Location'],
                         'ZIP 20001-1234')
        self.assertEqual(gaql.build_gaql_record(v5_quote(with_address(ADDRESS, None)))['Client_Address_Location'],
                         ADDRESS)
        self.assertNotIn('Client_Address_Location', gaql.build_gaql_record(v5_quote()))

    def test_mobile_notary_step2_zip_only_without_contact_location(self):
        old_page = v5_quote(mobile_notary_body())
        self.assertEqual(gaql.build_gaql_record(old_page)['Client_Address_Location'], 'ZIP 20001')

        both = v5_quote(mobile_notary_body(address=ADDRESS, zip='22201'))
        self.assertEqual(gaql.build_gaql_record(both)['Client_Address_Location'], f'{ADDRESS}, 22201')

        new_page = v5_quote(mobile_notary_body(step2_zip=None, zip='20002'))
        self.assertEqual(gaql.build_gaql_record(new_page)['Client_Address_Location'], 'ZIP 20002')

    def test_length_within_the_zoho_field(self):
        quote = v5_quote(with_address('A' * 200, '20001-1234'))
        limit = schema.get_fields(GAQL)['Client_Address_Location']['length']

        record = gaql.build_gaql_record(quote)
        guarded = gaql.guarded_record(quote)

        self.assertEqual(limit, 255)
        self.assertEqual(record['Client_Address_Location'], f'{"A" * 200}, 20001-1234')
        self.assertEqual(guarded.payload['Client_Address_Location'], record['Client_Address_Location'])
        self.assertEqual(guarded.dropped, [])
        long = QuoteSubmission(address='B' * 300, zip_code='22201')        # never from the endpoint; still capped
        self.assertEqual(len(gaql.client_location(long)), gaql.TEXT_MAX)


class CrmFactsTests(PipelineTestCase):
    def test_facts_address_is_the_gaql_location(self):
        quote = v5_quote(with_address())

        facts = from_quote(quote, quote.lines.get(service_key='apostille'))

        self.assertEqual(facts.client['address'], f'{ADDRESS}, 22201')
        payload = build(REGISTRY['apostille'], facts, source_kind='quote', key=f'dcmn:qr:{quote.pk}:apostille')
        self.assertEqual(payload['Address'], f'{ADDRESS}, 22201')

    def test_no_contact_location_is_none_and_mobile_falls_back(self):
        quote = v5_quote()
        self.assertIsNone(from_quote(quote, quote.lines.first()).client['address'])

        old_page = v5_quote(mobile_notary_body())
        facts = from_quote(old_page, old_page.lines.get())
        self.assertIsNone(facts.client['address'])
        payload = build(REGISTRY['mobile-notary'], facts, source_kind='quote', key='dcmn:qr:1:mobile-notary')
        self.assertEqual(payload['Client_Address_Location'], 'ZIP 20001')

    def test_mobile_notary_gets_the_contact_location(self):
        quote = v5_quote(mobile_notary_body(address=ADDRESS, zip='22201'))

        facts = from_quote(quote, quote.lines.get())
        payload = build(REGISTRY['mobile-notary'], facts, source_kind='quote', key='dcmn:qr:1:mobile-notary')

        self.assertEqual(payload['Client_Address_Location'], f'{ADDRESS}, 22201')

        zip_only = v5_quote(mobile_notary_body(zip='20002'))
        facts = from_quote(zip_only, zip_only.lines.get())
        payload = build(REGISTRY['mobile-notary'], facts, source_kind='quote', key='dcmn:qr:2:mobile-notary')
        self.assertEqual(payload['Client_Address_Location'], 'ZIP 20002')

    def test_module_without_address_field_gets_it_in_comments(self):
        body = load_fixture('svc_fingerprinting')['body']
        quote = v5_quote(make_body(contact={**body['contact'], 'address': ADDRESS, 'zip': '22201'},
                                   services=body['services']))
        spec = REGISTRY['fingerprinting']

        payload = build(spec, from_quote(quote, quote.lines.get()), source_kind='quote', key='dcmn:qr:1:fp')

        self.assertIsNone(spec.client.address)
        self.assertIn(f'Address: {ADDRESS}, 22201', payload[spec.client.comments].splitlines())
        apostille = v5_quote(with_address())
        payload = build(REGISTRY['apostille'], from_quote(apostille, apostille.lines.get(service_key='apostille')),
                        source_kind='quote', key='dcmn:qr:2:apostille')
        self.assertNotIn('Address:', payload[REGISTRY['apostille'].client.comments])   # written to Address


class TextsTests(NoNetworkTestCase):
    def test_receipt_client_rows(self):
        quote = v5_quote(with_address())
        rows = receipt_text(quote).splitlines()

        phone = rows.index('Phone: +12025550147')
        self.assertEqual(rows[phone + 1:phone + 3], [f'Address: {ADDRESS}', 'ZIP: 22201 (Virginia)'])

        none = receipt_text(v5_quote()).splitlines()
        phone = none.index('Phone: +12025550147')
        self.assertEqual(none[phone + 1], 'Address: not given')
        self.assertFalse(any(row.startswith('ZIP: ') for row in none))

        abroad = receipt_text(v5_quote(with_address('', '10001'))).splitlines()
        self.assertIn('ZIP: 10001 (outside DC, MD and VA)', abroad)

    def test_receipt_falls_back_to_the_meeting_zip_of_older_pages(self):
        rows = receipt_text(v5_quote(mobile_notary_body())).splitlines()
        phone = next(i for i, row in enumerate(rows) if row.startswith('Phone: '))
        self.assertEqual(rows[phone + 1:phone + 3],
                         ['Address: not given', 'ZIP: 20001 (DC), mobile-notary meeting ZIP'])

        own = receipt_text(v5_quote(mobile_notary_body(zip='22201'))).splitlines()
        self.assertIn('ZIP: 22201 (Virginia)', own)
        self.assertFalse(any('meeting ZIP' in row for row in own))
        self.assertFalse(any(row.startswith('ZIP: ') for row in
                             receipt_text(v5_quote(mobile_notary_body(step2_zip=None))).splitlines()))

    def test_comments_address_line(self):
        quote = v5_quote(with_address())
        rows = comments_text(quote).splitlines()

        contact = rows.index('Contact: WhatsApp (opted in) · When: As soon as possible')
        self.assertEqual(rows[contact + 1], f'Address: {ADDRESS} · ZIP 22201 (Virginia)')
        self.assertEqual(address_line(v5_quote(with_address('', '20001'))), 'Address: ZIP 20001 (DC)')
        self.assertNotIn('Address:', comments_text(v5_quote()))

    def test_comments_within_limit_keeps_address(self):
        quote = v5_quote(with_address('A' * 200, '20001-1234', message='Please call me. ' * 125))

        text = comments_text(quote)

        self.assertLessEqual(len(text), 2000)
        self.assertIn(f'Address: {"A" * 200} · ZIP 20001-1234 (DC)', text)
        self.assertTrue(next(row for row in text.splitlines() if row.startswith('Message: ')).endswith('…'))


class StaffEmailTests(PipelineTestCase):
    def send(self, quote: QuoteSubmission):
        emails.send_staff_email(quote)
        (message,) = staff_messages()
        return message, message.alternatives[0][0]

    def test_text_facts_then_links_then_receipt(self):
        quote = v5_quote(with_address(message='Line one\nLine two'), zoho_record_id='6686316000044400001')

        message, _html = self.send(quote)

        body = message.body
        lines = body.splitlines()
        self.assertEqual(lines[0], f'{quote.reference} · Apostille + Translation · Maria Fernández '
                                   '(new multi-service form)')
        for row in ('Services: Apostille + Translation', 'Name: Maria Fernández', 'Phone: +1 202-555-0147',
                    'Email: maria@example.com', f'Address: {ADDRESS}', 'ZIP: 22201 · Virginia',
                    'Contact: WhatsApp (opted in)', 'When: As soon as possible', 'Message: Line one'):
            with self.subTest(row=row):
                self.assertIn(row, lines)
        self.assertIn('Message: Line one\nLine two', body)
        self.assertLess(body.index('Services: '), body.index(f'Zoho quote: {quote.zoho_url}'))
        self.assertLess(body.index('Admin: '), body.index('Full request\n'))
        self.assertTrue(body.rstrip().endswith(receipt_text(quote).rstrip()))

    def test_html_links_area_and_layout(self):
        quote = v5_quote(with_address())

        _message, html = self.send(quote)

        self.assertIn('href="tel:+12025550147"', html)
        self.assertIn('href="mailto:maria@example.com"', html)
        self.assertIn(ADDRESS, html)
        self.assertIn('background: #003e9c; color: #ffffff; font-weight: bold;">22201 · Virginia</span>', html)
        self.assertIn('max-width: 640px', html)
        self.assertIn('Full request', html)
        self.assertLess(html.index('22201 · Virginia'), html.index('Full request'))
        self.assertNotIn('<img', html)
        self.assertNotIn('<link', html)
        self.assertNotIn('<style', html)

    def test_zip_outside_area_not_highlighted_and_address_not_given(self):
        quote = v5_quote(with_address('', '10001'))

        message, html = self.send(quote)

        self.assertIn('Address: not given', message.body.splitlines())
        self.assertIn('ZIP: 10001 · outside DC, MD and VA', message.body.splitlines())
        self.assertIn('<span style="color: #9ca3af;">not given</span>', html)
        self.assertIn('10001 · outside DC, MD and VA', html)
        self.assertNotIn('#ffffff; font-weight: bold;">10001', html)

    def test_no_zip_row_without_zip(self):
        message, _html = self.send(v5_quote())
        self.assertFalse(any(line.startswith('ZIP: ') for line in message.body.splitlines()))

    def test_meeting_zip_of_older_pages_shown_with_its_area(self):
        quote = v5_quote(mobile_notary_body())

        message, html = self.send(quote)

        self.assertIn('Address: not given', message.body.splitlines())
        self.assertIn('ZIP: 20001 · DC (mobile-notary meeting ZIP)', message.body.splitlines())
        self.assertIn('#ffffff; font-weight: bold;">20001 · DC (mobile-notary meeting ZIP)</span>', html)
        facts = {row['label']: row['value'] for row in emails.staff_facts(v5_quote(mobile_notary_body(zip='22201')))}
        self.assertEqual(facts['ZIP'], '22201 · Virginia')    # the contact ZIP wins

    def test_mailto_percent_encodes_the_address(self):
        for email, href in (('maria@example.com', 'mailto:maria@example.com'),
                            ("o'neil+q@example.com", "mailto:o'neil+q@example.com"),
                            ('a?b#c%d&e=f@example.com', 'mailto:a%3Fb%23c%25d%26e%3Df@example.com')):
            with self.subTest(email=email):
                facts = {row['label']: row for row in emails.staff_facts(v5_quote(email=email))}
                self.assertEqual(facts['Email']['href'], href)
                self.assertEqual(facts['Email']['value'], email)

    def test_hostile_address_escaped_in_html(self):
        quote = v5_quote(with_address(HOSTILE, None, message='<b>hi</b>'))

        message, html = self.send(quote)

        self.assertNotIn('<script>', html)
        self.assertNotIn('<b>hi</b>', html)
        self.assertIn('&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; Co', html)
        self.assertIn(f'Address: {HOSTILE}', message.body.splitlines())    # plain text is not escaped

    def test_invalid_phone_link_uses_typed_digits(self):
        quote = v5_quote(phone_e164='', phone_valid=False, phone_raw='+44 (0) 20 7946 0958')
        facts = {row['label']: row for row in emails.staff_facts(quote)}
        self.assertEqual(facts['Phone']['href'], 'tel:+4402079460958')
        self.assertEqual(facts['Phone']['value'], '+44 (0) 20 7946 0958 (as typed, not recognised)')

    def test_subject_and_headers_unchanged(self):
        quote = v5_quote(with_address())

        message, _html = self.send(quote)

        self.assertEqual(message.subject, emails.staff_subject(quote))
        self.assertEqual({key: message.extra_headers[key] for key in ('Message-ID', 'In-Reply-To', 'References')},
                         emails.staff_headers(quote))
        self.assertEqual(len(mail.outbox), 1)


@enabled
class AdminTests(NoNetworkTestCase):
    def test_change_page_and_search(self):
        reference = post(self.client, with_address()).json()['reference']
        post(self.client, make_body(contact={'email': 'other@example.com'}))
        quote = QuoteSubmission.objects.get(reference=reference)
        self.client.force_login(User.objects.create_superuser('admin', 'admin@example.com', 'pw'))

        page = self.client.get(f'/admin/quotes/quotesubmission/{quote.pk}/change/')

        self.assertContains(page, ADDRESS)
        self.assertContains(page, '22201 (Virginia)')
        found = self.client.get('/admin/quotes/quotesubmission/', {'q': '22201'})
        self.assertContains(found, reference)
        self.assertEqual(found.context['cl'].result_count, 1)


class SchemaTests(NoNetworkTestCase):
    def test_schema_matches_server_rules(self):
        contact = json.loads(contract.SCHEMA_PATH.read_text(encoding='utf-8'))['$defs']['contact']['properties']

        self.assertEqual(contact['address']['maxLength'], contract.ADDRESS_MAX)
        self.assertIn('null', contact['address']['type'])
        pattern = re.compile(contact['zip']['pattern'])
        for value in ('20001', '20001-1234', '2000', '200011', 'ABCDE', '20001-12', '20001 1234'):
            with self.subTest(zip=value):
                self.assertEqual(bool(pattern.search(value)), geo.is_zip(value))
        self.assertTrue(pattern.search(''))       # an empty field may be sent as ''

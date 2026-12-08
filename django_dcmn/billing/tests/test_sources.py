"""Reading a Zoho record to bill (DESIGN §5.7, §1.10, §2.7)."""

import time
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings

from billing import sources
from billing.messages import zoho as messages
from billing.models import OrderAccount
from billing.tests.support import BillingTestCase, make_account
from crm import zoho
from crm.api_views import Refusal
from crm.limits import Budget
from crm.models import ServiceLink
from crm.testing import FakeResponse, make_quote_submission
from orders.models import FbiApostilleOrder, FbiServicePackage, ShippingOption

ID, CONTACT, QUOTE = '6686316000033717001', '6686316000000900001', '6686316000033717016'
LOOKUP = {'id': CONTACT, 'name': 'ZZ TEST Jane Doe'}
NAME, EMAIL, PHONE = 'ZZ TEST Jane Doe', 'jane.doe@example.com', '(202) 555-0123'

# Per module: the record, then code, title, tab, quantity, details and payment hint of its SourceRecord.
CASES = {
    'Deals': (
        {'Deal_Name': 'FBI Jane', 'Name1': NAME, 'Email_1': EMAIL, 'Phone': PHONE, 'Client_Contact': LOOKUP,
         'Package': 'Expedited', 'Country_of_Use': 'Spain', 'Tracking_ID': 'T1', 'Client_Comment': 'secret',
         'Payment_Status': 'Deposit Paid - Pending'},
        'DL', 'FBI Jane', 'Potentials', 1, (('Package', 'Expedited'), ('Country', 'Spain'), ('Tracking id', 'T1')),
        'Zoho says: Deposit Paid - Pending'),
    'Apostille_Services': (
        {'Name': 'Apostille Jane', 'Client_Name': NAME, 'Email': EMAIL, 'Phone_Number': PHONE,
         'Client_Contact': LOOKUP, 'Number_of_copies': ' 2 ', 'Document_Type': 'Birth', 'Payment_Status': 'Refunded'},
        'AP', 'Apostille Jane', 'CustomModule2', 2, (('Document type', 'Birth'), ('Copies', '2')),
        'Zoho says: Refunded'),
    'Embassy_Legalization': (
        {'Name': 'Embassy Jane', 'Client_Name': NAME, 'Email': EMAIL, 'Phone': PHONE, 'Client_Contact': LOOKUP,
         'Country_of_Legalization': 'UAE', 'Sevice_Option': '$650', 'Payment_Status': 'Not Paid'},
        'EM', 'Embassy Jane', 'CustomModule1', 1, (('Country', 'UAE'),), ''),
    'Translation_Services': (
        {'Name': 'Translation Jane', 'Client_Name1': NAME, 'Email': EMAIL, 'Phone': PHONE, 'Client_Name': LOOKUP,
         'Pages': 3, 'Languages': 'Spanish', 'Price_Per_Page': 75, 'Payment_Status': 'Deposit'},
        'TR', 'Translation Jane', 'CustomModule3', 3, (('Languages', 'Spanish'), ('Pages', '3')),
        'Zoho says: Deposit'),
    'FINGERPRINT_SERVICES': (
        {'Name': 'Cards Jane', 'Client_Name': LOOKUP, 'Email': EMAIL, 'Phone': PHONE, 'Number_of_Cards': 120,
         'Amount_Paid': 95.5},
        'FP', 'Cards Jane', 'CustomModule10', 1, (('Cards', '120'),), 'Zoho says: amount paid $95.50'),
    'Notary_Services': (
        {'Name': 'Notary Jane', 'Client_Name': LOOKUP, 'Client_Email': EMAIL, 'Client_Phone_Number': PHONE,
         'Number_of_Documents': 'two'},
        'NT', 'Notary Jane', 'CustomModule6', 1, (('Documents', 'two'),), ''),
    'I_9_Verification': (
        {'Name': 'I-9 Jane', 'Client_Name': NAME, 'Client_Email': EMAIL, 'Client_Phone': PHONE,
         'Client_Contact': LOOKUP, 'Payment_Status': 'Fully Paid'},
        'I9', 'I-9 Jane', 'CustomModule5', 1, (), 'Zoho says: Fully Paid'),
    'Triple_Seal_Apostilles': (
        {'Name': 'Triple Jane', 'Client_Name': NAME, 'Client_Email': EMAIL, 'Client_Phone': PHONE,
         'Client_Contact': LOOKUP, 'Number_of_Copies': 4, 'Amount_Paid': 195, 'Marriage_Info': 'names'},
        'TS', 'Triple Jane', 'CustomModule4', 4, (('Copies', '4'),), ''),
    'Get_A_Quote_Leads': (
        {'Name': 'Jane', 'Quote_Reference': 'Q-482913', 'Client_Name': NAME, 'Client_Email': EMAIL,
         'Client_Phone': PHONE, 'Name_of_Client': LOOKUP, 'Services_Requested': ['Apostille', 'Translation'],
         'Payment_Status': 'Fully Paid'},
        'GQ', 'Q-482913', 'CustomModule7', 1, (('Services requested', 'Apostille, Translation'),), ''),
    'Contacts': (
        {'Full_Name': NAME, 'Email': EMAIL, 'Mobile': PHONE}, 'CT', NAME, 'Contacts', 1, (), ''),
}


class GateTests(BillingTestCase):
    def refusal(self, module='Apostille_Services', record_id=ID):
        with self.assertRaises(Refusal) as caught:
            sources.gate(module, record_id)
        return caught.exception.http_status, caught.exception.code, caught.exception.message

    def test_one_per_module(self):
        for module, (record, code, title, tab, quantity, details, hint) in CASES.items():
            with self.subTest(module=module):
                record_id = CONTACT if module == 'Contacts' else ID
                self.crm.add(module, id=record_id, **record)

                source = sources.gate(module, record_id)

                self.assertEqual((source.module, source.record_id, source.code), (module, record_id, code))
                self.assertEqual((source.title, source.url),
                                 (title, f'https://crm.zoho.com/crm/org882204370/tab/{tab}/{record_id}'))
                self.assertEqual((source.name, source.email, source.phone), (NAME, EMAIL, PHONE))
                self.assertEqual((source.contact_id, source.quote_id, source.is_test), (CONTACT, None, True))
                self.assertEqual(source.quantity, quantity)
                self.assertEqual(source.details, details)
                self.assertEqual((source.payment_hint, source.has_payment), (hint, bool(hint)))
        self.assertEqual({call.method for call in self.http.calls}, {'GET'})
        self.assertEqual({call.timeout for call in self.http.calls}, {(3, 8)})

    def test_quantity_is_a_whole_number_from_1_to_99(self):
        for value, quantity in ((None, 1), ('', 1), (0, 1), ('99', 99), (100, 1), ('1.5', 1), (2.0, 1), ('-3', 1), (7, 7)):
            with self.subTest(value=value):
                self.assertEqual(sources.from_record('Translation_Services', {'id': ID, 'Pages': value}).quantity, quantity)

    def test_order_of_the_gates(self):
        with override_settings(INVOICES_ENABLED='', INVOICES_SOURCES_ALLOWED='Deals'):
            self.assertEqual(self.refusal(), (503, 'off', messages.OFF))
        with override_settings(INVOICES_SOURCES_ALLOWED='Deals'):
            self.assertEqual(self.refusal(), (403, 'module_not_allowed', messages.MODULE_NOT_ALLOWED))
        self.assertEqual(self.refusal('Leads')[1], 'module_not_allowed')
        for record_id in ('', 'x', f'{ID}/Notes', '../Contacts'):   # never a part of a Zoho path
            self.assertEqual(self.refusal(record_id=record_id), (404, 'not_found', messages.NOT_FOUND))
        cache.set(zoho.CIRCUIT_KEY, time.time() + 60, 60)
        self.assertEqual(self.refusal(), (503, 'zoho_down', messages.ZOHO_DOWN))
        cache.delete(zoho.CIRCUIT_KEY)
        self.assertNoHttp()

        self.assertEqual(self.refusal(), (404, 'not_found', messages.NOT_FOUND))
        self.crm.add('Apostille_Services', id=ID, Client_Name='Jane Doe')
        with override_settings(INVOICES_TEST_ONLY='on'):
            self.assertEqual(self.refusal(), (403, 'test_only', messages.TEST_ONLY))
        self.assertFalse(sources.gate('Apostille_Services', ID).is_test)

    def test_zoho_errors_and_dry_run(self):
        self.crm.fail[('GET', 'Apostille_Services')] = [FakeResponse(500, {}), FakeResponse(400, {'code': 'INVALID_DATA'})]
        self.assertEqual(self.refusal()[1], 'zoho_down')
        self.assertEqual(self.refusal()[1], 'zoho_down')
        self.crm.add('Apostille_Services', id=ID, Client_Name=NAME)
        with override_settings(INVOICES_MODE=''):
            self.assertEqual(sources.gate('Apostille_Services', ID).name, NAME)

    def test_paid_on_the_website(self):
        order = FbiApostilleOrder.objects.create(**fbi_order(), is_paid=True)
        unpaid = FbiApostilleOrder.objects.create(**fbi_order())
        for key, hint in ((f'dcmn:fbi:{order.pk}', messages.PAID_ON_WEBSITE), (f'dcmn:fbi:{unpaid.pk}', ''),
                          ('dcmn:fbi:999999', ''), (f'dcmn:marriage:{order.pk}', ''), (f'dcmn:quote:{order.pk}', ''),
                          ('dcmn:fbi:1 OR 1', '')):
            with self.subTest(key=key):
                source = sources.from_record('Deals', {'id': ID, 'External_Order_Key': key})
                self.assertEqual((source.payment_hint, source.has_payment), (hint, bool(hint)))
        both = sources.from_record('Deals', {'id': ID, 'External_Order_Key': f'dcmn:fbi:{order.pk}',
                                             'Payment_Status': 'Fully Paid'})
        self.assertEqual(both.payment_hint, 'Zoho says: Fully Paid · Paid on the website')


def fbi_order() -> dict:
    package, _ = FbiServicePackage.objects.get_or_create(code='p', defaults={'label': 'P', 'price': 1})
    shipping, _ = ShippingOption.objects.get_or_create(code='s', defaults={'label': 'S', 'price': 1})
    return {'name': 'ZZ TEST', 'email': EMAIL, 'phone': PHONE, 'country_name': 'Spain', 'address': '1 Main St',
            'count': 1, 'package': package, 'shipping_option': shipping, 'total_price': 2}


class ParentQuoteTests(BillingTestCase):
    def test_lookup_then_service_link(self):
        record = {'id': ID, 'Quote_Request': {'id': QUOTE, 'name': 'Q'}}
        self.assertEqual(sources.from_record('Apostille_Services', record).quote_id, QUOTE)
        self.assertIsNone(sources.from_record('Triple_Seal_Apostilles', {'id': ID}).quote_id)

        quote = make_quote_submission(zoho_record_id=QUOTE)
        self.link(quote=quote)
        self.assertEqual(sources.from_record('Triple_Seal_Apostilles', {'id': ID}).quote_id, QUOTE)
        self.assertIsNone(sources.from_record('Triple_Seal_Apostilles', {'id': '6686316000033717002'}).quote_id)

    def test_service_link_of_a_quote_record_without_a_web_quote(self):
        self.link(source_kind='zoho', source_module='Get_A_Quote_Leads', source_record_id=QUOTE)
        self.assertEqual(sources.from_record('Triple_Seal_Apostilles', {'id': ID}).quote_id, QUOTE)

    def link(self, **fields):
        return ServiceLink.objects.create(**({
            'source_kind': 'quote', 'source_key': 'qr:1', 'service_key': 'apostille', 'external_key': 'dcmn:qr:1:x',
            'state': 'created', 'target_module': 'Triple_Seal_Apostilles', 'target_record_id': ID} | fields))


class AccountTests(BillingTestCase):
    def source(self, module='Apostille_Services', **record):
        return sources.from_record(module, {
            'id': ID, 'Client_Name': NAME, 'Client_Email': ' Jane.Doe@Example.com', 'Client_Contact': LOOKUP,
            'Quote_Request': {'id': QUOTE}, **record})

    def test_created_then_follows_the_record(self):
        quote = make_quote_submission(zoho_record_id=QUOTE)
        account = sources.account_for(self.source())

        self.assertEqual((account.environment, account.module, account.record_id, account.kind),
                         ('fake', 'Apostille_Services', ID, 'order'))
        self.assertEqual((account.zoho_contact_id, account.parent_quote_id, account.quote, account.is_test),
                         (CONTACT, QUOTE, quote, True))
        self.assertEqual(account.email_hash, sources._email_hash(EMAIL))
        self.assertTrue(account.email_hash)

        again = sources.account_for(self.source(Client_Name='Jane Doe', Client_Email='n/a'))
        self.assertEqual((again.pk, again.is_test, again.email_hash), (account.pk, False, ''))
        again.refresh_from_db()
        self.assertFalse(again.is_test)

    def test_kinds(self):
        self.assertEqual(sources.account_for(self.source('Get_A_Quote_Leads')).kind, 'quote')
        contact = sources.account_for(sources.from_record('Contacts', {'id': CONTACT, 'Full_Name': NAME}))
        self.assertEqual((contact.kind, contact.zoho_contact_id, contact.parent_quote_id), ('contact', CONTACT, ''))
        self.assertEqual(sources.contact_account(CONTACT), contact)

    def test_another_environment_has_its_own_account(self):
        account = sources.account_for(self.source())
        with override_settings(SQUARE_ENVIRONMENT='production'):
            self.assertNotEqual(sources.account_for(self.source()).pk, account.pk)

    def test_a_record_that_is_back_is_written_again(self):
        account = sources.account_for(self.source())
        OrderAccount.objects.update(zoho_state='off')
        self.assertEqual(sources.account_for(self.source()).zoho_state, 'dirty')
        account.refresh_from_db()
        self.assertEqual(account.zoho_state, 'dirty')

    def test_a_moved_order_makes_both_quotes_dirty(self):
        sources.account_for(self.source())
        other = '6686316000033717017'
        old, new = (make_account(module='Get_A_Quote_Leads', record_id=record_id, kind='quote')
                    for record_id in (QUOTE, other))
        sources.account_for(self.source())
        old.refresh_from_db()
        self.assertEqual(old.zoho_state, 'clean')

        sources.account_for(self.source(Quote_Request={'id': other}))

        for quote in (old, new):
            quote.refresh_from_db()
            self.assertEqual(quote.zoho_state, 'dirty')

    def test_family(self):
        order = sources.account_for(self.source())
        sibling = make_account(record_id='6686316000033717055', parent_quote_id=QUOTE)
        make_account(record_id='6686316000033717056', parent_quote_id=QUOTE, environment='sandbox')

        family = sources.family_of(order)
        quote = OrderAccount.objects.get(module='Get_A_Quote_Leads')
        self.assertEqual(family, [order, quote])   # no sibling order, no Contact
        self.assertEqual((quote.record_id, quote.kind, quote.zoho_contact_id, quote.is_test),
                         (QUOTE, 'quote', CONTACT, False))
        self.assertEqual(sources.family_of(quote), [quote, order, sibling])

        contact = sources.contact_account(CONTACT)
        self.assertEqual(sources.family_of(contact), [contact])
        self.assertEqual(sources.family_of(order), [order, quote])


class FindOrdersTests(BillingTestCase):
    def find(self, email=EMAIL, contact_id=CONTACT, seconds=60):
        return sources.find_orders(email, contact_id, budget=Budget(time.monotonic() + seconds))

    def apostille(self, **fields):
        return self.crm.add('Apostille_Services', **({
            'Client_Name': NAME, 'Client_Email': EMAIL, 'Client_Contact': LOOKUP, 'Status': 'In Progress',
            'Created_Time': '2026-11-01T10:00:00-05:00'} | fields))

    def test_newest_first_and_closed_at_the_end(self):
        old = self.apostille()
        closed = self.apostille(Status='Shipping/drop off', Created_Time='2026-12-02T10:00:00-05:00')
        deal = self.crm.add('Deals', Name1=NAME, Email_1=EMAIL, Stage='Order Received',
                            Created_Time='2026-12-01T10:00:00-05:00')
        self.apostille(Status='Client Lost ❌ (silent or chose another provider)')
        self.apostille(Status='Cancelled')
        self.crm.add('Get_A_Quote_Leads', Client_Name=NAME, Client_Email=EMAIL, Quote_Status='Spam')
        quote = self.crm.add('Get_A_Quote_Leads', Client_Name=NAME, Client_Email=EMAIL, Quote_Status='New',
                             Created_Time='2026-10-01T10:00:00-05:00')

        found, partial = self.find()

        self.assertEqual([source.record_id for source in found], [deal['id'], old['id'], quote['id'], closed['id']])
        self.assertEqual([sources.is_closed(source) for source in found], [False, False, False, True])
        self.assertFalse(partial)

    def test_only_this_contact_and_this_email(self):
        mine = self.apostille()
        unlinked = self.apostille(Client_Contact=None)
        self.apostille(Client_Contact={'id': '6686316000000900002', 'name': 'ZZ TEST Other'})
        second_field = self.apostille(Client_Email='', Email=EMAIL)

        found, _ = self.find(email=' Jane.Doe@example.com ')

        self.assertEqual({source.record_id for source in found}, {mine['id'], unlinked['id'], second_field['id']})
        similar = {**mine, 'Client_Email': 'x' + EMAIL}
        with patch('billing.zoho_port.CrmPort.search', return_value=[similar]):
            self.assertEqual(self.find()[0], [])
        self.http.calls.clear()
        self.assertEqual(self.find(email=''), ([], False))
        self.assertNoHttp()

    def test_one_search_per_allowed_module(self):
        with override_settings(INVOICES_SOURCES_ALLOWED='Apostille_Services,Deals,Contacts'):
            self.find(email='a,b@example.com')
        self.assertEqual([call.url.rsplit('/crm/v2/')[1] for call in self.http.calls],
                         ['Deals/search', 'Apostille_Services/search'])
        self.assertEqual([call.params['criteria'] for call in self.http.calls],
                         ['(Email_1:equals:a\\,b@example.com)',
                          '((Client_Email:equals:a\\,b@example.com)or(Email:equals:a\\,b@example.com))'])
        self.assertEqual({call.params['per_page'] for call in self.http.calls}, {10})

    def test_test_only_hides_real_clients(self):
        mine = self.apostille()
        self.apostille(Client_Name='Jane Doe')
        with override_settings(INVOICES_TEST_ONLY='on'):
            self.assertEqual([source.record_id for source in self.find()[0]], [mine['id']])

    def test_partial(self):
        mine = self.apostille()
        self.crm.fail[('GET', 'Deals')] = [FakeResponse(500, {})]
        found, partial = self.find()
        self.assertEqual(([source.record_id for source in found], partial), ([mine['id']], True))
        self.http.calls.clear()
        self.assertEqual(self.find(seconds=1), ([], True))   # the budget is used up
        self.assertNoHttp()


class ZohoUrlTests(BillingTestCase):
    def test_parse(self):
        base = 'https://crm.zoho.com/crm'
        for url, expected in (
                (f'{base}/org882204370/tab/CustomModule2/{ID}', ('Apostille_Services', ID)),
                (f' {base}/tab/Potentials/{ID}/ ', ('Deals', ID)),
                (f'{base}/org882204370/tab/Contacts/{ID}/canvas/1?x=1#y', ('Contacts', ID)),
                (f'{base}/org1/tab/CustomModule2/{ID}', None),
                (f'{base}/org882204370/tab/Leads/{ID}', None),
                (f'{base}/org882204370/tab/CustomModule2/abc', None),
                (f'http://crm.zoho.com/crm/tab/Contacts/{ID}', None),
                (f'https://crm.zoho.com.evil.example/crm/tab/Contacts/{ID}', None),
                (f'https://evil.example/?https://crm.zoho.com/crm/tab/Contacts/{ID}', None),
                ('https://[', None), ('', None)):
            with self.subTest(url=url):
                self.assertEqual(sources.parse_zoho_url(url), expected)

    def test_own_record_url_is_understood(self):
        for module in sources.SOURCE_MAPS:
            self.assertEqual(sources.parse_zoho_url(sources.from_record(module, {'id': ID}).url), (module, ID))

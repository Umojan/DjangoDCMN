"""The Square_* fields in crm/schema_spec.py, the guard that sees them, and the background flag (DESIGN §5.2, §5.3)."""

from django.test import SimpleTestCase, override_settings

from billing import flags
from billing.tests.support import BillingTestCase
from crm import schema, schema_spec
from crm.flags import zoho_background_enabled
from crm.schema_spec import DCMN_TOOLTIP, SQUARE_CONTACT_FIELDS, SQUARE_FIELDS
from crm.tests.test_schema_command import SchemaTestCase


class SpecTests(SimpleTestCase):
    def test_81_fields_on_ten_modules(self):
        names = {module: [spec.api_name for spec in specs if spec.api_name.startswith('Square_')]
                 for module, specs in schema_spec.SPEC.items()}
        six = [spec.api_name for spec in schema_spec.APPOINTMENT_FIELDS]
        for module, found in names.items():
            self.assertEqual(found[-6:], six, module)
            del found[-6:]
        self.assertEqual(set(names), set(flags.MODULES))
        self.assertEqual(sum(len(found) for found in names.values()), 81)
        eight = [spec.api_name for spec in SQUARE_FIELDS]
        self.assertEqual(len(eight), 8)
        for module, found in names.items():
            self.assertEqual(found, eight + (['Square_Customer_ID'] if module == 'Contacts' else []), module)
        self.assertIn('Contacts', schema.REFRESH_MODULES)

    def test_create_payloads(self):
        payloads = {spec.api_name: spec.create_payload() for spec in SQUARE_CONTACT_FIELDS}
        icon = {'name': 'info_icon', 'value': DCMN_TOOLTIP}
        money = {'data_type': 'currency', 'length': 16, 'decimal_place': 2,
                 'currency': {'rounding_option': 'normal', 'precision': 2}, 'tooltip': icon}
        self.assertEqual(payloads['Square_Amount_Paid'], {'field_label': 'Square Amount Paid', **money})
        self.assertEqual(payloads['Square_Balance_Due'], {'field_label': 'Square Balance Due', **money})
        self.assertEqual(payloads['Square_Invoiced_Total'], {'field_label': 'Square Invoiced Total', **money})
        self.assertEqual(payloads['Square_Next_Due'],
                         {'field_label': 'Square Next Due', 'data_type': 'date', 'tooltip': icon})
        self.assertEqual(payloads['Square_Invoice_Link'],
                         {'field_label': 'Square Invoice Link', 'data_type': 'website', 'tooltip': icon})
        self.assertEqual(payloads['Square_Invoices'], {'field_label': 'Square Invoices', 'data_type': 'textarea',
                                                       'textarea': {'type': 'small'}, 'tooltip': icon})
        text = {'data_type': 'text', 'tooltip': {'name': 'static_text', 'value': DCMN_TOOLTIP}}
        self.assertEqual(payloads['Square_Invoice_Number'],
                         {'field_label': 'Square Invoice Number', 'length': 40, **text})
        self.assertEqual(payloads['Square_Customer_ID'], {'field_label': 'Square Customer ID', 'length': 60, **text})
        self.assertEqual([option['display_value'] for option in payloads['Square_Invoice_Status']['pick_list_values']],
                         ['Unpaid', 'Deposit Paid', 'Partially Paid', 'Paid in Full', 'Partially Refunded', 'Refunded',
                          'Canceled', 'Failed'])


class CanaryTests(SchemaTestCase):
    def test_one_field_on_one_module(self):
        code, out = self.apply('--module', 'Triple_Seal_Apostilles', '--only', 'Square_Amount_Paid')

        self.assertEqual(code, 0, out)
        (post,) = self.field_posts()
        self.assertEqual(post.params['module'], 'Triple_Seal_Apostilles')
        self.assertEqual(post.json['fields'][0]['data_type'], 'currency')


class GuardTests(BillingTestCase):
    def test_every_value_passes_the_real_guard(self):
        fields = {'Square_Invoice_Status': 'Deposit Paid', 'Square_Invoice_Link': 'https://example.com/i/x/',
                  'Square_Invoice_Number': '000123', 'Square_Invoiced_Total': 1045.0, 'Square_Amount_Paid': 522.5,
                  'Square_Balance_Due': 522.5, 'Square_Next_Due': '2026-12-18', 'Square_Invoices': 'line'}
        for module in flags.MODULES:
            for payload in (fields, dict.fromkeys(fields)):
                with self.subTest(module=module, empty=payload is not fields):
                    result = schema.guard(module, payload, list(fields))
                    self.assertEqual((result.payload, result.blocked), (payload, []))
        self.assertEqual(schema.guard('Deals', {'Square_Customer_ID': 'x'}, []).payload, {})


class BackgroundTests(SimpleTestCase):
    def test_words_of_invoices_enabled(self):
        with override_settings(CRM_ENGINE_MODE='off', QUOTE_V3_ENABLED=False):
            for value, on in (('', False), (None, False), (False, False), ('off', False), ('0', False), ('maybe', False),
                              ('1', True), (' True ', True), ('yes', True), ('on', True), (True, True)):
                with self.subTest(value=value), override_settings(INVOICES_ENABLED=value):
                    self.assertEqual(zoho_background_enabled(), on)

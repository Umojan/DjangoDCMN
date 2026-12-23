"""FBI requests are worked in Apostille until they are paid (sales team, 2026-12-22): FBI calls become apostille
leads, and only a paid web order gets a record in the FBI pipeline (Deals)."""
from unittest.mock import patch

from django.test import TestCase

from crm.models import ServiceLink

from .models import ApostilleOrder, FbiApostilleOrder, FbiServicePackage, PhoneCallLead, ShippingOption, ZohoSyncJob
from .services.phone_lead_matcher import (
    find_apostille_call_of_fbi_order, find_phone_lead_for_order, update_phone_lead_with_form_data,
    update_zoho_lead_with_order_data,
)
from .services.whatconverts import (
    find_duplicate_phone_lead, find_matching_order, is_in_order_pipeline, process_whatconverts_phone_lead,
)
from .tasks import ORDER_TYPE_MAP, sync_order_to_zoho_task

PHONE = '(202) 555-0188'


class RoutingCase(TestCase):
    calls = 0

    def call(self, service='fbi', module='Apostille_Services', **fields):
        RoutingCase.calls += 1
        return PhoneCallLead.objects.create(**{
            'whatconverts_lead_id': f'wc-routing-{self.calls}', 'contact_phone': '+12025550188',
            'detected_service': service, 'zoho_module': module, 'zoho_lead_id': f'66863160000{self.calls:08d}',
            'zoho_synced': True, 'raw_webhook_data': {}, **fields})

    def order(self, **fields):
        package, _ = FbiServicePackage.objects.get_or_create(code='routing', defaults={'label': 'R', 'price': 100})
        shipping, _ = ShippingOption.objects.get_or_create(code='routing', defaults={'label': 'R', 'price': 10})
        return FbiApostilleOrder.objects.create(**{
            'name': 'ZZ TEST Pat', 'email': 'pat@example.com', 'phone': '+12025550188', 'country_name': 'Spain',
            'address': '1 Example Street', 'package': package, 'shipping_option': shipping, 'count': 1,
            'total_price': 110, **fields})


class CallTests(RoutingCase):
    def test_a_call_is_never_dropped_into_another_request(self):
        """An FBI call next to an old apostille call or order of the client is a lead of its own."""
        call = self.call('fbi')
        self.assertEqual(find_duplicate_phone_lead(phone=PHONE, service_type='fbi'), call)
        self.assertIsNone(find_duplicate_phone_lead(phone=PHONE, service_type='apostille'))
        self.assertIsNone(find_phone_lead_for_order(PHONE, 'apostille'))      # the order would overwrite its card
        ApostilleOrder.objects.create(name='ZZ TEST Pat', email='pat@example.com', phone='+12025550188', type='x',
                                      country='Italy', service_type='x')
        self.assertIsNone(find_matching_order(phone=PHONE, service_type='fbi'))

    def test_a_repeated_call_of_a_client_in_the_fbi_pipeline(self):
        call = self.call('fbi', 'Deals')
        for deal, known in (({'Stage': 'Phone Call Received'}, None), (None, None), (OSError('down'), None),
                            ({'Stage': 'In progress'}, call)):         # the call is from before the rule
            with self.subTest(deal=deal), patch('orders.zoho_sync.get_record_by_id', side_effect=[deal]):
                self.assertEqual(find_duplicate_phone_lead(phone=PHONE, service_type='fbi'), known)
        ServiceLink.objects.create(source_kind='zoho', source_key='rel:apo:1', source_module='Apostille_Services',
                                   source_record_id='1', service_key='fbi', seq=1, external_key='dcmn:rel:apo:1:fbi',
                                   state='created', target_module='Deals', target_record_id=call.zoho_lead_id)
        self.assertEqual(find_duplicate_phone_lead(phone=PHONE, service_type='fbi'), call)  # a manager moved it there

    def test_a_call_from_a_general_page_keeps_the_service_of_the_lead(self):
        call = self.call('translation', 'Translation_Services')
        with patch('orders.services.whatconverts.parse_whatconverts_webhook', return_value={
                'whatconverts_lead_id': 'wc-general', 'contact_name': 'Pat', 'contact_phone': PHONE,
                'contact_email': '', 'detected_service': '', 'zoho_module': 'Get_A_Quote_Leads', 'landing_url': '/'}):
            self.assertEqual(process_whatconverts_phone_lead({}), call)
        call.refresh_from_db()
        self.assertEqual((call.detected_service, call.zoho_module), ('translation', 'Translation_Services'))
        self.assertIsNone(find_duplicate_phone_lead(phone=PHONE, service_type='apostille'))

    def test_only_a_paid_fbi_order_takes_the_call(self):
        """An unpaid order is not in Zoho: without the call's lead nobody would call the client back."""
        order = self.order()
        self.assertIsNone(find_matching_order(phone=PHONE, service_type='fbi'))
        self.assertIsNone(find_matching_order(phone=PHONE))          # nor for a call from a general page
        FbiApostilleOrder.objects.filter(pk=order.pk).update(is_paid=True)
        self.assertEqual(find_matching_order(phone=PHONE, service_type='fbi')[:2], ('fbi', order.pk))

    def test_pipeline_of_an_order(self):
        call = self.call('fbi')
        self.assertFalse(is_in_order_pipeline(call, 'fbi'))
        self.assertTrue(is_in_order_pipeline(call, 'apostille'))
        self.assertTrue(is_in_order_pipeline(self.call('fbi', 'Deals'), 'fbi'))
        self.assertTrue(is_in_order_pipeline(self.call('fbi', ''), 'fbi'))


    def test_contact_lookups_get_no_plain_name(self):
        call = self.call('apostille', 'FINGERPRINT_SERVICES')
        with patch('orders.zoho_client.ZohoCRMClient') as client:
            update_zoho_lead_with_order_data(call, {'name': 'Pat', 'email': 'pat@example.com'})
        self.assertEqual(client.return_value.update_record.call_args.args[2], {'Email': 'pat@example.com'})


class PaidOrderTests(RoutingCase):
    def sync(self, order):
        def create_deal(order, tracking_id=None):
            ZohoSyncJob.objects.filter(order_type='fbi', order_id=order.id).update(
                zoho_module='Deals', zoho_record_id='6686316000099000001')
            return True

        with patch.dict(ORDER_TYPE_MAP, {'fbi': (FbiApostilleOrder, create_deal)}), \
                patch('orders.services.zoho_update.update_matched_zoho_record') as update, \
                patch('crm.tasks.moves.absorb_phone_lead.delay') as absorb, \
                self.captureOnCommitCallbacks(execute=True):
            sync_order_to_zoho_task(order.id, 'fbi')
        update.assert_not_called()
        return absorb

    def test_gets_its_own_deal_and_the_call_is_absorbed(self):
        order = self.order(is_paid=True)
        call = self.call('fbi', matched_with_form=True, matched_order_type='fbi', matched_order_id=order.id)

        absorb = self.sync(order)

        absorb.assert_called_once_with(call.id, order.id, '6686316000099000001')
        call.refresh_from_db()
        self.assertEqual(call.zoho_module, 'Apostille_Services')

    def test_the_phone_as_the_client_types_it(self):
        for typed in ('(202) 555-0188', '202-555-0188', '+1 202 555 0188', '2025550188'):
            with self.subTest(typed=typed):
                order = self.order(is_paid=True, phone=typed)
                call = self.call('fbi')
                self.assertTrue(update_phone_lead_with_form_data(call, {'name': 'Pat', 'phone': typed}, 'fbi', order.id))
                again = find_duplicate_phone_lead(phone='+12025550188', service_type='fbi')      # calls once more
                self.assertEqual(again, call)
                self.sync(order).assert_called_once_with(call.id, order.id, '6686316000099000001')
                PhoneCallLead.objects.all().delete()

                call = self.call('fbi', contact_phone=typed)                      # a row from before, not matched
                self.assertEqual(find_apostille_call_of_fbi_order(self.order(is_paid=True)), call)
                PhoneCallLead.objects.all().delete()

    def test_a_queue_that_was_down_is_made_up_for_by_the_next_run(self):
        order = self.order(is_paid=True, zoho_synced=True)
        ZohoSyncJob.objects.create(order_type='fbi', order_id=order.id, zoho_module='Deals',
                                   zoho_record_id='6686316000099000001')
        self.call('fbi')                                     # not this order's
        self.sync(order).assert_not_called()
        call = self.call('fbi', matched_with_form=True, matched_order_type='fbi', matched_order_id=order.id)
        self.sync(order).assert_called_once_with(call.id, order.id, '6686316000099000001')

    def test_a_call_between_the_form_and_the_payment(self):
        order = self.order(is_paid=True)
        call = self.call('fbi')
        self.assertEqual(find_apostille_call_of_fbi_order(order), call)
        self.sync(order).assert_called_once()

        call.refresh_from_db()        # used up: the client's next order is not written into this one's deal
        self.assertEqual((call.matched_with_form, call.matched_order_id), (True, order.id))
        self.assertIsNone(find_phone_lead_for_order(PHONE, 'fbi'))

    def test_the_client_abandons_one_form_and_pays_the_next(self):
        unpaid, paid = self.order(), self.order(is_paid=True)
        call = self.call('fbi', matched_with_form=True, matched_order_type='fbi', matched_order_id=unpaid.id)
        self.sync(paid).assert_called_once_with(call.id, paid.id, '6686316000099000001')

        FbiApostilleOrder.objects.filter(pk=unpaid.pk).update(is_paid=True)      # paid later after all
        unpaid.refresh_from_db()
        self.assertIsNone(find_apostille_call_of_fbi_order(unpaid))

    def test_without_a_call(self):
        self.call('apostille')      # an apostille request of its own is not the FBI order's call
        self.sync(self.order(is_paid=True)).assert_not_called()

    def test_an_old_call_in_deals_is_still_updated_in_place(self):
        order = self.order(is_paid=True)
        call = self.call('fbi', 'Deals', matched_with_form=True, matched_order_type='fbi', matched_order_id=order.id)
        with patch('orders.services.zoho_update.update_matched_zoho_record', return_value=True) as update, \
                patch('orders.tasks.update_record_fields'), patch('orders.tasks.sync_order_attachments'), \
                patch('crm.tasks.moves.absorb_phone_lead.delay') as absorb, \
                self.captureOnCommitCallbacks(execute=True):
            sync_order_to_zoho_task(order.id, 'fbi')
        update.assert_called_once()
        absorb.assert_not_called()
        self.assertEqual(ZohoSyncJob.objects.get(order_type='fbi', order_id=order.id).zoho_record_id, call.zoho_lead_id)

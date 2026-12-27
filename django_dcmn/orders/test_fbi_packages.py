from decimal import Decimal
from importlib import import_module

from django.apps import apps
from django.test import TestCase
from rest_framework.test import APIClient

from .models import FbiApostilleOrder, FbiServicePackage, ShippingOption


class FbiPackageSwitchTests(TestCase):
    """A package that is off is not offered and not accepted, and its old orders stay."""

    def setUp(self):
        self.client = APIClient()
        self.federal = FbiServicePackage.objects.create(
            code='expedited_federal', label='Expedited Federal Service', price=Decimal('195'), sort_order=0)
        self.state = FbiServicePackage.objects.create(
            code='state_level', label='State-Level Service', price=Decimal('250'), sort_order=2, is_active=False)
        self.shipping = ShippingOption.objects.create(code='ups_ground', label='UPS Ground', price=Decimal('0'))

    def order(self, package):
        return {'name': 'ZZ Test', 'email': 'zz@example.com', 'phone': '2025550101', 'country_name': 'Spain',
                'address': 'Washington, DC', 'comments': '', 'package': package, 'count': 1,
                'shipping_option': 'ups_ground'}

    def options(self):
        return [p['code'] for p in self.client.get('/api/fbi/options/').json()['packages']]

    def test_the_form_gets_only_active_packages(self):
        self.assertEqual(self.options(), ['expedited_federal'])
        FbiServicePackage.objects.filter(code='state_level').update(is_active=True)
        self.assertEqual(self.options(), ['expedited_federal', 'state_level'])

    def test_the_answer_keeps_its_shape(self):
        package = self.client.get('/api/fbi/options/').json()['packages'][0]
        self.assertEqual(set(package), {'id', 'code', 'label', 'price'})

    def test_an_order_for_a_package_that_is_off_is_refused_with_a_clear_text(self):
        response = self.client.post('/api/fbi/create-order/', self.order('state_level'), format='multipart')
        self.assertEqual(response.status_code, 400)
        self.assertIn('not available', response.json()['package'][0])
        self.assertFalse(FbiApostilleOrder.objects.exists())

    def test_an_order_for_an_active_package_still_works(self):
        response = self.client.post('/api/fbi/create-order/', self.order('expedited_federal'), format='multipart')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(FbiApostilleOrder.objects.get().total_price, Decimal('220'))

    def test_the_migration_turns_off_only_the_state_package_and_keeps_its_orders(self):
        FbiServicePackage.objects.update(is_active=True)
        order = FbiApostilleOrder.objects.create(
            name='ZZ Old', email='old@example.com', phone='1', country_name='Mexico', address='DC', count=1,
            package=self.state, shipping_option=self.shipping, total_price=Decimal('275'), is_paid=True)
        import_module('orders.migrations.0036_fbiservicepackage_is_active').hide_state_level(apps, None)
        self.assertEqual(list(FbiServicePackage.objects.filter(is_active=True)), [self.federal])
        order.refresh_from_db()
        self.assertEqual(order.package.label, 'State-Level Service')

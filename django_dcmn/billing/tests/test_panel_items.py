"""Screen 1, items and payment (DESIGN §1.5)."""

import datetime as dt
import json
import re

from billing import flags
from billing.models import DiscountRule, Invoice
from billing.pricing import business_today
from billing.tests.panel_support import PanelCase, form_of
from billing.tests.support import make_price


def prices_of(page) -> dict:
    return json.loads(re.search(r'<script id="prices" type="application/json">(.*?)</script>',
                     page.content.decode())[1])


def rule(**fields) -> DiscountRule:
    return DiscountRule.objects.create(**({
        'code': 'followup', 'name': 'Follow-up 10%', 'kind': 'percent', 'percent_bp': 1000, 'cap_cents': 5000,
        'roles': ['agent', 'manager'], 'approved': True,
        'approved_on': '2026-12-01', 'approval_note': 'test'} | fields))


class ItemTests(PanelCase):
    def total(self, page=None, **changes) -> int:
        self.assert_says(self.review(page, **changes), 'How the client gets it')
        return Invoice.objects.get().total_cents

    def lines(self, *rows) -> dict:
        names = ('item', 'name', 'quantity', 'unit', 'note')
        return {f'line_{name}': [row.get(name, '1' if name == 'quantity' else '') for row in rows] for name in names}

    def test_live_totals(self):
        """The numbers the browser counts with are those the server counts with."""
        fee = make_price(code='fee', name='DC fee', kind='gov_fee', amount_cents=600)
        rule()
        data = prices_of(self.open())
        self.assertEqual(data['items']['dc'], {'name': 'DC apostille', 'cents': 19500, 'unit': 'order', 'off': True,
                                               'key': 'apostille'})
        self.assertEqual(data['items'][fee.code]['off'], False)
        self.assertEqual(data['discounts']['followup'], {'kind': 'percent', 'bp': 1000, 'cap': 5000, 'keys': []})
        page = self.review(plan='deposit', gov_fee_item='fee', discount='followup', shipping_amount='45.01')
        draft = Invoice.objects.get()
        expected = 19500 - 1950 + 600 + 4501
        self.assertEqual((draft.total_cents, draft.deposit_cents, draft.balance_cents_planned),
                         (expected, (expected + 1) // 2, expected // 2))
        for text in ('$226.51', '$113.26', '$113.25', 'Follow-up 10%', '$19.50'):
            self.assert_says(page, text)

    def test_posted_name_and_unit_of_a_price_are_ignored(self):
        lines = self.lines({'item': 'dc', 'name': 'Cheap', 'unit': '1.00', 'quantity': '2'})
        self.assertEqual(self.total(**lines), 39000)
        self.assertEqual(Invoice.objects.get().lines.get().name, 'DC apostille')

    def test_only_offered_prices(self):
        make_price(code='hidden', name='Not approved', approved=False)
        page = self.open()
        self.assertNotContains(page, 'Not approved')
        answer = self.review(page, **self.lines({'item': 'hidden'}))
        self.assert_says(answer, 'This price is no longer offered.', 400)
        self.assert_says(self.review(**self.lines({'item': 'nonsense'})), 'This price is no longer offered.', 400)

    def test_three_fees_and_a_label(self):
        total = self.total(gov_fee_amount='8', embassy_fee_amount='1,200.50', embassy_fee_label='UAE embassy',
                           shipping_amount='$ 45')
        self.assertEqual(total, 19500 + 800 + 120050 + 4500)
        self.assertEqual(list(Invoice.objects.get().lines.values_list('kind', 'name')), [
            ('service', 'DC apostille'), ('gov_fee', 'Government fee'), ('embassy_fee', 'UAE embassy'),
            ('shipping', 'Shipping')])

    def test_fixed_fee_is_locked(self):
        make_price(code='fee', name='DC fee', kind='gov_fee', amount_cents=600)
        page = self.open()
        self.assertNotIn('gov_fee_amount', form_of(page))
        self.assertEqual(self.total(page, gov_fee_item='fee', gov_fee_amount='1.00'), 20100)

    def test_other_charge_and_note(self):
        rows = self.lines({'item': 'dc', 'note': 'two\x07 originals'},
                          {'name': 'Rush', 'unit': '30.00', 'quantity': '2'}, {})
        self.assertEqual(self.total(**rows), 25500)
        self.assertEqual(list(Invoice.objects.get().lines.values_list('kind', 'note')),
                         [('service', 'two originals'), ('other', '')])

    def test_typed_lines_are_named_in_review(self):
        page = self.review(shipping_amount='45')
        self.assert_says(page, 'Typed by AB')

    def test_problems_keep_the_form(self):
        cases = (
            (self.lines(), 'Add at least one item.', 'items'),
            (self.lines({'item': 'dc', 'quantity': '0'}), 'Quantity is a whole number from 1 to 99.', 'row-0'),
            (self.lines({'item': 'dc'}, {'name': 'Rush', 'unit': '1.005'}), 'Type an amount like 45.00.', 'row-1'),
            (self.lines({'item': 'dc'}, {'unit': '30'}), 'Say what the charge is for.', 'row-1'),
            ({'shipping_amount': 'abc'}, 'Type an amount like 45.00.', 'fee-shipping'),
            ({'plan': ''}, 'Choose full payment or a 50% deposit.', 'plan'),
            ({'title': 'Free text'}, 'Choose the title of the invoice.', 'title'),
            ({'email': 'jane@'}, 'Check the email address.', 'email'),
            ({'plan': 'full', 'due_full': ''}, 'Choose the due date.', 'due_full'),
            ({'plan': 'full', 'due_full': 'soon'}, 'Choose the due date.', 'due_full'),
            ({'plan': 'full', 'due_full': (business_today() + dt.timedelta(91)).isoformat()}, '90 days', 'due_full'),
            ({'plan': 'deposit', 'due_balance': business_today().isoformat()}, 'on or after the deposit',
             'due_balance'),
            ({'email': '', 'phone': ''}, 'Add an email or a phone to bill this client.', 'email'),
        )
        for changes, text, place in cases:
            with self.subTest(text, place=place):
                page = self.review(**{'name': 'Kept Name', **changes})
                self.assert_says(page, text, 400)
                self.assert_says(page, f'href="#{place}"')
                self.assert_says(page, f'id="{place}"')
                self.assertEqual(form_of(page)['name'], ['Kept Name'])
                self.assertEqual(Invoice.objects.get().total_cents, 0)   # it can not be sent

    def test_one_error_box(self):
        page = self.review(**self.lines(), email='new@example.com', plan='')
        self.assertContains(page, 'id="error"', count=1, status_code=400)
        for text in ('3 things to fix', 'Add at least one item.', 'we looked in Square again'):
            self.assert_says(page, text)

    def test_no_prices(self):
        self.price.delete()
        page = self.open()
        self.assert_says(page, 'No approved prices yet.')
        self.assertEqual(self.total(page, shipping_amount='45'), 4500)

    def test_dates_in_range_and_defaults(self):
        data, today = form_of(self.open()), business_today()
        self.assertEqual((data['due_full'], data['due_deposit'], data['due_balance']), tuple(
            [(today + dt.timedelta(days)).isoformat()] for days in (7, 3, 14)))

    def test_phone_that_can_not_be_sent(self):
        page = self.review(phone='12345')
        self.assert_says(page, 'Phone not sent: not a valid US number.')
        draft = Invoice.objects.get()
        self.assertEqual((draft.recipient_phone, draft.phone_hash), ('12345', ''))
        self.assert_says(self.open(), 'Phone not sent: not a valid US number.')

    # --- Discounts and limits --------------------------------------------------------------------

    def test_discount_by_role(self):
        self.assertNotContains(self.open(), 'name="discount"')
        rule(code='goodwill', name='Goodwill', kind='manual', cap_cents=2000, roles=['manager'])
        self.assertNotContains(self.open(), 'Goodwill')
        answer = self.review(discount='goodwill', discount_amount='5', discount_note='late courier')
        self.assert_says(answer, 'This discount can not be used here.', 400)
        self.login('manager')
        self.assert_says(self.open(), 'Goodwill (up to $20.00)')
        self.assert_says(self.review(discount='goodwill', discount_amount='5'),
                         'Write the reason of the discount.', 400)
        self.assert_says(self.review(discount='goodwill', discount_amount='20.01', discount_note='late'),
                         'This discount can not be used here.', 400)
        page = self.review(discount='goodwill', discount_amount='5', discount_note='late courier')
        self.assert_says(page, 'Send $190.00 invoice')
        self.assert_says(page, 'late courier')

    def test_discount_shows_its_cap(self):
        rule()
        self.assert_says(self.open(), 'Follow-up 10% (max $50.00)')

    def test_limits_by_role(self):
        page = self.review(shipping_amount='1,500.01')
        self.assert_says(page, 'This is over your limit ($1,500.00). Ask a manager.', 403)
        page = self.review(**self.lines({'item': 'dc', 'quantity': '99'}))
        self.assert_says(page, 'This is over your limit ($5,000.00). Ask a manager.', 403)
        self.login('manager')
        self.assert_says(self.review(shipping_amount='1,500.01'), 'Send $1,695.01 invoice')

    def test_other_charges_for_managers_only(self):
        control = flags.control()
        control.other_charge_managers_only = True
        control.save()
        self.assertNotContains(self.open(), 'Add other charge')
        self.assert_says(self.review(**self.lines({'name': 'Rush', 'unit': '3'})),
                         'Only managers can add other charges.')
        self.login('manager')
        self.assert_says(self.open(), 'Add other charge')

    def test_office_select(self):
        page = self.open()
        self.assertEqual(form_of(page)['location'], ['L_DC'])
        self.assert_says(page, 'Washington DC')
        self.assertNotContains(page, 'L_OLD')
        self.review(page, location='L_VA')
        self.assertEqual(Invoice.objects.get().location_id, 'L_VA')

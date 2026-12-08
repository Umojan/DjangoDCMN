"""Price list, discounts, totals, deposit, due dates, titles."""

import json
import random
from datetime import date, timedelta
from pathlib import Path

from django.test import override_settings

from billing import flags, limits, pricing
from billing.models import DiscountRule, InvoiceLine, PriceItem
from billing.pricing import LineInput, business_today, price
from billing.tests.support import BillingTestCase, make_invoice, make_price
from billing.titles import TITLES, default_title

SEED = Path(pricing.__file__).parent / 'data' / 'price_seed.json'


def make_rule(*, approved: bool = True, **fields) -> DiscountRule:
    values = {'code': f'rule-{DiscountRule.objects.count()}', 'name': 'Follow-up 10%', 'kind': 'percent',
              'percent_bp': 1000, 'cap_cents': 100000, 'roles': ['agent']}
    if approved:
        values |= {'approved': True, 'approved_on': '2026-12-01', 'approval_note': 'test'}
    return DiscountRule.objects.create(**(values | fields))


def typed(cents: int, *, kind: str = 'other', quantity: int = 1, name: str = 'Charge') -> LineInput:
    return LineInput(kind=kind, quantity=quantity, name=name, unit_cents=cents)


def listed(item: PriceItem, quantity: int = 1, **fields) -> LineInput:
    return LineInput(kind='service', quantity=quantity, price_item_id=item.pk, **fields)


def quote(*lines, discount=None, amount=None, plan='full', role='manager', live_check=False):
    return price(lines, discount=discount, discount_amount_cents=amount, plan=plan, role=role, live_check=live_check)


class PriceListTests(BillingTestCase):
    def setUp(self):
        super().setUp()
        self.today = business_today()

    def test_unapproved_hidden(self):
        offered = make_price()
        hidden = [make_price(approved=False), make_price(active=False),
                  make_price(valid_from=self.today + timedelta(days=1)),
                  make_price(valid_to=self.today - timedelta(days=1)), make_price(amount_cents=None)]
        self.assertEqual(pricing.offered_items(on=self.today), [offered])
        for item in hidden:
            result = quote(listed(item))
            self.assertEqual((result.lines, result.total_cents), ((), 0))
            self.assertIn('price_gone:1', result.problems)

    def test_dates_are_inclusive(self):
        item = make_price(valid_from=self.today, valid_to=self.today)
        self.assertEqual(pricing.offered_items(on=self.today), [item])
        self.assertEqual(pricing.offered_items(on=self.today + timedelta(days=1)), [])

    def test_service_filter_keeps_general_items(self):
        mine, general = make_price(service_key='apostille', sort=1), make_price(service_key='', sort=2)
        make_price(service_key='embassy')
        self.assertEqual(pricing.offered_items(service_keys=['apostille'], on=self.today), [mine, general])

    def test_suggested_lines(self):
        item = make_price(suggest_for='Apostille_Services')
        make_price(approved=False, suggest_for='Apostille_Services')
        make_price(suggest_for='Deals')
        make_price()
        for quantity, expected in ((3, 3), (0, 1), (100, 1), (-2, 1), (99, 99)):
            lines = pricing.suggested_lines('Apostille_Services', quantity, on=self.today)
            self.assertEqual([(line.price_item_id, line.quantity) for line in lines], [(item.pk, expected)])
        self.assertEqual(pricing.suggested_lines('', 1, on=self.today), [])

    def test_posted_name_unit_and_kind_are_ignored_for_a_listed_price(self):
        item = make_price(name='DC apostille', amount_cents=19500)
        result = quote(LineInput(kind='other', quantity=2, name='Free', unit_cents=1, price_item_id=item.pk))
        line = result.lines[0]
        self.assertEqual((line.name, line.unit_cents, line.kind, line.total_cents, line.price_version),
                         ('DC apostille', 19500, 'service', 39000, 1))
        self.assertEqual(result.problems, ())

    def test_unknown_price_id(self):
        self.assertIn('price_gone:1', quote(LineInput(kind='other', quantity=1, name='x', unit_cents=500,
                                                      price_item_id=987654)).problems)

    def test_seed(self):
        rows = json.loads(SEED.read_text(encoding='utf-8'))
        self.assertEqual(len({row['code'] for row in rows}), len(rows))
        self.assertEqual(len(rows), 28)
        for row in rows:
            PriceItem(**row).full_clean()
            self.assertFalse(row['approved'])
            self.assertEqual(row['amount_cents'] is None, row['code'].startswith('fee-'))
        self.assertEqual({row['kind'] for row in rows if row['amount_cents'] is None}, set(pricing.TYPED_KINDS))
        keys = {key for keys in pricing.MODULE_SERVICES.values() for key in keys}
        self.assertEqual({row['service_key'] for row in rows} - {''}, keys)
        self.assertEqual(sum(row['amount_cents'] or 0 for row in rows if row['code'].startswith('apostille-dc')),
                         19500 + 25000 + 29500)
        PriceItem.objects.bulk_create([PriceItem(**row) for row in rows])
        self.assertEqual(pricing.offered_items(on=self.today), [])

    def test_titles(self):
        self.assertEqual(len(set(TITLES)), 13)
        for module in flags.MODULES:
            title = default_title(module)
            self.assertTrue(title in TITLES if module not in ('Get_A_Quote_Leads', 'Contacts') else title == '')


class LineTests(BillingTestCase):
    def test_typed_lines(self):
        result = quote(typed(5000, kind='gov_fee', name=' Fee\x00\n'), typed(2500, kind='shipping', quantity=2))
        self.assertEqual([(line.kind, line.name, line.total_cents, line.square_uid) for line in result.lines],
                         [('gov_fee', 'Fee', 5000, 'l1'), ('shipping', 'Charge', 5000, 'l2')])
        self.assertEqual((result.subtotal_cents, result.total_cents, result.problems), (10000, 10000, ()))

    def test_bad_lines(self):
        for line, code in (
                (typed(5000, kind='service'), 'bad_kind'), (typed(5000, kind='tax'), 'bad_kind'),
                (typed(5000, quantity=0), 'bad_quantity'), (typed(5000, quantity=100), 'bad_quantity'),
                (typed(5000, quantity=True), 'bad_quantity'), (typed(5000, quantity=1.5), 'bad_quantity'),
                (typed(0), 'bad_amount'), (typed(-100), 'bad_amount'), (typed(10.5), 'bad_amount'),
                (typed(5000, name=' \n'), 'no_name'), (typed(1000001), 'over_limit')):
            with self.subTest(line=line):
                result = quote(typed(300), line)
                self.assertEqual(result.problems, (f'{code}:2',))
                self.assertEqual([item.total_cents for item in result.lines], [300])

    def test_no_lines_and_too_many(self):
        self.assertEqual(quote().problems, ('no_items',))
        self.assertEqual(quote(*[typed(100)] * 25).problems, ())
        result = quote(*[typed(100)] * 26)
        self.assertEqual((result.problems, result.lines, result.total_cents), (('too_many_lines',), (), 0))

    def test_limits_by_role(self):
        for role, cents, problems in (
                ('agent', 150000, ()), ('agent', 150001, ('over_limit:1',)),
                ('manager', 1000000, ()), ('manager', 1000001, ('over_limit:1',)),
                ('owner', 1000000, ())):
            with self.subTest(role=role, cents=cents):
                self.assertEqual(quote(typed(cents), role=role).problems, problems)
        self.assertEqual(quote(typed(75001, quantity=2), role='agent').problems[0], 'over_limit:1')
        five = [typed(100000)] * 5
        self.assertEqual(quote(*five, role='agent').problems, ())
        self.assertEqual(quote(*five, typed(1), role='agent').problems, ('over_limit',))
        self.assertEqual(quote(*[typed(1000000)] * 2, typed(500000), role='manager').problems, ())
        self.assertEqual(quote(*[typed(1000000)] * 2, typed(500001), role='manager').problems, ('over_limit',))

    def test_listed_prices_have_only_the_total_cap(self):
        item = make_price(amount_cents=400000)
        self.assertEqual(quote(listed(item), role='agent').problems, ())

    def test_other_charge_managers_only(self):
        control = flags.control()
        control.other_charge_managers_only = True
        control.save()
        self.assertEqual(quote(typed(500), role='agent').problems[0], 'other_not_allowed:1')
        self.assertEqual(quote(typed(500, kind='shipping'), role='agent').problems, ())
        self.assertEqual(quote(typed(500), role='manager').problems, ())

    def test_a_typed_kind_in_the_price_list(self):
        row = make_price(approved=False, code='fee-embassy', kind='embassy_fee', amount_cents=None, min_cents=1000,
                         max_cents=20000)
        self.assertEqual(quote(typed(20000, kind='embassy_fee')).problems, ())
        for cents in (999, 20001):
            self.assertEqual(quote(typed(cents, kind='embassy_fee')).problems[0], 'bad_amount:1')
        self.assertEqual(quote(typed(50000, kind='gov_fee')).problems, ())
        row.active = False
        row.save()
        self.assertEqual(quote(typed(20000, kind='embassy_fee')).problems[0], 'kind_closed:1')

    def test_total_and_deposit_minimum(self):
        for cents, plan, live, problems in (
                (99, 'full', False, ('total_low',)), (100, 'full', False, ()),
                (198, 'deposit', False, ('deposit_low',)), (199, 'deposit', False, ()),
                (100, 'deposit', True, ()), (100, 'full', True, ()), (101, 'full', True, ('over_limit',)),
                (99, 'full', True, ('total_low',))):
            with self.subTest(cents=cents, plan=plan, live=live):
                self.assertEqual(quote(typed(cents), plan=plan, live_check=live).problems, problems)

    def test_deposit_takes_the_odd_cent(self):
        result = quote(typed(104501), plan='deposit')
        self.assertEqual((result.deposit_cents, result.balance_cents), (52251, 52250))
        result = quote(typed(104500), plan='deposit')
        self.assertEqual((result.deposit_cents, result.balance_cents), (52250, 52250))
        result = quote(typed(104501), plan='full')
        self.assertEqual((result.deposit_cents, result.balance_cents), (0, 0))

    def test_full_cart_of_one_cent_lines(self):
        result = quote(*[typed(1, quantity=99)] * 25, plan='deposit')
        self.assertEqual((result.total_cents, result.deposit_cents, result.balance_cents), (2475, 1238, 1237))


class DiscountTests(BillingTestCase):
    def setUp(self):
        super().setUp()
        self.today = business_today()

    def test_percent_half_even_per_line(self):
        rule = make_rule(percent_bp=1000)
        items = [make_price(amount_cents=cents) for cents in (105, 115, 12500)]
        result = quote(*map(listed, items), discount=rule)
        self.assertEqual([line.discount_cents for line in result.lines], [10, 12, 1250])   # 10.5 → 10, 11.5 → 12
        self.assertEqual(result.total_cents, 12720 - 1272)

    def test_cap_is_cut_from_the_last_line_backward(self):
        items = [make_price(amount_cents=10000) for _ in range(3)]
        for cap, shares in ((3000, [1000, 1000, 1000]), (2500, [1000, 1000, 500]), (1500, [1000, 500, 0]),
                            (700, [700, 0, 0])):
            rule = make_rule(cap_cents=cap)
            result = quote(*map(listed, items), discount=rule)
            self.assertEqual([line.discount_cents for line in result.lines], shares, cap)

    def test_fees_keep_the_full_amount(self):
        rule, service = make_rule(), make_price(amount_cents=10000)
        fee = make_price(kind='gov_fee', amount_cents=5000)
        fixed = make_price(amount_cents=3000, discountable=False)
        result = quote(listed(service), listed(fee), listed(fixed), typed(2000, kind='shipping'), discount=rule)
        self.assertEqual([line.discount_cents for line in result.lines], [1000, 0, 0, 0])
        self.assertEqual(quote(typed(5000), discount=rule).problems, ('discount_unused',))

    def test_a_rule_of_one_service_leaves_the_others(self):
        rule = make_rule(service_keys=['embassy'])
        apostille, embassy = make_price(service_key='apostille'), make_price(service_key='embassy')
        result = quote(listed(apostille), listed(embassy), discount=rule)
        self.assertEqual([line.discount_cents for line in result.lines], [0, 1950])
        self.assertEqual(quote(listed(apostille), discount=rule).problems, ('discount_unused',))

    def test_manual_largest_remainder(self):
        rule = make_rule(kind='manual', percent_bp=0, cap_cents=5000)
        items = [make_price(amount_cents=cents) for cents in (100, 100, 100)]
        result = quote(*map(listed, items), discount=rule, amount=100)
        self.assertEqual([line.discount_cents for line in result.lines], [34, 33, 33])
        for amount in (None, 0, -1, 301, 5001, 1.5, True):
            result = quote(*map(listed, items), discount=rule, amount=amount)
            self.assertEqual((result.problems, result.discount_cents), (('bad_discount',), 0), amount)

    def test_discount_caps_roles(self):
        item = make_price()
        manager_rule = make_rule(roles=['manager'])
        agent_rule = make_rule(roles=['agent'])
        nobody = make_rule(roles=[])
        for rule, role, works in ((manager_rule, 'agent', False), (manager_rule, 'manager', True),
                                  (manager_rule, 'owner', True), (agent_rule, 'agent', True),
                                  (agent_rule, 'manager', True), (nobody, 'owner', False)):
            with self.subTest(rule=rule.roles, role=role):
                result = quote(listed(item), discount=rule, role=role)
                self.assertEqual(result.problems, () if works else ('bad_discount',))
                self.assertEqual(result.discount_cents, 1950 if works else 0)
                self.assertEqual(rule in pricing.offered_discounts(role=role, service_keys=[], on=self.today), works)

    def test_unapproved_hidden_rule(self):
        item = make_price()
        for rule in (make_rule(approved=False), make_rule(active=False),
                     make_rule(valid_to=self.today - timedelta(days=1))):
            result = quote(listed(item), discount=rule)
            self.assertEqual((result.problems, result.discount_cents), (('bad_discount',), 0))
        self.assertEqual(pricing.offered_discounts(role='owner', service_keys=[], on=self.today), [])

    def test_offered_by_service(self):
        everywhere, embassy = make_rule(), make_rule(service_keys=['embassy'])

        def offered(*keys):
            return pricing.offered_discounts(role='agent', service_keys=keys, on=self.today)

        self.assertEqual(offered('embassy'), [everywhere, embassy])
        self.assertEqual(offered('apostille'), [everywhere])
        self.assertEqual(offered(), [everywhere, embassy])

    def test_500_random_carts(self):
        items = [make_price(amount_cents=cents, discountable=cents != 777, kind=kind)
                 for cents, kind in ((1, 'service'), (99, 'service'), (777, 'service'), (12345, 'service'),
                                     (5000, 'gov_fee'))]
        rules = [None, make_rule(percent_bp=1, cap_cents=100000), make_rule(percent_bp=5000, cap_cents=700),
                 make_rule(percent_bp=3333, cap_cents=10**8),
                 make_rule(kind='manual', percent_bp=0, cap_cents=10**6)]
        random.seed(14)
        for _ in range(500):
            lines = [listed(random.choice(items), random.randint(1, 99)) if random.random() < .6
                     else typed(random.randint(1, 9000), quantity=random.randint(1, 99),
                                kind=random.choice(pricing.TYPED_KINDS))
                     for _ in range(random.randint(1, 25))]
            rule, plan = random.choice(rules), random.choice(('full', 'deposit'))
            room = sum(line.quantity * item.amount_cents for line in lines for item in items[:4]
                       if item.pk == line.price_item_id and item.discountable)
            amount = random.randint(1, min(room, 10**6)) if rule and rule.kind == 'manual' and room else None
            result = quote(*lines, discount=rule, amount=amount, plan=plan)

            self.assertEqual(result.total_cents, sum(line.total_cents for line in result.lines))
            self.assertEqual(result.total_cents, result.subtotal_cents - result.discount_cents)
            for line in result.lines:
                gross = line.quantity * line.unit_cents
                self.assertEqual(line.total_cents, gross - line.discount_cents)
                self.assertTrue(0 <= line.discount_cents <= gross)
                if line.kind != 'service' or line.price_item_id is None:
                    self.assertEqual(line.discount_cents, 0)
            if rule is not None:
                self.assertLessEqual(result.discount_cents, rule.cap_cents)
            if amount is not None:
                self.assertEqual(result.discount_cents, amount)
            if plan == 'deposit':
                self.assertEqual(result.deposit_cents + result.balance_cents, result.total_cents)
                self.assertIn(result.deposit_cents - result.balance_cents, (0, 1))
            self.assertEqual(result, quote(*lines, discount=rule, amount=amount, plan=plan))


class PriceChangedTests(BillingTestCase):
    def setUp(self):
        super().setUp()
        self.item = make_price(amount_cents=10000)
        self.rule = make_rule(cap_cents=5000)
        self.invoice = make_invoice(discount_rule=self.rule)
        result = quote(listed(self.item, 2), typed(700, kind='gov_fee'), discount=self.rule)
        InvoiceLine.objects.bulk_create([
            InvoiceLine(invoice=self.invoice, position=number, **vars(line))
            for number, line in enumerate(result.lines, start=1)])

    def test_unchanged(self):
        self.assertFalse(pricing.price_changed(self.invoice))

    def test_each_change(self):
        for row, fields in ((self.item, {'amount_cents': 9000}), (self.item, {'version': 2}),
                            (self.item, {'approved': False}), (self.item, {'active': False}),
                            (self.item, {'valid_to': business_today() - timedelta(days=1)}),
                            (self.item, {'kind': 'other'}), (self.item, {'discountable': False}),
                            (self.rule, {'percent_bp': 900}), (self.rule, {'cap_cents': 1999}),
                            (self.rule, {'approved': False}), (self.rule, {'service_keys': ['embassy']})):
            with self.subTest(fields=fields):
                manager = type(row).objects.filter(pk=row.pk)
                before = manager.values(*fields).get()
                manager.update(**fields)
                self.invoice.refresh_from_db()
                self.assertTrue(pricing.price_changed(self.invoice))
                manager.update(**before)

    def test_a_discount_without_a_rule(self):
        self.invoice.discount_rule = None
        self.assertTrue(pricing.price_changed(self.invoice))

    def test_manual_rule_over_a_lower_cap(self):
        rule = make_rule(kind='manual', percent_bp=0, cap_cents=500)
        result = quote(listed(self.item), discount=rule, amount=500)
        invoice = make_invoice(discount_rule=rule)
        InvoiceLine.objects.create(invoice=invoice, position=1, **vars(result.lines[0]))
        self.assertFalse(pricing.price_changed(invoice))
        DiscountRule.objects.filter(pk=rule.pk).update(cap_cents=499)
        invoice.refresh_from_db()
        self.assertTrue(pricing.price_changed(invoice))


class DueDateTests(BillingTestCase):
    today = date(2026, 12, 4)

    def test_defaults(self):
        self.assertEqual(pricing.due_dates('full', today=self.today), {'due_full': date(2026, 12, 11)})
        self.assertEqual(pricing.due_dates('deposit', today=self.today),
                         {'due_deposit': date(2026, 12, 7), 'due_balance': date(2026, 12, 18)})

    def test_defaults_of_the_owner_are_always_valid(self):
        control = flags.control()
        for full, deposit, balance in ((0, 0, 0), (200, 10, 3), (1, 95, 2)):
            control.due_days_full, control.due_days_deposit, control.due_days_balance = full, deposit, balance
            control.save()
            for plan in ('full', 'deposit'):
                dates = pricing.due_dates(plan, today=self.today)
                self.assertEqual(pricing.check_due_dates(plan, dates, today=self.today), [])

    def test_check(self):
        def day(days):
            return self.today + timedelta(days=days)

        for plan, dates, problems in (
                ('full', {'due_full': day(0)}, []), ('full', {'due_full': day(90)}, []),
                ('full', {'due_full': day(-1)}, ['due_past:due_full']),
                ('full', {'due_full': day(91)}, ['due_far:due_full']),
                ('full', {}, ['due_missing:due_full']),
                ('full', {'due_full': day(1), 'due_deposit': day(-5)}, []),
                ('deposit', {'due_deposit': day(3), 'due_balance': day(3)}, []),
                ('deposit', {'due_deposit': day(4), 'due_balance': day(3)}, ['due_order:due_balance']),
                ('deposit', {'due_deposit': day(-1), 'due_balance': None},
                 ['due_past:due_deposit', 'due_missing:due_balance'])):
            with self.subTest(plan=plan, dates=dates):
                self.assertEqual(pricing.check_due_dates(plan, dates, today=self.today), problems)


class LiveCheckTests(BillingTestCase):
    def test_only_production_with_test_only(self):
        for environment, test_only, result in (('production', 'on', True), ('production', 'off', False),
                                               ('sandbox', 'on', False), ('fake', 'on', False)):
            with override_settings(SQUARE_ENVIRONMENT=environment, INVOICES_TEST_ONLY=test_only):
                self.assertEqual(limits.live_check(), result)

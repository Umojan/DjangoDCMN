"""Drafts: who pays, saving, the numbers that can be sent, limits, audit (DESIGN §1.12, §2.2, §6.3)."""

import json
from datetime import timedelta

from django.test import override_settings

from billing import audit, drafts, flags, limits, pricing
from billing.errors import ConfirmRefused
from billing.models import DiscountRule, Invoice, InvoiceAction, InvoiceLine
from billing.pricing import LineInput, business_today
from billing.sources import SourceRecord
from billing.tests.support import (
    BillingTestCase, make_account, make_invoice, make_line, make_manual, make_price, make_published, make_user,
)
from billing.types import CustomerChoice, ExtraConfirm, PaymentInput, RecipientInput

JANE = RecipientInput('ZZ TEST Jane Doe', ' Jane.Doe@Example.com ', '(202) 555-0123')
FEE = LineInput(kind='gov_fee', quantity=1, name='Fee', unit_cents=5000)


def source(**fields):
    return SourceRecord(**({
        'module': 'Apostille_Services', 'record_id': '1', 'code': 'AP', 'title': 'AP 1', 'url': '', 'name': JANE.name,
        'email': JANE.email, 'phone': JANE.phone, 'contact_id': '6686316000000900001', 'quote_id': None,
        'is_test': True, 'quantity': 1, 'details': (), 'payment_hint': '', 'has_payment': False} | fields))


def payment(plan='full', **fields):
    return PaymentInput(**({
        'plan': plan, 'due_full': None, 'due_deposit': None, 'due_balance': None, 'title': 'Apostille Service',
        'location_id': 'L1', **pricing.due_dates(plan, today=business_today())} | fields))


class NormaliseTests(BillingTestCase):
    def test_good(self):
        who = drafts.normalise(JANE)
        self.assertEqual((who.name, who.email, who.phone_e164, who.problems),
                         ('ZZ TEST Jane Doe', 'jane.doe@example.com', '+12025550123', ()))
        again = drafts.normalise(RecipientInput('x', 'JANE.DOE@example.com', '+1 202 555 0123'))
        self.assertEqual((who.email_hash, who.phone_hash), (again.email_hash, again.phone_hash))
        self.assertEqual(len({who.email_hash, who.phone_hash, ''}), 3)

    def test_problems(self):
        for email, phone, problems in (
                ('', '', ('no_recipient',)), ('a@b', '', ('bad_email', 'no_recipient')),
                ('', '12', ('bad_phone', 'no_recipient')), ('a@example.com', '12', ('bad_phone',)),
                ('a b@example.com', '2025550123', ('bad_email',)), ('a@example.com', '', ()),
                ('', '2025550123', ()), (f'{"a" * 250}@example.com', '', ('bad_email', 'no_recipient'))):
            with self.subTest(email=email, phone=phone):
                who = drafts.normalise(RecipientInput('x', email, phone))
                self.assertEqual(who.problems, problems)
                self.assertEqual(bool(who.email), 'bad_email' not in problems and bool(email))
                self.assertEqual((who.email_hash == '', who.phone_hash == ''), (who.email == '', who.phone_e164 == ''))

    def test_bad_phone_stays_in_the_form_only(self):
        who = drafts.normalise(RecipientInput('x', 'a@example.com', ' 555-12\x00 '))
        self.assertEqual((who.phone_e164, who.phone_raw, who.phone_hash), ('', '555-12', ''))


class DraftCase(BillingTestCase):
    def setUp(self):
        super().setUp()
        self.account, self.user = make_account(), make_user()
        self.actor = {'kind': 'staff', 'staff_user_id': self.user.pk, 'login': 'person@example.com'}
        self.draft = drafts.open_draft(self.account, self.user, source=source())

    def save(self, *lines, rev=None, recipient=JANE, choice=None, pay=None, scan_id='', extra=None, delivery=None,
             role='agent'):
        return drafts.save(self.draft, rev=self.draft.revision if rev is None else rev, recipient=recipient,
                           choice=choice, lines=lines or (FEE,), payment=pay or payment(), scan_id=scan_id,
                           extra=extra, delivery=delivery, role=role, actor=self.actor)


class OpenTests(DraftCase):
    def test_prefilled(self):
        draft = self.draft
        self.assertEqual((draft.stage, draft.account, draft.origin_account, draft.owner, draft.environment),
                         ('building', self.account, self.account, self.user, 'fake'))
        self.assertEqual((draft.recipient_name, draft.recipient_email, draft.recipient_phone, draft.title),
                         ('ZZ TEST Jane Doe', 'jane.doe@example.com', '+12025550123', 'Apostille Service'))
        self.assertEqual((draft.party_key, draft.zoho_contact_id), ('zc:6686316000000900001', '6686316000000900001'))
        self.assertEqual(draft.email_hash, drafts.normalise(JANE).email_hash)

    def test_without_a_contact(self):
        account = make_account(module='Contacts')
        draft = drafts.open_draft(account, self.user, source=source(contact_id=None))
        self.assertEqual((draft.party_key, draft.title), (f'rec:Contacts:{account.record_id}', ''))

    def test_one_per_record_and_login(self):
        again = drafts.open_draft(self.account, self.user, source=source(name='Other'))
        self.assertEqual((again.pk, again.recipient_name), (self.draft.pk, 'ZZ TEST Jane Doe'))
        self.assertNotEqual(drafts.open_draft(self.account, make_user(), source=source()).pk, self.draft.pk)
        self.assertNotEqual(drafts.open_draft(make_account(), self.user, source=source()).pk, self.draft.pk)

    def test_not_while_the_own_send_is_running(self):
        Invoice.objects.filter(pk=self.draft.pk).update(stage='sending')
        with self.assertRaises(ConfirmRefused) as refused:
            drafts.open_draft(self.account, self.user, source=source())
        self.assertEqual(refused.exception.code, 'in_flight')

    def test_find_is_scoped(self):
        key = str(self.draft.public_id)
        self.assertEqual(drafts.find_draft(key, account=self.account, user=self.user), self.draft)
        for public_id, account, user in ((key, make_account(), self.user), (key, self.account, make_user()),
                                         (str(self.draft.pk), self.account, self.user), ('', self.account, self.user),
                                         (str(make_manual().public_id), self.account, self.user)):
            self.assertIsNone(drafts.find_draft(public_id, account=account, user=user))
        Invoice.objects.filter(pk=self.draft.pk).update(stage='published')
        self.assertIsNone(drafts.find_draft(key, account=self.account, user=self.user))

    def test_start_over(self):
        drafts.start_over(self.draft, actor=self.actor)
        self.assertEqual(self.draft.stage, 'discarded')
        self.assertEqual(InvoiceAction.objects.get().kind, 'discarded')
        with self.assertRaises(ConfirmRefused):
            drafts.start_over(self.draft, actor=self.actor)
        self.assertNotEqual(drafts.open_draft(self.account, self.user, source=source()).pk, self.draft.pk)


class SaveTests(DraftCase):
    def test_everything_is_stored(self):
        item = make_price(amount_cents=10000)
        rule = DiscountRule.objects.create(code='follow-up', name='Follow-up', kind='percent', percent_bp=1000,
                                           cap_cents=5000, roles=['agent'], approved=True, approved_on='2026-12-01',
                                           approval_note='test')
        scan = '7b3c8c4e-13f5-4a57-8d2a-0f3f0b1a2c3d'
        quote = self.save(
            LineInput(kind='other', quantity=2, price_item_id=item.pk, note='two copies'), FEE,
            choice=CustomerChoice('cus_1', add_email=True), scan_id=scan, delivery='email',
            pay=payment('deposit', discount_code='follow-up', discount_note='repeat client'))
        self.assertEqual(quote.problems, ())
        draft = Invoice.objects.get(pk=self.draft.pk)
        self.assertEqual((draft.subtotal_cents, draft.discount_cents, draft.total_cents, draft.deposit_cents,
                          draft.balance_cents_planned), (25000, 2000, 23000, 11500, 11500))
        self.assertEqual((draft.customer_choice, str(draft.scan_id), draft.delivery, draft.discount_rule,
                          draft.discount_note, draft.location_id, draft.revision),
                         ({'customer_id': 'cus_1', 'add_email': True, 'add_phone': False, 'checked': False}, scan,
                          'email', rule, 'repeat client', 'L1', 1))
        self.assertIsNone(draft.due_full)
        self.assertEqual([(line.position, line.name, line.kind, line.price_item, line.total_cents, line.note)
                          for line in draft.lines.all()],
                         [(1, 'DC apostille', 'service', item, 18000, 'two copies'),
                          (2, 'Fee', 'gov_fee', None, 5000, '')])
        self.assertIsNone(limits.check_amounts(draft, role='agent'))
        self.assertFalse(pricing.price_changed(draft))

    def test_stale_revision(self):
        self.save()
        for rev in (0, 2):
            with self.assertRaises(ConfirmRefused) as refused:
                self.save(rev=rev)
            self.assertEqual(refused.exception.code, 'stale_draft')
        self.save(rev=1)
        Invoice.objects.filter(pk=self.draft.pk).update(stage='queued')
        with self.assertRaises(ConfirmRefused):
            self.save(rev=2)

    def test_a_draft_with_a_problem_can_not_be_sent(self):
        self.save(delivery='email')
        self.assertIsNone(limits.check_amounts(self.draft, role='agent'))
        past = business_today() - timedelta(days=1)
        for kwargs, problem in (
                ({'lines': (FEE, LineInput('gov_fee', 1, 'Fee', 0))}, 'bad_amount:2'),
                ({'recipient': RecipientInput('x', '', '')}, 'no_recipient'),
                ({'recipient': RecipientInput('x', 'bad', '2025550123')}, 'bad_email'),
                ({'pay': payment(title='Free text')}, 'bad_title'),
                ({'pay': payment(plan='full', due_full=past)}, 'due_past:due_full'),
                ({'pay': payment(discount_code='nothing')}, 'bad_discount'),
                ({'extra': ExtraConfirm(True, ' x ')}, 'extra_reason'),
                ({'recipient': RecipientInput('x', '', '2025550123'), 'delivery': 'email'}, 'no_email'),
                ({'delivery': 'fax'}, 'bad_delivery')):
            with self.subTest(problem=problem):
                lines = kwargs.pop('lines', (FEE,))
                quote = self.save(*lines, **kwargs)
                self.assertIn(problem, quote.problems)
                self.draft.refresh_from_db()
                self.assertEqual(limits.check_amounts(self.draft, role='manager'), 'stale_draft')
                self.save()
                self.assertIsNone(limits.check_amounts(self.draft, role='agent'))

    def test_no_plan_chosen(self):
        quote = self.save(pay=PaymentInput(plan='', due_full=None, due_deposit=None, due_balance=None,
                                           title='Apostille Service', location_id=''))
        self.assertEqual(quote.problems, ('bad_plan',))
        self.assertEqual((quote.total_cents, self.draft.total_cents, self.draft.payment_plan), (5000, 0, ''))

    def test_bad_phone_is_no_problem(self):
        quote = self.save(recipient=RecipientInput('x', 'a@example.com', '12'))
        self.assertEqual(quote.problems, ())
        self.assertEqual((self.draft.recipient_phone, self.draft.phone_hash), ('12', ''))

    def test_manual_discount_needs_a_reason(self):
        item = make_price(amount_cents=10000)
        DiscountRule.objects.create(code='goodwill', name='Goodwill', kind='manual', cap_cents=1000, roles=['manager'],
                                    approved=True, approved_on='2026-12-01', approval_note='test')
        line = LineInput('service', 1, price_item_id=item.pk)
        for note, role, problems in (('', 'manager', ('discount_reason',)), ('late', 'manager', ()),
                                     ('late', 'agent', ('bad_discount',))):
            quote = self.save(line, role=role, pay=payment(discount_code='goodwill', discount_cents=1000,
                                                           discount_note=note))
            self.assertEqual(quote.problems, problems)

    def test_extra_charge(self):
        self.save(extra=ExtraConfirm(True, 'second document'))
        self.assertEqual((self.draft.is_extra, self.draft.extra_reason, self.draft.extra_confirmed_by),
                         (True, 'second document', self.actor))
        for extra in (None, ExtraConfirm(False, 'second document')):
            self.save(extra=extra)
            self.assertEqual((self.draft.is_extra, self.draft.extra_reason, self.draft.extra_confirmed_by),
                             (False, '', {}))

    def test_delivery(self):
        self.save(delivery='email')
        self.save()
        self.assertEqual(self.draft.delivery, 'email')
        self.save(recipient=RecipientInput('x', '', '2025550123'))
        self.assertEqual(self.draft.delivery, '')
        with self.assertRaises(ConfirmRefused):
            drafts.set_delivery(self.draft, rev=self.draft.revision, delivery='email')
        drafts.set_delivery(self.draft, rev=self.draft.revision, delivery='link')
        self.assertEqual((self.draft.delivery, self.draft.revision), ('link', 3))
        for rev, delivery in ((2, 'link'), (3, 'fax')):
            with self.assertRaises(ConfirmRefused):
                drafts.set_delivery(self.draft, rev=rev, delivery=delivery)

    def test_another_office_forgets_the_time_zone(self):
        Invoice.objects.filter(pk=self.draft.pk).update(location_id='L1', timezone='America/New_York')
        self.save()
        self.assertEqual(self.draft.timezone, 'America/New_York')
        self.save(pay=payment(location_id='L2'))
        self.assertEqual((self.draft.location_id, self.draft.timezone), ('L2', ''))

    def test_bad_scan_id(self):
        self.save(scan_id='x')
        self.assertIsNone(self.draft.scan_id)

    @override_settings(SQUARE_ENVIRONMENT='production', INVOICES_TEST_ONLY='on')
    def test_live_check_cap(self):
        dollar = LineInput('other', 1, 'Test charge', 100)
        self.assertEqual(self.save(dollar).problems, ())
        self.assertEqual(self.save(dollar, pay=payment('deposit')).problems, ())
        self.assertEqual((self.draft.deposit_cents, self.draft.balance_cents_planned), (50, 50))
        self.assertIsNone(limits.check_amounts(self.draft, role='agent'))
        self.assertEqual(self.save(LineInput('other', 1, 'Test charge', 101)).problems, ('over_limit',))

    def test_copy_lines(self):
        item = make_price(amount_cents=10000)
        self.save(LineInput('service', 2, price_item_id=item.pk, note='n'), FEE, pay=payment('deposit'))
        Invoice.objects.filter(pk=self.draft.pk).update(stage='published', square_status='CANCELED',
                                                        return_code='', square_invoice_id='inv_1')
        self.draft.refresh_from_db()
        existing = make_invoice(self.account, owner=self.user)
        make_line(existing)
        copy = drafts.copy_lines(self.draft, self.user)
        self.assertEqual((copy.pk, copy.stage, copy.payment_plan, copy.square_invoice_id, copy.total_cents,
                          copy.recipient_email, copy.generation),
                         (existing.pk, 'building', 'deposit', '', 0, 'jane.doe@example.com', 0))
        self.assertEqual(drafts.line_inputs(copy), drafts.line_inputs(self.draft))
        self.assertEqual(copy.due_deposit, pricing.due_dates('deposit', today=business_today())['due_deposit'])
        self.assertEqual(limits.check_amounts(copy, role='owner'), 'stale_draft')   # once through the form
        with self.assertRaises(ConfirmRefused):
            drafts.copy_lines(make_manual(self.account), self.user)

    def test_copy_lines_for_another_login(self):
        self.save()
        Invoice.objects.filter(pk=self.draft.pk).update(stage='published')
        self.draft.refresh_from_db()
        copy = drafts.copy_lines(self.draft, make_user('manager'))
        self.assertNotEqual(copy.pk, self.draft.pk)
        self.assertEqual((copy.origin_account, copy.zoho_contact_id), (self.account, self.draft.zoho_contact_id))


class LimitTests(BillingTestCase):
    def frozen(self, *lines, **fields):
        invoice = make_invoice(**fields)
        for line in lines:
            make_line(invoice, **line)
        total = sum(line.total_cents for line in invoice.lines.all())
        values = {'subtotal_cents': sum(line.quantity * line.unit_cents for line in invoice.lines.all()),
                  'discount_cents': sum(line.discount_cents for line in invoice.lines.all()), 'total_cents': total}
        if invoice.payment_plan == 'deposit':
            values |= {'deposit_cents': (total + 1) // 2, 'balance_cents_planned': total // 2}
        Invoice.objects.filter(pk=invoice.pk).update(**values)
        invoice.refresh_from_db()
        return invoice

    def test_caps(self):
        item = make_price(amount_cents=500000)
        for unit, quantity, listed, agent, manager in (
                (150000, 1, False, None, None), (150001, 1, False, 'over_limit', None),
                (75001, 2, False, 'over_limit', None), (1000001, 1, False, 'over_limit', 'over_limit'),
                (500000, 1, True, None, None), (500000, 2, True, 'over_limit', None),
                (500000, 6, True, 'over_limit', 'over_limit')):
            invoice = self.frozen({'unit_cents': unit, 'quantity': quantity, 'price_item': item if listed else None,
                                   'kind': 'service' if listed else 'other'})
            with self.subTest(unit=unit, quantity=quantity):
                self.assertEqual(limits.check_amounts(invoice, role='agent'), agent)
                for role in ('manager', 'owner'):
                    self.assertEqual(limits.check_amounts(invoice, role=role), manager)

    def test_lines_other_charge_and_discount_role(self):
        self.assertIsNone(limits.check_amounts(self.frozen(*[{'unit_cents': 100}] * 25), role='agent'))
        self.assertEqual(limits.check_amounts(self.frozen(*[{'unit_cents': 100}] * 26), role='owner'), 'over_limit')
        other, control = self.frozen({'kind': 'other'}), flags.control()
        control.other_charge_managers_only = True
        control.save()
        self.assertEqual([limits.check_amounts(other, role=role) for role in ('agent', 'manager')],
                         ['over_limit', None])
        rule = DiscountRule.objects.create(code='m', name='m', kind='percent', percent_bp=1, cap_cents=1,
                                           roles=['manager'])
        item = make_price(amount_cents=10000)
        invoice = self.frozen({'price_item': item, 'discount_cents': 1}, discount_rule=rule)
        self.assertEqual([limits.check_amounts(invoice, role=role) for role in ('agent', 'manager')],
                         ['over_limit', None])

    def test_numbers_that_do_not_agree(self):
        good = self.frozen({'unit_cents': 10001}, payment_plan='deposit')
        self.assertIsNone(limits.check_amounts(good, role='agent'))
        for fields in ({'total_cents': 10000}, {'total_cents': 99}, {'subtotal_cents': 1}, {'discount_cents': 1},
                       {'deposit_cents': 5000, 'balance_cents_planned': 5001}, {'payment_plan': ''}):
            before = {name: getattr(good, name) for name in fields}
            for name, value in fields.items():
                setattr(good, name, value)
            self.assertEqual(limits.check_amounts(good, role='owner'), 'stale_draft', fields)
            for name, value in before.items():
                setattr(good, name, value)
        InvoiceLine.objects.filter(invoice=good).update(total_cents=1)
        self.assertEqual(limits.check_amounts(good, role='owner'), 'stale_draft')
        self.assertEqual(limits.check_amounts(make_invoice(), role='owner'), 'stale_draft')

    def test_small_deposit(self):
        invoice = self.frozen({'unit_cents': 198}, payment_plan='deposit')
        self.assertEqual(limits.check_amounts(invoice, role='owner'), 'stale_draft')

    @override_settings(SQUARE_ENVIRONMENT='production', INVOICES_TEST_ONLY='on')
    def test_live_check(self):
        for cents, code in ((100, None), (101, 'over_limit')):
            self.assertEqual(limits.check_amounts(self.frozen({'unit_cents': cents}), role='owner'), code)

    def test_rates(self):
        account, other = make_account(), make_account()
        for _ in range(3):
            self.assertIsNone(limits.check_rates(account))
            limits.count_send(account)
        self.assertEqual(limits.check_rates(account), 'rate')
        self.assertIsNone(limits.check_rates(other))
        for _ in range(37):
            limits.count_send(make_account())
        self.assertEqual(limits.check_rates(other), 'rate')


class AuditTests(BillingTestCase):
    def test_record(self):
        invoice = make_published()
        action = audit.record('published', caller='panel', invoice=invoice, ip='192.0.2.1', data={'total_cents': 1},
                              actor={'kind': 'staff', 'staff_user_id': 7, 'login': 'person@example.com'})
        self.assertEqual((action.account, action.actor, action.data, action.ip),
                         (invoice.account, {'kind': 'staff', 'staff_user_id': 7}, {'total_cents': 1}, '192.0.2.1'))
        self.assertNotIn('example.com', json.dumps([action.actor, action.data]))

    def test_without_a_record(self):
        action = audit.record('paused', caller='admin', actor={'kind': 'admin', 'staff_user_id': 1})
        self.assertIsNone(action.account)
        self.assertEqual(audit.record('mismatch', caller='system', actor=audit.SYSTEM,
                                      account=make_account()).actor, {'kind': 'system'})

    def test_unknown_words(self):
        for kind, caller in (('made_up', 'panel'), ('published', 'cron')):
            with self.assertRaises(ValueError):
                audit.record(kind, caller=caller, actor=audit.SYSTEM)
        self.assertEqual(len(audit.KINDS), 29)

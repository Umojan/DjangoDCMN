"""Admin: who may see and edit, price approval, the control row, read-only audit (DESIGN §6.4)."""

from unittest.mock import patch

from django.contrib import admin
from django.forms.models import model_to_dict
from django.test import RequestFactory
from django.urls import reverse

from billing import flags
from billing.admin import OWNER_NOTE
from billing.models import BillingControl, BillingLock, DiscountRule, Invoice, InvoiceAction, PriceItem
from billing.pricing import business_today, offered_discounts
from billing.tests.support import (
    BillingTestCase, make_account, make_invoice, make_line, make_price, make_published, make_user,
)

EDITABLE = {PriceItem, DiscountRule, BillingControl}


def form_data(obj, **changes):
    values = model_to_dict(obj) | changes
    return {name: '' if value is None else value for name, value in values.items()
            if value is not False and name not in ('approved_by', 'approved_on', 'version')}


class AdminCase(BillingTestCase):
    def setUp(self):
        super().setUp()
        self.owner, self.root = make_user('owner'), make_user(None, is_superuser=True)

    def edit(self, obj, user, **changes):
        self.client.force_login(user)
        values = form_data(obj, **changes)
        url = reverse(f'admin:billing_{obj._meta.model_name}_change', args=[obj.pk])
        response = self.client.post(url, values)
        obj.refresh_from_db()
        return response

    def approval(self, obj):
        return obj.approved, obj.approved_by, obj.approved_on, obj.approval_note


class PermissionTests(AdminCase):
    def test_who(self):
        models = [model for model in admin.site._registry if model._meta.app_label == 'billing']
        self.assertEqual(len(models), 9)
        self.assertNotIn(BillingLock, models)
        for user, sees in ((make_user('agent'), False), (make_user('manager'), False), (make_user(None), False),
                           (make_user('owner', is_staff=False), False), (self.owner, True), (self.root, True)):
            request = RequestFactory().get('/')
            request.user = user
            for model in models:
                page = admin.site._registry[model]
                edits = sees and model in EDITABLE
                with self.subTest(model=model.__name__, user=user.username):
                    self.assertEqual(page.has_module_permission(request), sees)
                    self.assertEqual(page.has_view_permission(request), sees)
                    self.assertEqual(page.has_change_permission(request), edits)
                    self.assertEqual(page.has_add_permission(request), edits and model is not BillingControl)
                    self.assertFalse(page.has_delete_permission(request))

    def test_pages_open(self):
        invoice = make_published()
        make_line(invoice)
        item = make_price()
        rule = DiscountRule.objects.create(code='r', name='r', kind='percent', percent_bp=100, cap_cents=100)
        InvoiceAction.objects.create(kind='published', caller='panel', invoice=invoice)
        self.client.force_login(self.owner)
        for model in admin.site._registry:
            if model._meta.app_label == 'billing':
                url = reverse(f'admin:billing_{model._meta.model_name}_changelist')
                self.assertEqual(self.client.get(url).status_code, 200, url)
        for obj in (invoice, item, rule, flags.control(), InvoiceAction.objects.get()):
            url = reverse(f'admin:billing_{obj._meta.model_name}_change', args=[obj.pk])
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.client.force_login(make_user('manager'))
        url = reverse('admin:billing_priceitem_change', args=[item.pk])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_audit_is_read_only_for_everybody(self):
        action = InvoiceAction.objects.create(kind='published', caller='panel')
        self.client.force_login(self.root)
        base = 'admin:billing_invoiceaction_'
        self.client.post(reverse(f'{base}change', args=[action.pk]), {'kind': 'changed'})
        self.client.post(reverse(f'{base}delete', args=[action.pk]), {'post': 'yes'})
        self.client.post(reverse(f'{base}changelist'), {'action': 'delete_selected', '_selected_action': action.pk,
                                                        'post': 'yes'})
        action.refresh_from_db()
        self.assertEqual(action.kind, 'published')


class PriceApprovalTests(AdminCase):
    def test_approval_needs_a_note(self):
        item = make_price(approved=False)
        for user in (self.owner, self.root):
            self.assertContains(self.edit(item, user, approved='on'), 'Write where the approval is.')
            self.assertFalse(item.approved)
        self.edit(item, self.root, approved='on', approval_note='mail of 4 Dec')
        self.assertEqual(self.approval(item), (True, self.root, business_today(), 'mail of 4 Dec'))
        action = InvoiceAction.objects.get(kind='price_changed')
        self.assertEqual((action.caller, action.actor, action.data),
                         ('admin', {'kind': 'admin', 'staff_user_id': self.root.pk},
                          {'code': item.code, 'version': 2, 'before': {'approved': False},
                           'after': {'approved': True}}))

    def test_the_owner_changes_an_amount(self):
        item = make_price(amount_cents=19500)
        self.edit(item, self.owner, amount_cents=20000)
        self.assertEqual((item.amount_cents, item.version), (20000, 2))
        self.assertEqual(self.approval(item), (True, self.owner, business_today(), OWNER_NOTE))
        data = InvoiceAction.objects.get(kind='price_changed').data
        self.assertEqual((data['before'], data['after']), ({'amount_cents': 19500}, {'amount_cents': 20000}))

    def test_the_owner_approves_with_the_amount(self):
        item = make_price(approved=False)
        self.edit(item, self.owner, amount_cents=20000, approved='on')
        self.assertEqual(self.approval(item), (True, self.owner, business_today(), OWNER_NOTE))

    def test_the_owner_edit_never_approves_by_itself(self):
        item = make_price(approved=False)
        self.edit(item, self.owner, amount_cents=20000)
        self.assertFalse(item.approved)

    def test_somebody_else_changes_money_and_the_approval_goes(self):
        for field, value in (('amount_cents', 1), ('min_cents', 5), ('max_cents', 5), ('kind', 'other'),
                             ('valid_from', '2026-01-01'), ('valid_to', '2030-01-01')):
            item = make_price()
            self.edit(item, self.root, **{field: value})
            with self.subTest(field=field):
                self.assertEqual(self.approval(item), (False, None, None, ''))
                self.assertEqual(item.version, 2)

    def test_somebody_else_with_a_new_note(self):
        item = make_price()
        self.edit(item, self.root, amount_cents=20000, approval_note='mail of 5 Dec')
        self.assertEqual(self.approval(item), (True, self.root, business_today(), 'mail of 5 Dec'))

    def test_other_fields_keep_the_approval(self):
        item = make_price()
        self.edit(item, self.root, sort=5, source_note='x')
        self.assertTrue(item.approved)
        self.assertEqual((item.version, InvoiceAction.objects.count()), (1, 0))
        self.edit(item, self.root, name='New name')
        self.assertEqual((item.approved, item.version), (True, 2))   # an open draft must see the new name

    def test_bad_values(self):
        item = make_price()
        for changes in ({'amount_cents': 0}, {'amount_cents': -5}, {'amount_cents': ''}, {'kind': 'tax'},
                        {'min_cents': 10, 'max_cents': 5}, {'valid_from': '2026-02-01', 'valid_to': '2026-01-01'}):
            self.assertEqual(self.edit(item, self.owner, **changes).status_code, 200, changes)
            self.assertEqual((item.amount_cents, item.version), (19500, 1))

    def test_code_does_not_change(self):
        item = make_price()
        code = item.code
        self.edit(item, self.owner, code='other', name='x')
        self.assertEqual(item.code, code)

    def test_add(self):
        self.client.force_login(self.root)
        base = {'code': 'new', 'kind': 'service', 'name': 'New', 'amount_cents': 500, 'discountable': 'on',
                'active': 'on', 'sort': 0}
        url = reverse('admin:billing_priceitem_add')
        self.assertEqual(self.client.post(url, base).status_code, 302)
        self.assertFalse(PriceItem.objects.get(code='new').approved)
        self.client.post(url, base | {'code': 'new2', 'approved': 'on', 'approval_note': 'mail'})
        self.assertEqual(self.approval(PriceItem.objects.get(code='new2'))[:2], (True, self.root))
        self.assertEqual(InvoiceAction.objects.filter(kind='price_changed').count(), 2)

    def test_discount_rule(self):
        rule = DiscountRule.objects.create(code='r', name='r', kind='percent', percent_bp=1000, cap_cents=5000,
                                           roles=['agent'], approved=True, approved_on='2026-12-01',
                                           approval_note='test')
        self.edit(rule, self.root, cap_cents=900000)
        self.assertEqual((rule.approved, rule.version), (False, 2))
        self.edit(rule, self.owner, approved='on', cap_cents=6000)
        self.assertEqual(self.approval(rule), (True, self.owner, business_today(), OWNER_NOTE))
        self.edit(rule, self.root, roles=['agent', 'manager'])
        self.assertFalse(rule.approved)
        for changes in ({'cap_cents': 0}, {'percent_bp': 0}, {'percent_bp': 5001}, {'kind': 'fixed'},
                        {'roles': ['boss']}, {'roles': []}, {'service_keys': ['nothing']}):
            self.assertEqual(self.edit(rule, self.owner, **changes).status_code, 200, changes)
            self.assertEqual(rule.version, 4)

    def test_a_new_discount_is_offered_after_the_checklist(self):
        """Step L4 of the owner: ticks and plain words, and a rule that nobody could use is refused."""
        self.client.force_login(self.owner)
        url = reverse('admin:billing_discountrule_add')
        page = self.client.get(url)
        for text in ('type="checkbox" name="roles" value="agent"', 'value="apostille"', '1000 = 10%', '5000 = $50.00'):
            self.assertContains(page, text)
        data = {'code': 'follow-up-10', 'name': 'Follow-up 10%', 'kind': 'percent', 'percent_bp': '1000',
                'cap_cents': '5000', 'active': 'on', 'approved': 'on', 'approval_note': 'email of Dec 20'}
        self.assertContains(self.client.post(url, data), 'This field is required.')
        self.assertFalse(DiscountRule.objects.exists())
        self.assertEqual(self.client.post(url, data | {'roles': ['agent', 'manager']}).status_code, 302)
        rule = DiscountRule.objects.get()
        self.assertEqual((rule.roles, rule.service_keys), (['agent', 'manager'], []))
        self.assertEqual(list(offered_discounts(role='agent', service_keys=('apostille',), on=business_today())), [rule])
        self.edit(rule, self.owner, service_keys=['apostille', 'embassy'])
        self.assertEqual(rule.service_keys, ['apostille', 'embassy'])
        self.edit(rule, self.owner, service_keys=[])
        self.assertEqual(rule.service_keys, [])


class ControlTests(AdminCase):
    def test_pause(self):
        control = flags.control()
        self.edit(control, self.owner, paused='on', reason='Call Jane at 202-555-0123')
        self.assertEqual(flags.paused(), (True, 'Call Jane at 202-555-0123', self.owner.username))
        action = InvoiceAction.objects.get()
        self.assertEqual((action.kind, action.data), ('paused', {'paused': True}))

    def test_limits_are_audited(self):
        control = flags.control()
        self.edit(control, self.owner, agent_max_total_cents=100)
        action = InvoiceAction.objects.get()
        self.assertEqual((action.kind, action.data['before'], action.data['after']),
                         ('price_changed', {'agent_max_total_cents': 500000}, {'agent_max_total_cents': 100}))
        self.assertEqual(control.changed_by, self.owner)

    def test_bad_values(self):
        control = flags.control()
        for changes in ({'agent_max_total_cents': -1}, {'due_days_full': 91}):
            self.assertEqual(self.edit(control, self.owner, **changes).status_code, 200)
        self.assertEqual((control.agent_max_total_cents, control.due_days_full), (500000, 7))

    def test_not_for_a_manager(self):
        self.assertEqual(self.edit(flags.control(), make_user('manager'), paused='on').status_code, 403)
        self.assertFalse(flags.paused()[0])


class NewLinkTests(AdminCase):
    def test_rotates(self):
        dirty = self.enterContext(patch('billing.zoho_sync.mark_dirty'))
        account = make_account()
        invoice, other = make_published(account), make_invoice()
        self.client.force_login(self.owner)
        self.client.post(reverse('admin:billing_invoice_changelist'),
                         {'action': 'new_link', '_selected_action': [invoice.pk]})
        self.assertNotEqual(Invoice.objects.get(pk=invoice.pk).link_token, invoice.link_token)
        self.assertEqual(Invoice.objects.get(pk=other.pk).link_token, other.link_token)
        self.assertEqual(InvoiceAction.objects.get().kind, 'link_rotated')
        self.assertEqual(list(dirty.call_args.args[0]), [account])

"""Admin of the billing tables (DESIGN §6.2, §6.4).

Groups have no Django permissions: each `has_*_permission` looks at the membership. `billing_owner` and superusers
edit prices, discounts and the control row. Everything else is read only, the audit for superusers too.
"""

from datetime import date

from django import forms
from django.contrib import admin, messages
from django.db import transaction

from quotes.admin import ReadOnlyAdminMixin

from . import audit, flags
from .models import (
    BillingControl, DiscountRule, Invoice, InvoiceAction, InvoiceDecision, InvoiceLine, InvoiceStep, OrderAccount,
    PriceItem, SquareCustomerLink, SquareEvent, new_link_token,
)
from .pricing import MAX_DUE_DAYS, MODULE_SERVICES, TYPED_KINDS, business_today

OWNER_GROUP = 'billing_owner'
OWNER_NOTE = 'edited by owner'


def in_owner_group(user) -> bool:
    return user.is_active and user.is_staff and user.groups.filter(name=OWNER_GROUP).exists()


def may_administer(user) -> bool:
    return (user.is_active and user.is_staff and user.is_superuser) or in_owner_group(user)


def _actor(request) -> dict:
    return {'kind': 'admin', 'staff_user_id': request.user.pk}


class OwnerViewMixin:
    def has_module_permission(self, request):
        return may_administer(request.user)

    def has_view_permission(self, request, obj=None):
        return may_administer(request.user)


class OwnerEditMixin(OwnerViewMixin):
    """Nothing is deleted: a price in use is made inactive."""

    def has_add_permission(self, request, obj=None):
        return may_administer(request.user)

    def has_change_permission(self, request, obj=None):
        return may_administer(request.user)

    def has_delete_permission(self, request, obj=None):
        return False


class ReadOnlyAdmin(ReadOnlyAdminMixin, OwnerViewMixin, admin.ModelAdmin):
    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]


def _plain(value):
    return value.isoformat() if isinstance(value, date) else value


def _values(obj, fields) -> dict:
    return {name: _plain(getattr(obj, name)) for name in fields}


# --- Prices and discounts ---------------------------------------------------------------------------

class OfferedForm(forms.ModelForm):
    editor_is_owner = False
    money_fields: frozenset[str] = frozenset()

    def clean(self):
        data = super().clean()
        if data.get('approved') and not (data.get('approval_note') or '').strip():
            if self.editor_is_owner and self.money_fields & set(self.changed_data):
                data['approval_note'] = OWNER_NOTE   # the owner's own edit is the written confirmation
            else:
                self.add_error('approval_note', 'Write where the approval is.')
        start, end = data.get('valid_from'), data.get('valid_to')
        if start and end and end < start:
            self.add_error('valid_to', 'The end is before the start.')
        return data


class PriceItemForm(OfferedForm):
    # A change of one of these by somebody else than the owner takes the approval away.
    money_fields = frozenset({'amount_cents', 'min_cents', 'max_cents', 'kind', 'valid_from', 'valid_to'})

    def clean(self):
        data = super().clean()
        kind, amount = data.get('kind'), data.get('amount_cents')
        low, high = data.get('min_cents'), data.get('max_cents')
        if kind not in ('service', *TYPED_KINDS):
            self.add_error('kind', f'One of: service, {", ".join(TYPED_KINDS)}.')
        elif amount is None and kind == 'service':
            self.add_error('amount_cents', 'A service needs a price.')
        if amount is not None and amount < 1:
            self.add_error('amount_cents', 'At least 1 cent.')
        if low is not None and high is not None and low > high:
            self.add_error('max_cents', 'The maximum is under the minimum.')
        return data


class DiscountRuleForm(OfferedForm):
    roles = forms.MultipleChoiceField(
        choices=[('agent', 'agents and managers'), ('manager', 'managers')], widget=forms.CheckboxSelectMultiple,
        help_text='Who may give this discount. Without a tick nobody could use it.')
    service_keys = forms.MultipleChoiceField(
        choices=[(key, key) for keys in MODULE_SERVICES.values() for key in keys], required=False,
        widget=forms.CheckboxSelectMultiple, help_text='The services it lowers. Nothing ticked = all services.')

    class Meta:
        help_texts = {'percent_bp': 'Hundredths of a percent: 1000 = 10%. 0 for a manual discount.',
                      'cap_cents': 'The most it can take off one invoice, in cents: 5000 = $50.00.',
                      'kind': 'percent, or manual (the amount is typed by the person who sends)'}

    money_fields = frozenset({'kind', 'percent_bp', 'cap_cents', 'service_keys', 'roles', 'valid_from', 'valid_to'})

    def clean(self):
        data = super().clean()
        if data.get('kind') not in ('percent', 'manual'):
            self.add_error('kind', 'One of: percent, manual.')
        return data


class OfferedAdmin(OwnerEditMixin, admin.ModelAdmin):
    actions = None
    list_filter = ('approved', 'active')
    search_fields = ('code', 'name')
    watched: tuple[str, ...] = ()

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        form.editor_is_owner = in_owner_group(request.user)
        return form

    def get_readonly_fields(self, request, obj=None):
        return ('approved_by', 'approved_on', 'version', *(('code',) if obj else ()))

    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            before = _values(type(obj).objects.select_for_update().get(pk=obj.pk), self.watched) if change else {}
            self._apply_approval(request, obj, form, change)
            after = _values(obj, self.watched)
            if change and before != after:
                obj.version += 1
            super().save_model(request, obj, form, change)
            if before != after:
                audit.record('price_changed', caller='admin', actor=_actor(request), data={
                    'code': obj.code, 'version': obj.version,
                    'before': {name: value for name, value in before.items() if value != after[name]},
                    'after': {name: value for name, value in after.items() if not change or value != before[name]}})

    def _apply_approval(self, request, obj, form, change):
        changed = set(form.changed_data)
        money = change and bool(changed & form.money_fields)
        new_note = 'approval_note' in changed
        if not obj.approved:
            return
        if money and not form.editor_is_owner and not new_note:
            obj.approved, obj.approval_note, obj.approved_by, obj.approved_on = False, '', None, None
            self.message_user(request, 'The approval was removed: the price or the rule changed. Approve it again '
                                       'with a new approval note.', messages.WARNING)
            return
        if money and not new_note:
            obj.approval_note = OWNER_NOTE
        if money or new_note or 'approved' in changed or obj.approved_on is None:
            obj.approved_by, obj.approved_on = request.user, business_today()


@admin.register(PriceItem)
class PriceItemAdmin(OfferedAdmin):
    form = PriceItemForm
    list_display = ('code', 'name', 'service_key', 'kind', 'amount_cents', 'approved', 'active', 'valid_from',
                    'valid_to', 'version')
    watched = ('amount_cents', 'min_cents', 'max_cents', 'kind', 'name', 'service_key', 'unit_label', 'discountable',
               'suggest_for', 'active', 'approved', 'valid_from', 'valid_to')


@admin.register(DiscountRule)
class DiscountRuleAdmin(OfferedAdmin):
    form = DiscountRuleForm
    list_display = ('code', 'name', 'kind', 'percent_bp', 'cap_cents', 'approved', 'active', 'version')
    watched = ('kind', 'name', 'percent_bp', 'cap_cents', 'service_keys', 'roles', 'active', 'approved', 'valid_from',
               'valid_to')


# --- Control ----------------------------------------------------------------------------------------

class BillingControlForm(forms.ModelForm):
    def clean(self):
        data = super().clean()
        for name, value in list(data.items()):
            if name.endswith('_cents') and value is not None and value < 0:
                self.add_error(name, 'Not under 0.')
            if name.startswith('due_days_') and value is not None and value > MAX_DUE_DAYS:
                self.add_error(name, f'At most {MAX_DUE_DAYS} days.')
        return data


@admin.register(BillingControl)
class BillingControlAdmin(OwnerEditMixin, admin.ModelAdmin):
    form = BillingControlForm
    actions = None
    list_display = ('__str__', 'changed_by', 'changed_at')
    readonly_fields = ('changed_by', 'changed_at')

    def has_add_permission(self, request, obj=None):
        return False   # one row

    def get_queryset(self, request):
        flags.control()   # the row exists before the owner looks for it
        return super().get_queryset(request)

    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            fields = [name for name in form.changed_data if name != 'reason']   # free text stays out of the audit
            before = _values(BillingControl.objects.select_for_update().get(pk=obj.pk), fields)
            obj.changed_by = request.user
            super().save_model(request, obj, form, change)
            if 'paused' in fields:
                audit.record('paused', caller='admin', actor=_actor(request), data={'paused': obj.paused})
            limits = [name for name in fields if name != 'paused']
            if limits:
                after = _values(obj, limits)
                audit.record('price_changed', caller='admin', actor=_actor(request), data={
                    'code': 'control', 'version': 0, 'before': {name: before[name] for name in limits},
                    'after': after})


# --- Read only --------------------------------------------------------------------------------------

class InvoiceLineInline(ReadOnlyAdminMixin, OwnerViewMixin, admin.TabularInline):
    model = InvoiceLine
    extra = 0
    can_delete = False
    fields = readonly_fields = ('position', 'kind', 'price_item', 'name', 'quantity', 'unit_cents', 'discount_cents',
                                'total_cents')


class InvoiceStepInline(ReadOnlyAdminMixin, OwnerViewMixin, admin.TabularInline):
    model = InvoiceStep
    extra = 0
    can_delete = False
    fields = readonly_fields = ('generation', 'name', 'state', 'square_id', 'http_status', 'error_code', 'attempts',
                                'finished_at')


@admin.register(Invoice)
class InvoiceAdmin(ReadOnlyAdmin):
    list_display = ('ref', 'created_at', 'source', 'stage', 'status', 'account', 'invoice_number', 'total_cents',
                    'paid_net_cents', 'balance_due_cents', 'is_extra', 'environment')
    list_filter = ('environment', 'source', 'stage', 'status', 'is_open', 'mode')
    search_fields = ('ref', 'invoice_number', 'square_invoice_id', 'account__record_id')
    inlines = (InvoiceLineInline, InvoiceStepInline)
    actions = ('new_link',)

    @admin.action(description='New link (the old link stops working)')
    def new_link(self, request, queryset):
        from . import zoho_sync

        with transaction.atomic():
            rows = list(queryset.select_related('account'))
            for invoice in rows:
                Invoice.objects.filter(pk=invoice.pk).update(link_token=new_link_token())
                audit.record('link_rotated', caller='admin', actor=_actor(request), invoice=invoice)
            accounts = {invoice.account_id: invoice.account for invoice in rows if invoice.account}
            zoho_sync.mark_dirty(accounts.values())
        self.message_user(request, f'{len(rows)} link(s) changed.')


@admin.register(OrderAccount)
class OrderAccountAdmin(ReadOnlyAdmin):
    list_display = ('__str__', 'kind', 'status', 'invoiced_cents', 'paid_cents', 'balance_cents', 'zoho_state',
                    'zoho_error_code', 'environment')
    list_filter = ('environment', 'kind', 'module', 'zoho_state', 'is_test')
    search_fields = ('record_id', 'zoho_contact_id', 'parent_quote_id')


@admin.register(SquareCustomerLink)
class SquareCustomerLinkAdmin(ReadOnlyAdmin):
    list_display = ('party_key', 'square_customer_id', 'state', 'is_primary', 'origin', 'environment')
    list_filter = ('environment', 'state', 'origin')
    search_fields = ('party_key', 'square_customer_id')


@admin.register(InvoiceDecision)
class InvoiceDecisionAdmin(ReadOnlyAdmin):
    list_display = ('account', 'invoice', 'decision', 'by', 'at')


@admin.register(SquareEvent)
class SquareEventAdmin(ReadOnlyAdmin):
    list_display = ('received_at', 'event_type', 'object_id', 'state', 'attempts', 'error_code', 'environment')
    list_filter = ('state', 'event_type', 'environment')
    search_fields = ('event_id', 'object_id')


@admin.register(InvoiceAction)
class InvoiceActionAdmin(ReadOnlyAdmin):
    list_display = ('created_at', 'kind', 'caller', 'invoice', 'account')
    list_filter = ('kind', 'caller')
    search_fields = ('invoice__ref', 'account__record_id')
    date_hierarchy = 'created_at'

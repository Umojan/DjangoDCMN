"""Square invoice tables (billing DESIGN §2.1).

Allowed values are listed in help_text instead of `choices`, as in `crm`. Money is integer cents, the currency is
always USD. Every Square row carries `environment` (fake|sandbox|production) and is read within the current one.
"""

import secrets
import uuid
from datetime import date

from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

ENVIRONMENT_HELP = 'fake|sandbox|production'
IN_FLIGHT_STAGES = ('queued', 'sending', 'unknown', 'cleanup')


def new_ref() -> str:
    return f'INV-{uuid.uuid4().hex[:8].upper()}'


def new_link_token() -> str:
    return secrets.token_urlsafe(16)


def _cents(**options) -> models.BigIntegerField:
    return models.BigIntegerField(**({'default': 0} | options))


class BillingControl(models.Model):
    """One row (pk=1) the owner edits in the admin: the stop switch, the caps and the due days."""

    paused = models.BooleanField(default=False)
    reason = models.CharField(max_length=200, blank=True)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')
    changed_at = models.DateTimeField(auto_now=True)
    agent_max_total_cents = _cents(default=500000)
    manager_max_total_cents = _cents(default=2500000)
    agent_max_typed_cents = _cents(default=150000)
    manager_max_typed_cents = _cents(default=1000000)
    other_charge_managers_only = models.BooleanField(default=False)
    due_days_full = models.PositiveSmallIntegerField(default=7)
    due_days_deposit = models.PositiveSmallIntegerField(default=3)
    due_days_balance = models.PositiveSmallIntegerField(default=14)

    class Meta:
        verbose_name = 'Billing — Control'
        verbose_name_plural = 'Billing — Control'

    def __str__(self):
        return 'paused' if self.paused else 'running'

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)


class BillingLock(models.Model):
    """A row to lock across records: acc:<module>:<id> · zc:<contact> · em:<email hash> · ph:<phone hash>."""

    key = models.CharField(max_length=120, unique=True)

    class Meta:
        verbose_name = 'Billing — Lock'
        verbose_name_plural = 'Billing — Locks'

    def __str__(self):
        return self.key


class SquareCustomerLink(models.Model):
    """A Square customer profile of one client, and the reservation of a CreateCustomer call."""

    environment = models.CharField(max_length=12, help_text=ENVIRONMENT_HELP)
    party_key = models.CharField(max_length=80, db_index=True, help_text='zc:<zoho contact id> or rec:<module>:<id>')
    zoho_contact_id = models.CharField(max_length=32, blank=True, db_index=True)
    square_customer_id = models.CharField(max_length=191, blank=True, help_text='blank while creating')
    match_hash = models.CharField(max_length=64, blank=True, db_index=True, help_text='email hash, else phone hash')
    is_primary = models.BooleanField(default=False, help_text='used for new invoices of this party')
    origin = models.CharField(max_length=16, help_text='created|matched|picked|merged')
    state = models.CharField(max_length=12, default='active', help_text='creating|active|gone')
    merged_into = models.CharField(max_length=191, blank=True)
    created_key = models.UUIDField(default=uuid.uuid4, editable=False,
                                   help_text='the only idempotency key of CreateCustomer')
    body_sha256 = models.CharField(max_length=64, blank=True)
    reserved_by = models.ForeignKey('Invoice', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_by = models.JSONField(default=dict, blank=True, help_text='actor')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Billing — Square customer'
        verbose_name_plural = 'Billing — Square customers'
        constraints = [
            models.UniqueConstraint(
                fields=['environment', 'square_customer_id', 'party_key'], condition=~Q(square_customer_id=''),
                name='billing_unique_customer_party'),
            models.UniqueConstraint(
                fields=['environment', 'party_key'], condition=Q(is_primary=True, state='active'),
                name='billing_one_primary_customer'),
            models.UniqueConstraint(
                fields=['environment', 'match_hash'], condition=Q(state='creating'),
                name='billing_one_customer_reservation'),
        ]

    def __str__(self):
        return f'{self.party_key} {self.state}'


class OrderAccount(models.Model):
    """A Zoho record that is billed (an order, a quote or a Contact) with its totals and Zoho write state."""

    environment = models.CharField(max_length=12, help_text=ENVIRONMENT_HELP)
    module = models.CharField(max_length=64)
    record_id = models.CharField(max_length=32)
    kind = models.CharField(max_length=8, help_text='order|quote|contact')
    zoho_contact_id = models.CharField(max_length=32, blank=True, db_index=True)
    email_hash = models.CharField(max_length=64, blank=True, db_index=True, help_text='salted SHA-256 (PII_HASH_SALT)')
    parent_quote_id = models.CharField(max_length=32, blank=True, db_index=True, help_text='Get_A_Quote_Leads id')
    quote = models.ForeignKey('quotes.QuoteSubmission', null=True, blank=True, on_delete=models.SET_NULL,
                              related_name='billing_accounts')
    is_test = models.BooleanField(default=False, help_text='client name starts with "ZZ TEST"; set at each read')

    # Rollup
    status = models.CharField(max_length=24, blank=True, help_text='Zoho Square_Invoice_Status value')
    link_invoice = models.ForeignKey('Invoice', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    next_due = models.DateField(null=True, blank=True)
    invoiced_cents = _cents()
    paid_cents = _cents(help_text='net of refunds')
    refunded_cents = _cents()
    balance_cents = _cents()
    open_count = models.PositiveIntegerField(default=0)
    rollup_hash = models.CharField(max_length=64, blank=True, help_text='sha256 of the desired Zoho fields')
    written_hash = models.CharField(max_length=64, blank=True, help_text='rollup_hash of the last Zoho write')

    # Zoho write state
    zoho_state = models.CharField(max_length=8, default='clean', db_index=True,
                                  help_text='clean|dirty|retry|blocked|off|stuck')
    zoho_attempts = models.PositiveIntegerField(default=0)
    zoho_next_at = models.DateTimeField(null=True, blank=True)
    zoho_lease_until = models.DateTimeField(null=True, blank=True)
    zoho_error_code = models.CharField(max_length=60, blank=True)
    zoho_written_at = models.DateTimeField(null=True, blank=True)
    zoho_diff_hash = models.CharField(max_length=64, blank=True, help_text='the last nightly difference')
    zoho_diff_count = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = 'Billing — Account'
        verbose_name_plural = 'Billing — Accounts'
        constraints = [
            models.UniqueConstraint(fields=['environment', 'module', 'record_id'], name='billing_unique_account'),
        ]

    def __str__(self):
        return f'{self.module}:{self.record_id}'


class OfferedModel(models.Model):
    """Approval and validity of a price or a discount. Nothing is offered before a written approval."""

    active = models.BooleanField(default=True)
    approved = models.BooleanField(default=False)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name='+')
    approved_on = models.DateField(null=True, blank=True)
    approval_note = models.CharField(max_length=300, blank=True, help_text='where the written approval is')
    valid_from = models.DateField(null=True, blank=True)
    valid_to = models.DateField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        abstract = True
        constraints = [
            models.CheckConstraint(
                condition=Q(approved=False) | (Q(approved_on__isnull=False) & ~Q(approval_note='')),
                name='billing_%(class)s_approval'),
        ]

    def offered(self, on: date) -> bool:
        """Approved, active and in date."""
        return (self.approved and self.active and (self.valid_from is None or self.valid_from <= on)
                and (self.valid_to is None or on <= self.valid_to))


class PriceItem(OfferedModel):
    """The price list, edited by the owner in the admin."""

    code = models.SlugField(unique=True)
    service_key = models.CharField(max_length=24, blank=True)
    kind = models.CharField(max_length=12, default='service', help_text='service|gov_fee|embassy_fee|shipping|other')
    name = models.CharField(max_length=255)
    unit_label = models.CharField(max_length=60, blank=True)
    amount_cents = _cents(default=None, null=True, blank=True, help_text='empty = typed by the manager')
    min_cents = _cents(default=None, null=True, blank=True)
    max_cents = _cents(default=None, null=True, blank=True)
    discountable = models.BooleanField(default=True)
    suggest_for = models.CharField(max_length=64, blank=True, help_text='a Zoho module; blank = never suggested')
    source_note = models.CharField(max_length=300, blank=True)
    sort = models.PositiveIntegerField(default=0)

    class Meta(OfferedModel.Meta):
        verbose_name = 'Billing — Price'
        verbose_name_plural = 'Billing — Prices'
        ordering = ['sort', 'code']

    def __str__(self):
        return self.code


class DiscountRule(OfferedModel):
    code = models.SlugField(unique=True)
    name = models.CharField(max_length=255)
    kind = models.CharField(max_length=8, help_text='percent|manual')
    percent_bp = models.PositiveIntegerField(default=0, help_text='1000 = 10%; 0 for manual')
    cap_cents = models.BigIntegerField()
    service_keys = models.JSONField(default=list, blank=True, help_text='empty = all')
    roles = models.JSONField(default=list, blank=True, help_text='agent, manager')

    class Meta(OfferedModel.Meta):
        verbose_name = 'Billing — Discount'
        verbose_name_plural = 'Billing — Discounts'
        ordering = ['code']
        constraints = [
            *OfferedModel.Meta.constraints,
            models.CheckConstraint(condition=Q(cap_cents__gt=0), name='billing_discount_cap'),
            models.CheckConstraint(
                condition=Q(kind='manual') | Q(percent_bp__gte=1, percent_bp__lte=5000),
                name='billing_discount_percent'),
        ]

    def __str__(self):
        return self.code


class Invoice(models.Model):
    """An invoice of ours (from draft to closed), or the mirror of one made by hand in Square."""

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    ref = models.CharField(max_length=16, unique=True, default=new_ref, editable=False, help_text='INV-0B5C6A8E')
    environment = models.CharField(max_length=12, help_text=ENVIRONMENT_HELP)
    source = models.CharField(max_length=14, default='dcmn', help_text='dcmn|square_manual')
    mode = models.CharField(max_length=8, default='live', help_text='live|dry_run')
    stage = models.CharField(
        max_length=12, default='building',
        help_text='building|queued|sending|unknown|cleanup|published|discarded|dry_run|imported (billing/states.py)')
    account = models.ForeignKey(OrderAccount, null=True, blank=True, on_delete=models.PROTECT,
                                related_name='invoices', help_text='the one record it counts on')
    origin_account = models.ForeignKey(OrderAccount, null=True, blank=True, on_delete=models.PROTECT,
                                       related_name='+', help_text='where ours was made, for detach')
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name='+', help_text='who holds the draft')

    # Client. Hashes are quotes.antispam.pii_hash of the normalised value; name, email and phone are ours only.
    party_key = models.CharField(max_length=80, blank=True, db_index=True)
    zoho_contact_id = models.CharField(max_length=32, blank=True, db_index=True)
    email_hash = models.CharField(max_length=64, blank=True, db_index=True)
    phone_hash = models.CharField(max_length=64, blank=True, db_index=True)
    recipient_name = models.CharField(max_length=300, blank=True)
    recipient_email = models.CharField(max_length=254, blank=True)
    recipient_phone = models.CharField(max_length=20, blank=True)
    zoho_seen = models.CharField(max_length=129, blank=True,
                                 help_text='hashes of the email and phone of the Zoho record the draft was made from')
    pii_purged_at = models.DateTimeField(null=True, blank=True)
    customer_choice = models.JSONField(default=dict, blank=True,
                                       help_text='customer_id (an id or "new"), add_email, add_phone, checked')

    # Square objects
    square_customer_id = models.CharField(max_length=191, blank=True, db_index=True)
    square_order_id = models.CharField(max_length=191, blank=True)
    square_invoice_id = models.CharField(max_length=191, blank=True)
    square_version = models.IntegerField(null=True, blank=True)
    square_status = models.CharField(max_length=24, blank=True)
    square_created_at = models.DateTimeField(null=True, blank=True)
    square_updated_at = models.DateTimeField(null=True, blank=True)
    snapshot_started_at = models.DateTimeField(null=True, blank=True,
                                               help_text='time of the first read of the applied snapshot')
    requests = models.JSONField(default=list, blank=True, help_text='type, due_date, computed_cents, completed_cents')
    invoice_number = models.CharField(max_length=191, blank=True)
    public_url = models.CharField(max_length=500, blank=True)
    public_url_at = models.DateTimeField(null=True, blank=True)
    link_token = models.CharField(max_length=32, unique=True, default=new_link_token, editable=False)
    location_id = models.CharField(max_length=64, blank=True)
    timezone = models.CharField(max_length=64, blank=True)

    # Content
    title = models.CharField(max_length=255, blank=True)
    delivery = models.CharField(max_length=8, blank=True, help_text='email|link')
    line_names = models.JSONField(default=list, blank=True, help_text='first 3 names, mirrors only')
    not_an_order = models.BooleanField(default=False, help_text='mirrors only (page "Unlinked Square invoices")')
    payment_plan = models.CharField(max_length=8, blank=True, help_text='full|deposit')
    subtotal_cents = _cents()
    discount_cents = _cents()
    total_cents = _cents()
    deposit_cents = _cents()
    balance_cents_planned = _cents()
    due_full = models.DateField(null=True, blank=True)
    due_deposit = models.DateField(null=True, blank=True)
    due_balance = models.DateField(null=True, blank=True)
    discount_rule = models.ForeignKey(DiscountRule, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    discount_note = models.CharField(max_length=200, blank=True)

    # Money from Square
    paid_gross_cents = _cents()
    refunded_cents = _cents()
    paid_net_cents = _cents()
    balance_due_cents = _cents()
    refund_pending_cents = _cents()
    status = models.CharField(max_length=24, blank=True, help_text='Zoho status (§2.6), blank before publish')
    is_open = models.BooleanField(default=False, help_text='SCHEDULED, UNPAID, PARTIALLY_PAID or PAYMENT_PENDING')
    payment_pending = models.BooleanField(default=False)

    # Extra charge and scan
    is_extra = models.BooleanField(default=False)
    extra_reason = models.CharField(max_length=200, blank=True)
    extra_confirmed_by = models.JSONField(default=dict, blank=True)
    extra_confirmed_against = models.JSONField(default=list, blank=True, help_text='invoice public ids')
    scan_id = models.UUIDField(null=True, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True)

    # Job
    gates = models.JSONField(default=dict, blank=True, help_text='mode, environment, test_only, is_test at confirm')
    revision = models.PositiveIntegerField(default=0, help_text='optimistic lock of the draft')
    generation = models.PositiveIntegerField(default=0, help_text='+1 at every confirm, part of every key')
    send_nonce = models.CharField(max_length=32, unique=True, null=True, blank=True, help_text='one per confirm')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.JSONField(default=dict, blank=True, help_text='actor')
    window_ends_at = models.DateTimeField(null=True, blank=True)
    precheck_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    return_code = models.CharField(max_length=60, blank=True)
    cancel_reason = models.CharField(max_length=200, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    lease_token = models.CharField(max_length=32, blank=True)
    error_code = models.CharField(max_length=60, blank=True)
    error_field = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Billing — Invoice'
        verbose_name_plural = 'Billing — Invoices'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['environment', 'square_invoice_id'], condition=~Q(square_invoice_id=''),
                                    name='billing_unique_square_invoice'),
            models.UniqueConstraint(fields=['environment', 'square_order_id'], condition=~Q(square_order_id=''),
                                    name='billing_unique_square_order'),
            models.UniqueConstraint(fields=['account', 'owner'], condition=Q(stage='building', source='dcmn'),
                                    name='billing_one_draft'),
            models.UniqueConstraint(
                fields=['account'], condition=Q(stage__in=IN_FLIGHT_STAGES, mode='live', source='dcmn'),
                name='billing_one_in_flight'),
            models.UniqueConstraint(
                fields=['account'], condition=Q(is_open=True, is_extra=False, source='dcmn', mode='live'),
                name='billing_one_open_primary'),
            models.CheckConstraint(condition=Q(total_cents__gte=0), name='billing_invoice_total'),
            # The next two hold while the frozen numbers and the recipient are being sent. A later snapshot from
            # Square, or a promotion of an edited draft, must never fail on them (§2.1: money state is never lost).
            models.CheckConstraint(
                condition=~Q(stage__in=('queued', 'sending', 'dry_run')) | ~Q(payment_plan='deposit')
                | Q(total_cents=F('deposit_cents') + F('balance_cents_planned')),
                name='billing_invoice_deposit_sum'),
            models.CheckConstraint(
                condition=~Q(stage__in=('queued', 'sending', 'dry_run')) | ~Q(delivery='email')
                | ~Q(recipient_email='') | Q(pii_purged_at__isnull=False),
                name='billing_invoice_email_recipient'),
        ]
        indexes = [
            models.Index(fields=['stage', 'next_attempt_at'], name='billing_invoice_due'),
            models.Index(fields=['is_open', 'last_synced_at'], name='billing_invoice_open'),
        ]

    def __str__(self):
        return f'{self.ref} {self.stage}'


class InvoiceLine(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='lines')
    position = models.PositiveSmallIntegerField()
    kind = models.CharField(max_length=12, help_text='service|gov_fee|embassy_fee|shipping|other')
    price_item = models.ForeignKey(PriceItem, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    price_version = models.PositiveIntegerField(default=0)
    name = models.CharField(max_length=255)
    note = models.CharField(max_length=200, blank=True, help_text='printed on the invoice')
    quantity = models.PositiveIntegerField(default=1)
    unit_cents = models.BigIntegerField()
    discount_cents = _cents()
    total_cents = _cents()
    square_uid = models.CharField(max_length=60, blank=True)

    class Meta:
        verbose_name = 'Billing — Invoice line'
        verbose_name_plural = 'Billing — Invoice lines'
        ordering = ['invoice', 'position']
        constraints = [
            models.UniqueConstraint(fields=['invoice', 'position'], name='billing_unique_line_position'),
            models.CheckConstraint(condition=Q(quantity__gte=1, quantity__lte=99), name='billing_line_quantity'),
            models.CheckConstraint(condition=Q(unit_cents__gt=0), name='billing_line_unit'),
            models.CheckConstraint(
                condition=Q(discount_cents__gte=0) & Q(discount_cents__lte=F('quantity') * F('unit_cents')),
                name='billing_line_discount'),
        ]

    def __str__(self):
        return f'{self.invoice_id}:{self.position}'


class InvoiceDecision(models.Model):
    """"For this order" or "not for this order": asked once per record and invoice."""

    account = models.ForeignKey(OrderAccount, on_delete=models.CASCADE, related_name='decisions')
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='decisions')
    decision = models.CharField(max_length=4, help_text='same|not')
    by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                           related_name='+')
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = 'Billing — Decision'
        verbose_name_plural = 'Billing — Decisions'
        constraints = [
            models.UniqueConstraint(fields=['account', 'invoice'], name='billing_unique_decision'),
        ]

    def __str__(self):
        return f'{self.account_id}:{self.invoice_id} {self.decision}'


class InvoiceStep(models.Model):
    """One Square write of one generation: its key is saved before the call (CreateCustomer: SquareCustomerLink)."""

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='steps')
    name = models.CharField(max_length=16,
                            help_text='order|invoice|publish|customer_update|cancel|delete|order_cancel')
    generation = models.PositiveIntegerField()
    idempotency_key = models.CharField(max_length=45, unique=True)
    body_sha256 = models.CharField(max_length=64, blank=True)
    state = models.CharField(max_length=8, default='new', help_text='new|sent|ok|failed|unknown')
    square_id = models.CharField(max_length=191, blank=True)
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    error_code = models.CharField(max_length=60, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    first_sent_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Billing — Step'
        verbose_name_plural = 'Billing — Steps'
        constraints = [
            models.UniqueConstraint(fields=['invoice', 'name', 'generation'], name='billing_unique_step'),
        ]

    def __str__(self):
        return f'{self.invoice_id}:{self.name}:{self.generation} {self.state}'


class SquareEvent(models.Model):
    """Webhook inbox. The body is not stored; `refs` holds allow-listed ids only."""

    event_id = models.CharField(max_length=64, unique=True)
    environment = models.CharField(max_length=12, help_text=ENVIRONMENT_HELP)
    event_type = models.CharField(max_length=64)
    location_id = models.CharField(max_length=64, blank=True)
    object_type = models.CharField(max_length=64, blank=True)
    object_id = models.CharField(max_length=191, blank=True, db_index=True)
    refs = models.JSONField(default=dict, blank=True, help_text='order_id, payment_id, customer_id, merge_from, merge_to')
    event_created_at = models.DateTimeField(null=True, blank=True)
    retry_number = models.PositiveIntegerField(null=True, blank=True)
    state = models.CharField(max_length=8, default='new', help_text='new|working|done|ignored|retry|dead')
    attempts = models.PositiveIntegerField(default=0)
    next_at = models.DateTimeField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=60, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Billing — Square event'
        verbose_name_plural = 'Billing — Square events'
        ordering = ['-received_at']
        indexes = [models.Index(fields=['state', 'next_at'], name='billing_event_due')]

    def __str__(self):
        return f'{self.event_type} {self.state}'


class InvoiceAction(models.Model):
    """Audit, append only. `data` holds ids, cents and codes; never a name, an email or a phone."""

    invoice = models.ForeignKey(Invoice, null=True, blank=True, on_delete=models.PROTECT, related_name='actions')
    account = models.ForeignKey(OrderAccount, null=True, blank=True, on_delete=models.PROTECT, related_name='actions')
    kind = models.CharField(max_length=32, db_index=True, help_text='billing/audit.py')
    caller = models.CharField(max_length=8, help_text='panel|gmail|system|admin')
    actor = models.JSONField(default=dict, blank=True, help_text='staff_user_id or gmail_actor_id')
    ip = models.GenericIPAddressField(null=True, blank=True, help_text='nulled by purge_billing_pii')
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Billing — Action'
        verbose_name_plural = 'Billing — Actions'
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.kind} {self.created_at:%Y-%m-%d %H:%M}'

"""Shared fixtures of the billing tests: the flag set, users, rows, and Zoho answered by `FakeCrm`.

Square is answered by the FakeTransport that billing.square.transport returns in the `fake` environment. Nothing
here reaches a network.
"""

import itertools

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import override_settings

from billing.models import Invoice, InvoiceLine, OrderAccount, PriceItem
from crm.testing import NoNetworkTestCase
from crm.tests.support import EngineHelpers, EngineTransactionTestCase

BILLING_SETTINGS = {
    'INVOICES_ENABLED': 'on', 'INVOICES_MODE': 'live', 'INVOICES_TEST_ONLY': 'off', 'INVOICES_TEST_EMAILS': '',
    'INVOICES_SOURCES_ALLOWED': '', 'INVOICES_ZOHO_WRITEBACK': 'on', 'INVOICES_GMAIL_ENABLED': 'off',
    'INVOICES_EMIT_SIGNALS': 'off', 'INVOICES_NOTIFY_EMAILS': '', 'SQUARE_ENVIRONMENT': 'fake',
    'SQUARE_FAKE_ALLOWED': True, 'SQUARE_ACCESS_TOKEN': '', 'SQUARE_LOCATION_IDS': '', 'SQUARE_WEBHOOK_URL': '',
    'SQUARE_WEBHOOK_SIGNATURE_KEY': '', 'CRM_ENGINE_MODE': 'off', 'QUOTE_V3_ENABLED': False,
    'OPS_ALERT_EMAILS': ['ops@example.com'],
}
billing_settings = override_settings(**BILLING_SETTINGS)

GROUPS = {'agent': 'billing_panel', 'manager': 'billing_manager', 'owner': 'billing_owner'}
_ids = itertools.count(1)


@billing_settings
class BillingTestCase(EngineHelpers, NoNetworkTestCase):
    """Invoices live in the `fake` environment, warm Zoho token, seeded metadata, `self.crm` answering Zoho."""

    def setUp(self):
        super().setUp()
        self.engine_setup()


@billing_settings
class BillingTransactionTestCase(EngineTransactionTestCase):
    """BillingTestCase with committed rows, for races between DB connections (tag them `postgres`)."""


def make_user(role: str | None = 'agent', **fields):
    """A staff login in the group of `role` (agent, manager, owner), or in none. `fields` override."""
    number = next(_ids)
    user = get_user_model().objects.create_user(
        **({'username': f'login{number}', 'password': 'test-only-password', 'is_staff': True} | fields))
    if role:
        # get_or_create: a TransactionTestCase flushes the rows of migration 0002_groups.
        user.groups.add(Group.objects.get_or_create(name=GROUPS[role])[0])
    return user


def make_account(**fields) -> OrderAccount:
    return OrderAccount.objects.create(**({
        'environment': 'fake', 'module': 'Apostille_Services', 'record_id': f'66863160000{next(_ids):08}',
        'kind': 'order', 'zoho_contact_id': '6686316000000900001', 'is_test': True,
    } | fields))


def make_invoice(account: OrderAccount | None = None, **fields) -> Invoice:
    """A draft of ours on `account` (a new one when None)."""
    account = account or make_account()
    return Invoice.objects.create(**({
        'environment': account.environment, 'account': account, 'origin_account': account,
        'zoho_contact_id': account.zoho_contact_id, 'party_key': f'zc:{account.zoho_contact_id}',
        'recipient_name': 'ZZ TEST Jane Doe', 'recipient_email': 'jane.doe@example.com', 'delivery': 'email',
        'payment_plan': 'full', 'title': 'Apostille Service', 'subtotal_cents': 10000, 'total_cents': 10000,
    } | fields))


def make_published(account: OrderAccount | None = None, **fields) -> Invoice:
    """An invoice of ours that Square shows as UNPAID."""
    number = next(_ids)
    total = fields.get('total_cents', 10000)
    return make_invoice(account, **({
        'stage': 'published', 'square_invoice_id': f'inv_t{number:04}', 'square_order_id': f'ord_t{number:04}',
        'square_version': 1, 'square_status': 'UNPAID', 'status': 'Unpaid', 'is_open': True,
        'invoice_number': f'{number:06}', 'balance_due_cents': total,
    } | fields))


def make_manual(account: OrderAccount | None = None, **fields) -> Invoice:
    """The mirror of an invoice made by hand in Square, on no record unless `account` is given."""
    number = next(_ids)
    return Invoice.objects.create(**({
        'environment': 'fake', 'source': 'square_manual', 'stage': 'imported', 'account': account,
        'square_invoice_id': f'inv_m{number:04}', 'square_order_id': f'ord_m{number:04}', 'square_version': 1,
        'square_status': 'UNPAID', 'status': 'Unpaid', 'is_open': True, 'invoice_number': f'{number:06}',
        'total_cents': 10000, 'balance_due_cents': 10000,
    } | fields))


def make_line(invoice: Invoice, **fields) -> InvoiceLine:
    values = {'position': invoice.lines.count() + 1, 'kind': 'service', 'name': 'Apostille', 'quantity': 1,
              'unit_cents': 10000} | fields
    values.setdefault('total_cents', values['quantity'] * values['unit_cents'] - values.get('discount_cents', 0))
    values.setdefault('square_uid', f'l{values["position"]}')
    return InvoiceLine.objects.create(invoice=invoice, **values)


def make_price(*, approved: bool = True, **fields) -> PriceItem:
    """A price the owner approved in writing (or not yet)."""
    values = {'code': f'price-{next(_ids)}', 'service_key': 'apostille', 'name': 'DC apostille',
              'unit_label': 'order', 'amount_cents': 19500}
    if approved:
        values |= {'approved': True, 'approved_on': '2026-12-01', 'approval_note': 'test'}
    return PriceItem.objects.create(**(values | fields))

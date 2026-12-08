"""Fixtures of the engine tests: one Zoho record, a fresh fake Square, a reviewed draft, the send, time and crashes."""

import datetime as dt
import itertools
from contextlib import contextmanager
from unittest.mock import patch

from django.db import transaction
from django.utils import timezone

from billing import drafts, flags, scan, send, sources, sync
from billing.models import Invoice, InvoiceStep, SquareCustomerLink
from billing.pricing import LineInput, business_today, due_dates
from billing.square import fake
from billing.tests.support import BillingTestCase, make_user
from billing.types import CustomerChoice, ExtraConfirm, PaymentInput, RecipientInput

CONTACT, OTHER_CONTACT = '6686316000000900001', '6686316000000900002'
RECORD, RECORD_2 = '6686316000033717001', '6686316000033717002'
MODULE = 'Apostille_Services'
NAME, EMAIL, PHONE = 'ZZ TEST Jane Doe', 'jane.doe@example.com', '+12025550123'
REAL_NOW = timezone.now
_nonces = itertools.count(1)


class Killed(BaseException):
    """The worker process is gone: no except clause and no clean end runs."""


class EngineFixtures:
    """Mixed into BillingTestCase and BillingTransactionTestCase."""

    def engine_fixtures(self):
        self.square = fake.reset()
        self.user = make_user('manager', username=f'AB{id(self)}')
        self.record()

    # --- Zoho ------------------------------------------------------------------------------------

    def record(self, record_id: str = RECORD, *, contact: str = CONTACT, module: str = MODULE, **fields):
        base = {'Name': 'Apostille Jane', 'Client_Name': NAME, 'Client_Email': EMAIL, 'Phone_Number': PHONE}
        if contact:
            base['Client_Contact'] = {'id': contact, 'name': NAME}
        return self.crm.add(module, **(base | {'id': record_id} | fields))

    def account(self, record_id: str = RECORD, module: str = MODULE):
        return sources.account_for(sources.gate(module, record_id))

    # --- Draft, review, send ---------------------------------------------------------------------

    def draft(self, record_id: str = RECORD, *, module: str = MODULE, user=None, email: str = EMAIL, phone: str = PHONE,
              name: str = NAME, cents: int = 10000, plan: str = 'full', delivery: str = 'email', choice=None,
              extra: str = '', lines=None, role: str = 'manager', **payment) -> Invoice:
        """A draft as the panel leaves it after Review: saved, scanned, its fingerprint stored."""
        user = user or self.user
        source = sources.gate(module, record_id)
        account = sources.account_for(source)
        draft = drafts.open_draft(account, user, source=source)
        recipient = RecipientInput(name, email, phone)
        scan_id = scan.start(account, recipient=drafts.normalise(recipient), user=user)
        dates = {name: None for name in ('due_full', 'due_deposit', 'due_balance')}
        dates |= due_dates(plan, today=business_today())
        actor = {'kind': 'staff', 'staff_user_id': user.pk, 'login': user.username}
        quote = drafts.save(
            draft, rev=draft.revision, recipient=recipient, choice=choice or CustomerChoice('new'),
            lines=lines or [LineInput(kind='other', quantity=1, name='Test charge', unit_cents=cents)],
            payment=PaymentInput(**({'plan': plan, 'title': 'Apostille Service', 'location_id': 'L_DC'} | dates
                                    | payment)),
            scan_id=scan_id, extra=ExtraConfirm(True, extra) if extra else None, delivery=delivery, role=role,
            actor=actor)
        self.assertEqual(quote.problems, ())
        view = scan.load(scan_id, account=account, user=user)
        Invoice.objects.filter(pk=draft.pk).update(fingerprint=view.fingerprint)
        draft.refresh_from_db()
        return draft

    def confirm(self, draft: Invoice, *, nonce: str = '', role: str = 'manager', user=None, rev: int | None = None,
                run: bool = False) -> Invoice:
        """`run`: the queued tasks run at once (eager Celery)."""
        user = user or draft.owner
        with self.captureOnCommitCallbacks(execute=run):
            send.confirm(draft, rev=draft.revision if rev is None else rev, role=role, nonce=nonce or f'n{next(_nonces)}',
                         actor={'kind': 'staff', 'staff_user_id': user.pk, 'login': user.username})
        draft.refresh_from_db()
        return draft

    def queued(self, *args, **options) -> Invoice:
        return self.confirm(self.draft(*args, **options))

    def sent(self, *args, **options) -> Invoice:
        """Confirmed, sent and read back."""
        invoice = self.confirm(self.draft(*args, **options), run=True)
        self.assertEqual((invoice.stage, invoice.square_status), ('published', 'UNPAID'), invoice.return_code)
        return invoice

    def process(self, invoice: Invoice) -> str:
        with self.captureOnCommitCallbacks(execute=True):
            result = send.process(invoice.pk)
        invoice.refresh_from_db()
        return result

    def cleanup(self, invoice: Invoice) -> str:
        with self.captureOnCommitCallbacks(execute=True):
            result = send.cleanup(invoice.pk)
        invoice.refresh_from_db()
        return result

    def sync(self, invoice: Invoice) -> Invoice:
        with self.captureOnCommitCallbacks(execute=True):
            sync.sync_invoice(invoice.square_invoice_id, reason='test')
        invoice.refresh_from_db()
        return invoice

    def deliver(self, requests) -> None:
        """Webhooks through the real endpoint, applied at once."""
        for request in requests:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.generic('POST', '/api/square/webhook/', request.body, headers=request.headers,
                                               content_type='application/json')
            self.assertEqual(response.status_code, 200)

    # --- Square ----------------------------------------------------------------------------------

    def customer(self, *, email: str = EMAIL, phone: str = '', name: str = 'ZZ TEST Jane', **fields) -> str:
        values = {'given_name': name, 'family_name': 'Doe', 'email_address': email, 'phone_number': phone} | fields
        return self.square.make_customer(**{key: value for key, value in values.items() if value})

    def hand_made(self, *, customer: str = '', cents: int = 24900, **fields) -> str:
        return self.square.make_manual(customer or self.customer(), lines=(('Apostille by hand', 1, cents),), **fields)

    def world(self) -> dict:
        return self.square.store.load()

    def control(self, **fields) -> None:
        row = flags.control()
        for name, value in fields.items():
            setattr(row, name, value)
        row.save()

    def in_square(self, invoice_id: str) -> dict:
        return self.world()['invoices'][invoice_id]

    def counts(self) -> tuple[int, int, int]:
        """Customers, open or paid orders, invoices."""
        world = self.world()
        return (len(world['customers']), sum(order['state'] != 'CANCELED' for order in world['orders'].values()),
                len(world['invoices']))

    def ops(self) -> list[str]:
        return [call.op for call in self.square.calls]

    def writes(self) -> list[str]:
        reads = ('get_', 'search_', 'list_', 'batch_', 'calculate_', 'token_')
        return [op for op in self.ops() if not op.startswith(reads)]

    @contextmanager
    def killed(self, *, call: int | None = None, op: str = '', when: str = 'after'):
        """The worker dies at the `call`-th Square call (from 1), or at the first one of `op`."""
        real, seen = self.square.request, []

        def request(name, *args, **options):
            seen.append(name)
            mine = len(seen) == call or (name == op and seen.count(op) == 1)
            if mine and when == 'before':
                raise Killed(name)
            answer = real(name, *args, **options)
            if mine:
                raise Killed(name)
            return answer

        with patch.object(self.square, 'request', request):
            yield seen

    # --- Time ------------------------------------------------------------------------------------

    @contextmanager
    def later(self, **delta):
        """Everything that asks timezone.now() is `delta` later; Square's clock too."""
        shift = dt.timedelta(**delta)
        with patch('django.utils.timezone.now', lambda: REAL_NOW() + shift):
            self.square.advance(**delta)
            try:
                yield
            finally:
                self.square._offset -= shift

    @contextmanager
    def scratch(self):
        """Database and Square as they were, after the block."""
        class Undo(Exception):
            pass

        from django.core.cache import cache

        state = self.square.store.load()
        try:
            with transaction.atomic():
                yield
                raise Undo
        except Undo:
            pass
        finally:
            cache.clear()
            self.warm_zoho_token()
            self.engine_setup_schema()
            self.square.store.save(state)
            self.square.calls.clear()

    def engine_setup_schema(self):
        from crm.tests.support import seed_metadata

        seed_metadata()

    # --- Rows ------------------------------------------------------------------------------------

    def steps(self, invoice: Invoice) -> dict[str, str]:
        return dict(InvoiceStep.objects.filter(invoice=invoice, generation=invoice.generation)
                    .values_list('name', 'state'))

    def links(self) -> list[tuple]:
        return list(SquareCustomerLink.objects.order_by('pk').values_list(
            'party_key', 'square_customer_id', 'origin', 'state', 'is_primary'))

    def actions(self, invoice: Invoice) -> list[str]:
        return list(invoice.actions.order_by('pk').values_list('kind', flat=True))

    def assert_one_sent(self, invoice: Invoice, *, customers: int = 1) -> None:
        """Exactly one invoice asks the client for money, and our row says so."""
        invoice.refresh_from_db()
        self.assertEqual((invoice.stage, invoice.square_status, invoice.status), ('published', 'UNPAID', 'Unpaid'))
        self.assertEqual(self.counts(), (customers, 1, 1))
        self.assertEqual(self.in_square(invoice.square_invoice_id)['status'], 'UNPAID')
        self.assertTrue(invoice.is_open)

    def assert_nothing_asks(self, invoice: Invoice, code: str, stage: str = 'building') -> None:
        invoice.refresh_from_db()
        self.assertEqual((invoice.stage, invoice.return_code), (stage, code))
        self.assertEqual([item['status'] for item in self.world()['invoices'].values() if item['status'] != 'DRAFT'], [])
        if stage == 'building':
            self.assertEqual(self.counts()[1:], (0, 0))
            self.assertEqual((invoice.square_customer_id, invoice.square_order_id, invoice.square_invoice_id),
                             ('', '', ''))


class EngineCase(EngineFixtures, BillingTestCase):
    def setUp(self):
        super().setUp()
        self.engine_fixtures()

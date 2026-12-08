"""The totals of a record (DESIGN §2.7)."""

import random
from datetime import date, timedelta
from unittest.mock import patch

from django.utils import timezone

from billing import status
from billing.models import Invoice
from billing.status import rollup
from billing.tests.support import BillingTestCase, make_account, make_invoice, make_manual, make_published

CONTACT = '6686316000000900001'


def fields_of(account, roll):
    """Stands in for zoho_sync.desired_fields (package D)."""
    return {'Square_Invoice_Status': roll.status or None, 'Square_Amount_Paid': None if roll.empty else roll.paid_cents,
            'Square_Next_Due': roll.next_due}


def paid(total=10000, **fields):
    return {'square_status': 'PAID', 'status': 'Paid in Full', 'is_open': False, 'total_cents': total,
            'paid_gross_cents': total, 'paid_net_cents': total, 'balance_due_cents': 0} | fields


def deposit(total=10000, **fields):
    half = total // 2
    return {'square_status': 'PARTIALLY_PAID', 'status': 'Deposit Paid', 'total_cents': total,
            'paid_gross_cents': half, 'paid_net_cents': half, 'balance_due_cents': total - half} | fields


def canceled(total=10000, kept=0, refunded=0, **fields):
    label = 'Canceled' if not refunded else 'Refunded' if refunded == kept else 'Partially Refunded'
    return {'square_status': 'CANCELED', 'status': label, 'is_open': False, 'total_cents': total,
            'paid_gross_cents': kept, 'refunded_cents': refunded, 'paid_net_cents': kept - refunded,
            'balance_due_cents': 0} | fields


def refunded(total=10000, back=10000, **fields):
    whole = back >= total
    return paid(total, status='Refunded' if whole else 'Partially Refunded', refunded_cents=back,
                paid_net_cents=max(0, total - back),
                square_status='REFUNDED' if whole else 'PARTIALLY_REFUNDED') | fields


class RollupTests(BillingTestCase):
    def setUp(self):
        super().setUp()
        self.account = make_account()

    def roll(self):
        return rollup(status.counted_invoices(self.account))

    def test_nothing(self):
        roll = self.roll()
        self.assertEqual((roll.status, roll.empty, roll.link_invoice_id, roll.number, roll.ledger, roll.next_due),
                         ('', True, None, '', '', None))
        for fields in ({'stage': 'building'}, {'stage': 'discarded'}, {'stage': 'sending', 'square_status': 'DRAFT',
                                                                     'square_invoice_id': 'inv_x'}):
            make_invoice(self.account, **fields)
        make_published(self.account, mode='dry_run')
        make_manual(self.account, square_status='DELETED', is_open=False)
        self.assertTrue(self.roll().empty)

    def test_statuses(self):
        for rows, label in (
                ([{}], 'Unpaid'),
                ([deposit()], 'Deposit Paid'),
                ([{'status': 'Partially Paid', 'paid_gross_cents': 10, 'paid_net_cents': 10}], 'Partially Paid'),
                ([deposit(), deposit(is_extra=True)], 'Deposit Paid'),
                ([deposit(), {'is_extra': True}], 'Partially Paid'),
                ([paid(), {'is_extra': True}], 'Partially Paid'),
                ([{}, canceled(kept=5000)], 'Unpaid'),
                ([{}, {'is_extra': True}], 'Unpaid'),
                ([refunded(), {'is_extra': True}], 'Unpaid'),
                ([paid()], 'Paid in Full'),
                ([paid(), paid()], 'Paid in Full'),
                ([paid(), canceled()], 'Paid in Full'),
                ([paid(), canceled(kept=5000, refunded=5000)], 'Paid in Full'),
                ([refunded()], 'Refunded'),
                ([refunded(), refunded()], 'Refunded'),
                ([refunded(back=1000)], 'Partially Refunded'),
                ([refunded(), paid()], 'Partially Refunded'),
                ([paid(), refunded(back=1)], 'Partially Refunded'),
                ([canceled()], 'Canceled'),
                ([canceled(kept=5000, refunded=5000)], 'Refunded'),
                ([paid(square_status='SOMETHING_NEW', status='Unpaid')], 'Unpaid'),
        ):
            account = self.account = make_account()
            with self.subTest(rows=rows):
                for row in rows:
                    make_published(account, **row)
                self.assertEqual(self.roll().status, label)

    def test_only_dead_is_the_newest_label(self):
        now = timezone.now()
        make_published(self.account, published_at=now - timedelta(days=2), **canceled())
        make_published(self.account, published_at=now, square_status='FAILED', status='Failed', is_open=False,
                       balance_due_cents=0)
        self.assertEqual(self.roll().status, 'Failed')

    def test_example_of_the_design(self):
        make_published(self.account, **canceled(104500, kept=52250, refunded=10000))
        make_published(self.account, total_cents=104500)
        roll = self.roll()
        self.assertEqual((roll.invoiced_cents, roll.refunded_cents, roll.paid_cents, roll.balance_cents, roll.status),
                         (156750, 10000, 42250, 104500, 'Unpaid'))

    def test_a_real_invoice_counts_in_every_stage(self):
        for stage in ('building', 'queued', 'discarded', 'unknown', 'published'):
            self.account = make_account()
            make_published(self.account, stage=stage)
            self.assertEqual((self.roll().invoiced_cents, self.roll().open_count), (10000, 1), stage)

    def test_quote_sums_children_and_contact_only_its_own(self):
        contact = make_account(module='Contacts', kind='contact', record_id=CONTACT)
        quote = make_account(module='Get_A_Quote_Leads', kind='quote')
        child = make_account(parent_quote_id=quote.record_id)
        for account, total in ((contact, 100), (quote, 1000), (child, 20000)):
            make_published(account, total_cents=total)
        make_published(make_account(parent_quote_id=quote.record_id, environment='sandbox'), total_cents=7)
        totals = {}
        for account in (contact, quote, child):
            self.account = account
            totals[account.kind] = self.roll().invoiced_cents
        self.assertEqual(totals, {'contact': 100, 'quote': 21000, 'order': 20000})

    def test_unattached_counts_nowhere(self):
        make_manual()
        self.assertTrue(self.roll().empty)
        make_manual(self.account)
        self.assertEqual(self.roll().invoiced_cents, 10000)

    def test_link_and_due(self):
        now = timezone.now()
        first = make_published(self.account, published_at=now - timedelta(days=3), requests=[
            {'type': 'DEPOSIT', 'due_date': '2026-12-01', 'computed_cents': 5000, 'completed_cents': 5000},
            {'type': 'BALANCE', 'due_date': '2026-12-18', 'computed_cents': 5000, 'completed_cents': 0}])
        second = make_published(self.account, published_at=now - timedelta(days=2), is_extra=True, requests=[
            {'type': 'BALANCE', 'due_date': '2026-12-11', 'computed_cents': 10000, 'completed_cents': 0}])
        make_published(self.account, published_at=now, **paid())
        roll = self.roll()
        self.assertEqual((roll.link_invoice_id, roll.number, roll.next_due, roll.open_count),
                         (second.pk, second.invoice_number, date(2026, 12, 11), 2))
        Invoice.objects.filter(pk__in=[first.pk, second.pk]).update(is_open=False, square_status='CANCELED')
        self.assertNotIn(self.roll().link_invoice_id, (first.pk, second.pk))
        self.assertIsNone(self.roll().next_due)

    def test_ledger(self):
        now = timezone.now()
        make_published(self.account, ref='INV-0B5C6A8E', invoice_number='000123', is_extra=True, published_at=now,
                       **deposit(104500, refund_pending_cents=10000, requests=[
                           {'type': 'BALANCE', 'due_date': '2026-12-18', 'computed_cents': 1, 'completed_cents': 0}]))
        make_manual(self.account, invoice_number='000007', square_created_at=now - timedelta(days=9),
                    **canceled(9900))
        self.assertEqual(self.roll().ledger.split('\n'), [
            'INV-0B5C6A8E · #000123 · $1,045.00 · Deposit Paid · paid $522.50 · due $522.50 by 2026-12-18'
            ' · refund pending $100.00 · extra charge',
            'Made by hand · #000007 · $99.00 · Canceled'])

    def test_ledger_of_an_unpaid_deposit(self):
        """The date of the deposit stands beside the deposit, never beside the whole balance."""
        def request(kind, due, cents, done=0):
            return {'type': kind, 'due_date': due, 'computed_cents': cents, 'completed_cents': done}

        deposit, balance = request('DEPOSIT', '2026-12-06', 19500), request('BALANCE', '2026-12-17', 19500)
        one = make_published(self.account, total_cents=39000, balance_due_cents=39000, requests=[deposit, balance])
        for requests, owed, text in (
                ([deposit, balance], 39000, 'due $195.00 by 2026-12-06, balance $195.00 by 2026-12-17'),
                ([{**deposit, 'completed_cents': 10000}, balance], 29000,
                 'due $95.00 by 2026-12-06, balance $195.00 by 2026-12-17'),
                ([{**deposit, 'completed_cents': 19500}, balance], 19500, 'due $195.00 by 2026-12-17'),
                ([deposit, {**balance, 'due_date': '2026-12-06'}], 39000, 'due $390.00 by 2026-12-06'),
                ([deposit, balance], 35000, 'due $350.00'),   # the sums differ: no date is promised
                ([], 39000, 'due $390.00')):
            one.requests, one.balance_due_cents = requests, owed
            one.save()
            self.assertEqual(self.roll().ledger.split(' · ')[-1], text)

    def test_ledger_is_cut_by_whole_lines(self):
        for _ in range(60):
            make_published(self.account, **canceled())
        lines = self.roll().ledger.split('\n')
        self.assertLessEqual(len('\n'.join(lines)), 1900)
        self.assertEqual(lines[-1], f'+{60 - len(lines) + 1} older, see the panel')
        self.assertTrue(all(line.endswith('Canceled') for line in lines[:-1]))

    def test_property_invoiced_minus_refunded_is_paid_plus_balance(self):
        random.seed(7)
        for _ in range(60):
            account = self.account = make_account()
            for _ in range(random.randint(1, 5)):
                total = random.randint(100, 10**6)
                part = random.randint(0, total)
                make_published(account, **random.choice((
                    {'total_cents': total, 'is_extra': True}, deposit(total, is_extra=True), paid(total),
                    refunded(total, random.randint(1, total + 500)),   # with a tip
                    canceled(total, part, random.randint(0, part)),
                    refunded(total, 1, paid_gross_cents=part, paid_net_cents=max(0, part - 1),
                             square_status='REFUNDED'))))
            roll = self.roll()
            self.assertEqual(roll.invoiced_cents - roll.refunded_cents, roll.paid_cents + roll.balance_cents)


@patch('billing.zoho_sync.desired_fields', side_effect=fields_of)
class RefreshAccountTests(BillingTestCase):
    def test_stores_and_says_dirty_until_written(self, _fields):
        account = make_account()
        invoice = make_published(account, **deposit())
        self.assertTrue(status.refresh_account(account))
        account.refresh_from_db()
        self.assertEqual((account.status, account.invoiced_cents, account.paid_cents, account.balance_cents,
                          account.open_count, account.link_invoice_id),
                         ('Deposit Paid', 10000, 5000, 5000, 1, invoice.pk))
        self.assertEqual(len(account.rollup_hash), 64)
        account.written_hash = account.rollup_hash
        account.save()
        self.assertFalse(status.refresh_account(account))

    def test_nothing_left_is_written_once_as_empty(self, _fields):
        account = make_account()
        self.assertFalse(status.refresh_account(account))   # never had an invoice: nothing to write
        self.assertEqual(account.rollup_hash, '')
        invoice = make_published(account)
        status.refresh_account(account)
        account.written_hash = account.rollup_hash
        account.save()
        Invoice.objects.filter(pk=invoice.pk).update(account=None)
        self.assertTrue(status.refresh_account(account))
        self.assertEqual((account.status, account.link_invoice_id, account.invoiced_cents), ('', None, 0))

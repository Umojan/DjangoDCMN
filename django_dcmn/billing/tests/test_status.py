"""One invoice: amounts and the status table of DESIGN §2.6."""

import itertools
from datetime import date, datetime, timedelta
from datetime import timezone as tz

from billing import status
from billing.status import SquareFacts, derive
from billing.tests.support import BillingTestCase, make_manual, make_published
from crm.testing import NoNetworkTestCase

NOW = datetime(2026, 12, 4, 12, tzinfo=tz.utc)


def request(computed, completed=0, kind='BALANCE', due='2026-12-18'):
    return {'uid': kind, 'type': kind, 'due_date': due, 'computed_cents': computed, 'completed_cents': completed}


def payment(amount, *, number=1, state='COMPLETED', tip=0, refunds=(), refunded=0):
    return {'id': f'pay_{number}', 'order_id': 'ord_1', 'status': state, 'amount_cents': amount,
            'total_cents': amount + tip, 'refunded_cents': refunded, 'refund_ids': tuple(refunds)}


def refund(amount, *, number=1, state='COMPLETED', of=1):
    return {'id': f'ref_{number}', 'payment_id': f'pay_{of}', 'order_id': 'ord_r', 'status': state,
            'amount_cents': amount}


def facts(word, *requests, payments=(), refunds=(), total=None):
    return SquareFacts(
        square_status=word, version=1, started_at=NOW, requests=requests, payments=tuple(payments),
        refunds=tuple(refunds), total_cents=sum(r['computed_cents'] for r in requests) if total is None else total,
        number='000123', public_url='', title='', created_at=NOW, updated_at=NOW)


def run(word, *requests, payments=(), refunds=(), stored=0, total=None):
    """derive() gives the same for every order of the facts."""
    results = {derive(facts(word, *r, payments=p, refunds=f, total=total), stored_total_cents=stored)
               for r, p, f in itertools.product(*(itertools.permutations(group) for group in
                                                  (requests, payments, refunds)))}
    assert len(results) == 1, results
    return results.pop()


FULL = request(10000)
PAID = request(10000, 10000)
DEPOSIT, BALANCE = request(5000, kind='DEPOSIT', due='2026-12-07'), request(5000)
DEPOSIT_PAID, BALANCE_PAID = request(5000, 5000, kind='DEPOSIT', due='2026-12-07'), request(5000, 5000)


class StatusTableTests(NoNetworkTestCase):
    def test_row_01_refunded(self):
        result = run('REFUNDED', PAID, payments=[payment(10000, refunds=['ref_1'])], refunds=[refund(10000)])
        self.assertEqual((result.status, result.is_dead, result.paid_net_cents, result.refunded_cents),
                         ('Refunded', False, 0, 10000))

    def test_row_02_partially_refunded(self):
        result = run('PARTIALLY_REFUNDED', PAID, payments=[payment(10000, refunds=['ref_1'])],
                     refunds=[refund(4000)])
        self.assertEqual((result.status, result.is_dead, result.paid_net_cents), ('Partially Refunded', False, 6000))

    def test_row_03_all_refunded(self):
        for word in ('CANCELED', 'FAILED', 'PAID'):
            result = run(word, PAID, payments=[payment(10000, tip=500, refunds=['ref_1'])], refunds=[refund(10500)],
                         stored=10000)
            self.assertEqual(result.status, 'Refunded', word)

    def test_row_04_a_part_refunded(self):
        for word in ('CANCELED', 'FAILED', 'PAID'):
            result = run(word, PAID, payments=[payment(10000, tip=500, refunds=['ref_1'])], refunds=[refund(10000)],
                         stored=10000)
            self.assertEqual(result.status, 'Partially Refunded', word)

    def test_row_05_failed(self):
        self.assertEqual(run('FAILED', FULL, stored=10000).status, 'Failed')

    def test_row_06_canceled(self):
        self.assertEqual(run('CANCELED', FULL, stored=10000).status, 'Canceled')
        kept = run('CANCELED', DEPOSIT_PAID, request(0), payments=[payment(5000)], stored=10000)
        self.assertEqual((kept.status, kept.total_cents, kept.paid_net_cents, kept.balance_due_cents, kept.is_dead),
                         ('Canceled', 10000, 5000, 0, True))

    def test_row_07_paid(self):
        result = run('PAID', PAID, payments=[payment(10000)], stored=10000)
        self.assertEqual((result.status, result.is_open, result.is_dead, result.balance_due_cents, result.mismatch),
                         ('Paid in Full', False, False, 0, False))

    def test_row_08_unpaid(self):
        for word in ('SCHEDULED', 'UNPAID', 'PARTIALLY_PAID', 'PAYMENT_PENDING'):
            result = run(word, DEPOSIT, BALANCE, stored=10000)
            self.assertEqual((result.status, result.is_open, result.balance_due_cents, result.next_due),
                             ('Unpaid', True, 10000, date(2026, 12, 7)), word)
            self.assertEqual(result.payment_pending, word == 'PAYMENT_PENDING')

    def test_row_09_deposit_paid(self):
        for word in ('SCHEDULED', 'UNPAID', 'PARTIALLY_PAID', 'PAYMENT_PENDING'):
            result = run(word, DEPOSIT_PAID, BALANCE, payments=[payment(5000)])
            self.assertEqual((result.status, result.balance_due_cents, result.next_due, result.mismatch),
                             ('Deposit Paid', 5000, date(2026, 12, 18), False), word)
        more = run('PARTIALLY_PAID', DEPOSIT_PAID, request(5000, 1000), payments=[payment(6000)])
        self.assertEqual((more.status, more.balance_due_cents), ('Deposit Paid', 4000))

    def test_row_10_partially_paid(self):
        for word in ('UNPAID', 'PARTIALLY_PAID', 'PAYMENT_PENDING'):
            result = run(word, request(10000, 2500), payments=[payment(2500)])
            self.assertEqual((result.status, result.balance_due_cents), ('Partially Paid', 7500), word)
        part = run('PARTIALLY_PAID', request(5000, 4999, kind='DEPOSIT'), BALANCE, payments=[payment(4999)])
        self.assertEqual(part.status, 'Partially Paid')

    def test_row_11_draft(self):
        result = run('DRAFT', DEPOSIT, BALANCE, stored=10000)
        self.assertEqual((result.status, result.is_open, result.is_dead, result.balance_due_cents, result.next_due),
                         ('', False, False, 0, None))

    def test_row_12_unknown_word(self):
        result = run('SOMETHING_NEW', FULL, stored=10000)
        self.assertEqual((result.status, result.is_open, result.is_dead), ('', False, False))
        self.assertNotIn('SOMETHING_NEW', status.KNOWN_STATUSES)

    def test_square_word_is_first(self):
        self.assertEqual(run('REFUNDED', PAID, payments=[payment(10000)]).status, 'Refunded')
        self.assertEqual(run('PARTIALLY_REFUNDED', PAID, payments=[payment(10000, refunds=['ref_1'])],
                             refunds=[refund(10000)]).status, 'Partially Refunded')


class AmountTests(NoNetworkTestCase):
    def test_pending_refund_changes_nothing_but_the_note(self):
        result = run('PAID', PAID, payments=[payment(10000, refunds=['ref_1', 'ref_2'])],
                     refunds=[refund(4000, state='PENDING'), refund(1000, number=2, state='REJECTED')])
        self.assertEqual((result.status, result.refunded_cents, result.refund_pending_cents, result.paid_net_cents),
                         ('Paid in Full', 0, 4000, 10000))

    def test_refund_that_could_not_be_read(self):
        result = run('PAID', PAID, payments=[payment(10000, refunds=['ref_1', 'ref_2'], refunded=3000)],
                     refunds=[refund(1000)])
        self.assertEqual((result.refunded_cents, result.status, result.mismatch), (3000, 'Partially Refunded', True))

    def test_a_refund_twice_in_the_answer_counts_once(self):
        result = run('PAID', PAID, payments=[payment(10000, refunds=['ref_1'])], refunds=[refund(1000), refund(1000)])
        self.assertEqual(result.refunded_cents, 1000)

    def test_refund_of_two_payments(self):
        result = run('PAID', DEPOSIT_PAID, BALANCE_PAID,
                     payments=[payment(5000, refunds=['ref_1']), payment(5000, number=2, refunds=['ref_2'])],
                     refunds=[refund(5000), refund(2000, number=2, of=2)])
        self.assertEqual((result.refunded_cents, result.paid_net_cents, result.status), (7000, 3000,
                                                                                         'Partially Refunded'))

    def test_refund_with_tip_never_makes_the_net_negative(self):
        result = run('PAID', PAID, payments=[payment(10000, tip=1500, refunds=['ref_1'])], refunds=[refund(11500)])
        self.assertEqual((result.status, result.refunded_cents, result.paid_net_cents, result.paid_gross_cents),
                         ('Refunded', 11500, 0, 10000))

    def test_canceled_deposit_that_was_refunded_is_dead(self):
        for word, amount, label in (('REFUNDED', 5000, 'Refunded'), ('PARTIALLY_REFUNDED', 1000,
                                                                    'Partially Refunded')):
            for requests in ((DEPOSIT_PAID, BALANCE), (DEPOSIT_PAID, request(0)), (request(0), request(0))):
                result = run(word, *requests, payments=[payment(5000, refunds=['ref_1'])], refunds=[refund(amount)],
                             stored=10000)
                self.assertEqual((result.status, result.is_dead, result.total_cents, result.paid_gross_cents,
                                  result.balance_due_cents), (label, True, 10000, 5000, 0))

    def test_full_refund_where_square_lowers_the_requests(self):
        result = run('REFUNDED', request(10000, 0), payments=[payment(10000, refunds=['ref_1'])],
                     refunds=[refund(10000)], stored=10000)
        self.assertEqual((result.is_dead, result.paid_gross_cents, result.paid_net_cents), (False, 10000, 0))

    def test_total_of_a_closed_invoice_stays_ours(self):
        self.assertEqual(run('CANCELED', request(0), stored=10000).total_cents, 10000)
        self.assertEqual(run('CANCELED', request(0), total=10000).total_cents, 10000)   # a mirror seen the first time
        self.assertEqual(run('UNPAID', request(12000), stored=10000).total_cents, 12000)
        self.assertEqual(run('PAID', request(12000, 12000), payments=[payment(12000)], stored=10000).total_cents,
                         12000)   # edited and paid between two reads
        self.assertEqual(run('DRAFT', request(12000), stored=10000).total_cents, 12000)

    def test_paid_amount_of_a_canceled_invoice_comes_from_the_payments(self):
        result = run('CANCELED', request(10000, 0), stored=10000,
                     payments=[payment(5000), payment(700, number=2, state='FAILED')])
        self.assertEqual((result.paid_gross_cents, result.mismatch), (5000, False))

    def test_mismatch_shows_the_square_request_sum(self):
        for word, requests in (('PAID', (PAID,)), ('PARTIALLY_PAID', (DEPOSIT_PAID, BALANCE))):
            paid = sum(r['completed_cents'] for r in requests)
            result = run(word, *requests, payments=[payment(paid - 1)])
            self.assertEqual((result.mismatch, result.paid_gross_cents), (True, paid))
        self.assertFalse(run('CANCELED', FULL, stored=10000, payments=[payment(1)]).mismatch)

    def test_next_due_skips_what_is_paid(self):
        self.assertEqual(run('PARTIALLY_PAID', DEPOSIT_PAID, BALANCE, payments=[payment(5000)]).next_due,
                         date(2026, 12, 18))
        self.assertIsNone(run('CANCELED', DEPOSIT, BALANCE, stored=10000).next_due)
        self.assertIsNone(run('UNPAID', request(10000, due='')).next_due)


class MoneyClassTests(BillingTestCase):
    today = date(2026, 12, 4)

    def check(self, invoice, expected):
        self.assertEqual(status.money_class(invoice, today=self.today), expected)

    def test_open(self):
        for word in ('SCHEDULED', 'UNPAID', 'PARTIALLY_PAID', 'PAYMENT_PENDING', 'DRAFT'):
            self.check(make_manual(square_status=word), 'open')
        self.check(make_published(square_status='DRAFT', is_open=False), 'closed')   # our own draft

    def test_paid_for_180_days(self):
        for days, expected in ((0, 'paid'), (180, 'paid'), (181, 'closed')):
            for word in ('PAID', 'PARTIALLY_REFUNDED'):
                at = NOW - timedelta(days=days)
                fields = {'square_status': word, 'is_open': False, 'paid_gross_cents': 10000}
                self.check(make_manual(square_created_at=at, **fields), expected)
                self.check(make_published(published_at=at, square_created_at=NOW - timedelta(days=400), **fields),
                           expected)

    def test_closed(self):
        for word in ('CANCELED', 'FAILED', 'REFUNDED', 'DELETED', '', 'SOMETHING_NEW'):
            self.check(make_manual(square_status=word, is_open=False), 'closed')
        dead = make_manual(square_status='PARTIALLY_REFUNDED', is_open=False, paid_gross_cents=5000)
        self.assertTrue(status.is_dead(dead))
        self.check(dead, 'closed')

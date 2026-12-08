"""Relations, decisions, fingerprint, in-flight block, attach and detach, locks (DESIGN §2.5, §2.7, §2.9)."""

import itertools
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.db import transaction

from billing import locks, notes, rules, zoho_sync
from billing.errors import ConfirmRefused
from billing.models import BillingLock, Invoice, InvoiceAction, InvoiceDecision
from billing.tests.support import (
    BillingTestCase, BillingTransactionTestCase, make_account, make_invoice, make_manual, make_published, make_user,
)

CONTACT, OTHER_CONTACT = '6686316000000900001', '6686316000000900002'
EMAIL, OTHER_EMAIL = 'e' * 64, 'f' * 64
REAL_NOTE, REAL_MARK_DIRTY = notes.note, zoho_sync.mark_dirty


def order(**fields):
    return make_account(**fields)


def quote(**fields):
    return make_account(**({'module': 'Get_A_Quote_Leads', 'kind': 'quote'} | fields))


def contact(contact_id=CONTACT, **fields):
    return make_account(**({'module': 'Contacts', 'kind': 'contact', 'record_id': contact_id,
                            'zoho_contact_id': contact_id} | fields))


def rel(invoice, account, *, family=(), decisions=None):
    return rules.relation(invoice, account, {account.pk, *(member.pk for member in family)}, decisions or {})


class RelationTests(BillingTestCase):
    """The seven rows, first match wins."""

    def test_row_1_family(self):
        record, parent = order(), quote()
        child = order(parent_quote_id=parent.record_id)
        for home, target, family in ((record, record, ()), (parent, child, (parent,)), (child, parent, (child,))):
            invoice = make_published(home)
            for decisions in ({}, {invoice.pk: 'not'}):
                self.assertEqual(rel(invoice, target, family=family, decisions=decisions), 'this')
        attached = make_manual(record, not_an_order=True)
        self.assertEqual(rel(attached, record), 'this')

    def test_row_2_decisions(self):
        record = order()
        for invoice in (make_manual(), make_manual(not_an_order=True), make_published(order()),
                        make_published(contact())):
            self.assertEqual(rel(invoice, record, decisions={invoice.pk: 'same'}), 'this')
            self.assertEqual(rel(invoice, record, decisions={invoice.pk: 'not'}), 'other')
            self.assertNotEqual(rel(invoice, record, decisions={invoice.pk + 1000: 'same'}), 'this')

    def test_row_3_not_an_order(self):
        for target in (order(), quote(), contact()):
            self.assertEqual(rel(make_manual(not_an_order=True), target), 'other')

    def test_row_4_hand_made_not_attached(self):
        for target in (order(), quote(), contact()):
            self.assertEqual(rel(make_manual(), target), 'loose')

    def test_row_5_contact_or_quote_of_the_same_client(self):
        record = order(email_hash=EMAIL)
        for home, expected in (
                (contact(), 'loose'), (contact(OTHER_CONTACT), 'other'),
                (quote(zoho_contact_id=CONTACT), 'loose'),
                (quote(zoho_contact_id='', email_hash=EMAIL), 'loose'),
                (quote(zoho_contact_id=OTHER_CONTACT, email_hash=EMAIL), 'loose'),
                (quote(zoho_contact_id=OTHER_CONTACT, email_hash=OTHER_EMAIL), 'other')):
            self.assertEqual(rel(make_published(home), record), expected, home)
        by_recipient = make_published(quote(zoho_contact_id=''), zoho_contact_id='', email_hash=EMAIL)
        self.assertEqual(rel(by_recipient, record), 'loose')

    def test_row_6_we_bill_a_contact_or_a_quote(self):
        for target in (contact(), quote()):
            for home in (order(), order(zoho_contact_id=OTHER_CONTACT), order(zoho_contact_id='')):
                self.assertEqual(rel(make_published(home), target), 'loose')
        self.assertEqual(rel(make_published(contact(OTHER_CONTACT)), quote(zoho_contact_id=CONTACT)), 'loose')

    def test_row_7_another_order(self):
        self.assertEqual(rel(make_published(order()), order()), 'other')
        self.assertEqual(rel(make_manual(order()), order()), 'other')

    def test_empty_ids_never_match(self):
        empty = order(zoho_contact_id='', email_hash='')
        self.assertEqual(rel(make_published(quote(zoho_contact_id='', email_hash=''), zoho_contact_id=''), empty),
                         'other')
        nobody = make_published(contact(''), zoho_contact_id='')
        self.assertEqual(rel(nobody, empty), 'other')

    def test_the_contact_is_never_family_of_an_order(self):
        home, record = contact(), order()
        self.assertEqual(rel(make_published(home), record, family=(home,)), 'loose')
        self.assertEqual(rel(make_published(record), home), 'loose')
        self.assertEqual(rel(make_published(home, is_extra=True), home), 'this')

    def test_decision_needed(self):
        for relation, fields, needed in (
                ('loose', {}, True), ('loose', {'square_status': 'DRAFT', 'is_open': False}, True),
                ('loose', {'square_status': 'PAID', 'is_open': False, 'paid_gross_cents': 10000}, True),
                ('loose', {'square_status': 'CANCELED', 'is_open': False}, False),
                ('this', {}, False), ('other', {}, False)):
            invoice = make_manual(**fields)
            today = invoice.created_at.date()
            self.assertEqual(rules.needs_decision(invoice, relation, today), needed)
            if relation == 'loose' and not invoice.is_open and invoice.square_status == 'PAID':
                self.assertFalse(rules.needs_decision(invoice, relation, today + timedelta(days=181)))


class FingerprintTests(BillingTestCase):
    base = {'rows': [('inv_1', 'open'), ('inv_2', 'paid')], 'undecided': [], 'inflight': [], 'customers': ['c1', 'c2'],
            'paid_hint': False}

    def test_order_does_not_matter(self):
        prints = {rules.fingerprint(**(self.base | {'rows': list(rows), 'customers': list(customers)}))
                  for rows in itertools.permutations(self.base['rows'])
                  for customers in itertools.permutations(['c1', 'c2', 'c2'])}
        self.assertEqual(len(prints), 1)
        self.assertRegex(prints.pop(), r'^[0-9a-f]{64}$')

    def test_each_part_matters(self):
        first = rules.fingerprint(**self.base)
        for change in ({'rows': [('inv_1', 'paid'), ('inv_2', 'paid')]}, {'rows': [('inv_1', 'open')]},
                       {'undecided': ['inv_9']}, {'inflight': [uuid.uuid4()]}, {'customers': ['c1']},
                       {'paid_hint': True}):
            self.assertNotEqual(rules.fingerprint(**(self.base | change)), first, change)


class InFlightTests(BillingTestCase):
    def blocking(self, account, *, family=(), contact_id=CONTACT, email_hash=EMAIL, exclude=None):
        return rules.blocking_in_flight(account, family=[account, *family], contact_id=contact_id,
                                        email_hash=email_hash, exclude=exclude)

    def test_same_record_and_family(self):
        parent = quote()
        child = order(parent_quote_id=parent.record_id)
        for stage in ('queued', 'sending', 'unknown', 'cleanup'):
            sending = make_invoice(parent, stage=stage)
            self.assertEqual(self.blocking(parent), [sending])
            self.assertEqual(self.blocking(child, family=[parent]), [sending])
            self.assertEqual(self.blocking(parent, exclude=sending), [])
            Invoice.objects.filter(pk=sending.pk).update(stage='discarded')

    def test_contact_and_its_order_both_ways(self):
        person, record = contact(), order()
        for home, target in ((person, record), (record, person)):
            sending = make_invoice(home, stage='queued')
            self.assertEqual(self.blocking(target), [sending])
            Invoice.objects.filter(pk=sending.pk).update(stage='discarded')

    def test_copy_rule_order_and_its_quote(self):
        parent, record = quote(email_hash=EMAIL, zoho_contact_id=''), order(zoho_contact_id='')
        sending = make_invoice(parent, stage='sending', email_hash=EMAIL, zoho_contact_id='')
        self.assertEqual(self.blocking(record, contact_id=''), [sending])

    def test_phone_takes_the_place_of_the_email(self):
        parent, record = quote(zoho_contact_id=''), order(zoho_contact_id='')
        sending = make_invoice(parent, stage='sending', phone_hash='p' * 64, zoho_contact_id='')
        self.assertEqual(self.blocking(record, contact_id='', email_hash='p' * 64), [sending])

    def test_another_order_of_the_client_is_only_information(self):
        make_invoice(order(), stage='sending', email_hash=EMAIL)
        self.assertEqual(self.blocking(order()), [])

    def test_not_blocking(self):
        record = order()
        make_invoice(record, stage='building')
        make_invoice(record, stage='dry_run', mode='dry_run')
        make_invoice(record, stage='queued', mode='dry_run')
        make_published(record)
        make_invoice(contact(OTHER_CONTACT), stage='queued', zoho_contact_id=OTHER_CONTACT)
        make_invoice(contact(environment='sandbox'), stage='queued')
        nobody = order(zoho_contact_id='')
        make_invoice(quote(zoho_contact_id=''), stage='queued', zoho_contact_id='')
        self.assertEqual(self.blocking(record), [])
        self.assertEqual(self.blocking(nobody, contact_id='', email_hash=''), [])

    def test_a_decision_not_for_this_order(self):
        record, person = order(), contact()
        sending = make_invoice(person, stage='unknown')
        InvoiceDecision.objects.create(account=record, invoice=sending, decision='not')
        self.assertEqual(self.blocking(record), [])


class AttachCase(BillingTestCase):
    def setUp(self):
        super().setUp()
        self.dirty = self.enterContext(patch('billing.zoho_sync.mark_dirty'))
        self.notes = self.enterContext(patch('billing.notes.note'))
        self.user = make_user('manager')
        self.actor = {'kind': 'staff', 'staff_user_id': self.user.pk, 'login': 'person@example.com'}

    def dirtied(self):
        return {account.pk for call in self.dirty.call_args_list for account in call.args[0]}


class AttachTests(AttachCase):
    def test_matrix(self):
        homes = {'none': None, 'order': order(), 'quote': quote(), 'contact': contact()}
        targets = {'order': order(), 'quote': quote(), 'contact': contact(OTHER_CONTACT)}
        ours = {('contact', 'order'), ('contact', 'quote'), ('quote', 'order')}
        for (source, home), (kind, target) in itertools.product(homes.items(), targets.items()):
            with self.subTest(source=source, target=kind):
                self.assertEqual(rules.may_attach(make_manual(home), target), source == 'none')
                if home is not None:
                    invoice = make_published(home, is_extra=True)
                    self.assertEqual(rules.may_attach(invoice, target), (source, kind) in ours)

    def test_never(self):
        person, record = contact(), order()
        for stage in ('building', 'queued', 'sending', 'unknown', 'cleanup', 'discarded', 'dry_run'):
            self.assertFalse(rules.may_attach(make_invoice(person, stage=stage, mode='dry_run'), record), stage)
        self.assertFalse(rules.may_attach(make_published(record), record))
        self.assertFalse(rules.may_attach(make_manual(environment='sandbox'), record))

    def test_attach_hand_made(self):
        record, invoice = order(), make_manual(not_an_order=True)
        rules.attach(invoice, record, actor=self.actor)
        self.assertEqual((invoice.account, invoice.not_an_order, invoice.is_extra), (record, False, False))
        self.assertEqual(self.dirtied(), {record.pk})   # mark_dirty adds the parent quote
        action = InvoiceAction.objects.get(kind='attached')
        self.assertEqual((action.invoice, action.account, action.caller, action.actor),
                         (invoice, record, 'panel', {'kind': 'staff', 'staff_user_id': self.user.pk}))
        self.assertEqual([call.args[1] for call in self.notes.call_args_list], ['attached'])
        with self.assertRaises(ConfirmRefused):
            rules.attach(invoice, order(), actor=self.actor)

    def test_one_payment_counts_once(self):
        invoice = make_manual()
        stale = Invoice.objects.get(pk=invoice.pk)
        first, second = order(), order()
        rules.attach(invoice, first, actor=self.actor)
        with self.assertRaises(ConfirmRefused):
            rules.attach(stale, second, actor=self.actor)
        self.assertEqual(Invoice.objects.get(pk=invoice.pk).account, first)

    def test_meeting_an_open_primary_makes_it_extra(self):
        record = order()
        make_published(record)
        for invoice in (make_manual(), make_published(contact())):
            rules.attach(invoice, record, actor=self.actor)
            self.assertTrue(invoice.is_extra)
        closed = make_manual(is_open=False, square_status='PAID')
        rules.attach(closed, record, actor=self.actor)
        self.assertFalse(closed.is_extra)

    def test_detach_ours_goes_back(self):
        person, parent, record = contact(), quote(), order()
        for origin in (person, parent):
            invoice = make_published(origin)
            rules.attach(invoice, record, actor=self.actor)
            rules.detach(invoice, actor=self.actor)
            self.assertEqual(invoice.account, origin)
            self.assertEqual(self.notes.call_args.args[1], 'detached')
            self.assertEqual(self.notes.call_args.args[0].account, record)   # the Note goes to the record it left
            self.assertEqual(InvoiceDecision.objects.get(account=record, invoice=invoice).decision, 'not')
            self.assertEqual(rules.relation(invoice, record, {record.pk}, rules.decisions_of(record)), 'other')

    def test_detach_hand_made(self):
        record = order()
        invoice = make_manual()
        rules.decide(record, {str(invoice.public_id): 'same'}, actor=self.actor)
        invoice.refresh_from_db()
        self.assertEqual(invoice.account, record)
        rules.detach(invoice, actor=self.actor)
        self.assertIsNone(invoice.account)
        self.assertEqual(rules.relation(invoice, record, {record.pk}, rules.decisions_of(record)), 'other')

    def test_detach_refused(self):
        record = order()
        for invoice in (make_manual(), make_published(record), make_invoice(record, stage='sending')):
            with self.assertRaises(ConfirmRefused):
                rules.detach(invoice, actor=self.actor)

    def test_detach_to_a_record_with_an_open_primary(self):
        person = contact()
        invoice, record = make_published(person), order()
        rules.attach(invoice, record, actor=self.actor)
        make_published(person)
        rules.detach(invoice, actor=self.actor)
        self.assertTrue(invoice.is_extra)

    def test_with_the_real_outbox(self):
        self.enterContext(patch('billing.notes.note', REAL_NOTE))
        self.enterContext(patch('billing.zoho_sync.mark_dirty', REAL_MARK_DIRTY))
        parent = quote()
        record, invoice = order(parent_quote_id=parent.record_id), make_manual()
        rules.attach(invoice, record, actor=self.actor)
        rules.detach(invoice, actor=self.actor)
        queued = InvoiceAction.objects.filter(invoice=invoice, data__has_key='event')
        self.assertEqual({(row.account, row.data['event']) for row in queued},
                         {(record, 'attached'), (record, 'detached')})
        for account in (record, parent):
            account.refresh_from_db()
            self.assertEqual(account.zoho_state, 'dirty')


class DecideTests(AttachCase):
    def test_stores_attaches_and_audits(self):
        record = order()
        mine, theirs, elsewhere = make_manual(), make_manual(), make_published(order())
        rules.decide(record, {str(mine.public_id): 'same', str(theirs.public_id): 'not',
                              str(elsewhere.public_id).upper(): 'same'}, actor=self.actor)
        self.assertEqual(rules.decisions_of(record), {mine.pk: 'same', theirs.pk: 'not', elsewhere.pk: 'same'})
        self.assertEqual([Invoice.objects.get(pk=row.pk).account_id for row in (mine, theirs, elsewhere)],
                         [record.pk, None, elsewhere.account_id])
        self.assertEqual(InvoiceAction.objects.filter(kind='decided').count(), 3)
        self.assertEqual(InvoiceDecision.objects.get(invoice=mine).by, self.user)

    def test_a_choice_can_change(self):
        record, invoice = order(), make_manual()
        for choice in ('not', 'same'):
            rules.decide(record, {str(invoice.public_id): choice}, actor=self.actor)
        self.assertEqual(rules.decisions_of(record), {invoice.pk: 'same'})

    def test_all_or_nothing(self):
        record, invoice = order(), make_manual()
        sandbox = make_manual(environment='sandbox')
        for bad in ({'not-a-uuid': 'same'}, {str(uuid.uuid4()): 'same'}, {str(sandbox.public_id): 'not'}):
            with self.assertRaises(ConfirmRefused), transaction.atomic():
                rules.decide(record, {str(invoice.public_id): 'same'} | bad, actor=self.actor)
        with self.assertRaises(ConfirmRefused), transaction.atomic():
            rules.decide(record, {str(invoice.public_id): 'maybe'}, actor=self.actor)
        rules.decide(record, {}, actor=self.actor)
        self.assertFalse(InvoiceDecision.objects.exists())
        self.assertIsNone(Invoice.objects.get(pk=invoice.pk).account)


class LockTests(BillingTestCase):
    def test_keys(self):
        person = contact()
        record = make_account(module='Deals', record_id='1', zoho_contact_id=CONTACT)
        self.assertEqual(locks.keys_for([record], contact_id=CONTACT, email_hash=EMAIL, phone_hash='p'),
                         ['acc:Deals:1', f'em:{EMAIL}', 'ph:p', f'zc:{CONTACT}'])
        self.assertTrue(set(locks.keys_for([record])) & set(locks.keys_for([person])))   # a Contact and its order
        self.assertEqual(locks.keys_for([make_account(module='Deals', record_id='2', zoho_contact_id='')]),
                         ['acc:Deals:2'])
        self.assertEqual(locks.keys_for([]), [])

    def test_every_key_fits(self):
        account = make_account(module='M' * 64, record_id='9' * 32, zoho_contact_id='8' * 32)
        self.assertTrue(all(len(key) <= 120 for key in locks.keys_for([account], email_hash=EMAIL)))

    def test_hold_creates_missing_rows_once_and_locks_in_one_order(self):
        with transaction.atomic():
            locks.hold(['zc:2', 'acc:1'])
            locks.hold(['em:3', 'zc:2', 'zc:2'])
            with self.assertNumQueries(2):
                locks.hold(['em:3', 'acc:1'])
            locks.hold([])
        self.assertEqual(sorted(BillingLock.objects.values_list('key', flat=True)), ['acc:1', 'em:3', 'zc:2'])


class LockOutsideTransactionTests(BillingTransactionTestCase):
    def test_refused(self):
        with self.assertRaises(transaction.TransactionManagementError):
            locks.hold(['zc:2'])
        self.assertFalse(BillingLock.objects.exists())

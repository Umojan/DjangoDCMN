"""Stages: every allowed and forbidden move, promotion, return to draft (DESIGN §2.3)."""

import uuid
from datetime import timedelta
from pathlib import Path

from django.core import mail
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

import billing
from billing import states
from billing.models import Invoice, InvoiceAction
from billing.states import StageConflict, move, promote, return_to_draft
from billing.tests.support import BillingTestCase, make_account, make_invoice, make_manual, make_user

STAGES = ('building', 'queued', 'sending', 'unknown', 'cleanup', 'published', 'discarded', 'dry_run', 'imported')
ALLOWED = {   # the table of §2.3, without (none) → … and the promotion
    ('building', 'queued'), ('building', 'dry_run'), ('building', 'discarded'), ('queued', 'sending'),
    ('queued', 'building'), ('sending', 'building'), ('sending', 'cleanup'), ('cleanup', 'building'),
    ('sending', 'published'), ('sending', 'unknown'), ('unknown', 'published'), ('unknown', 'cleanup'),
    ('unknown', 'building'),
}
SENT = {'square_customer_id': 'cus_1', 'square_order_id': 'ord_1', 'square_version': 3, 'square_status': 'DRAFT',
        'fingerprint': 'f' * 64, 'gates': {'mode': 'live'}, 'lease_token': 'token', 'attempts': 2,
        'generation': 1, 'revision': 4}


def at(stage, **fields):
    return make_invoice(stage=stage, **fields)


class MoveTests(BillingTestCase):
    def test_every_pair(self):
        for old in STAGES:
            for new in STAGES:
                invoice = at(old)
                with self.subTest(old=old, new=new):
                    if (old, new) in ALLOWED:
                        self.assertIs(move(invoice, new, expected={old}), invoice)
                        self.assertEqual(invoice.stage, new)
                    else:
                        with self.assertRaises(StageConflict):
                            move(invoice, new, expected={old})
                    self.assertEqual(Invoice.objects.get(pk=invoice.pk).stage,
                                     new if (old, new) in ALLOWED else old)

    def test_all_expected_stages_must_allow_the_move(self):
        invoice = at('queued')
        for expected in ((), ('queued', 'published'), ('nothing',)):
            with self.assertRaises(StageConflict):
                move(invoice, 'building', expected=expected)
        self.assertEqual(move(invoice, 'building', expected=('queued', 'sending')).stage, 'building')

    def test_the_update_is_conditional(self):
        first = at('queued')
        second = Invoice.objects.get(pk=first.pk)   # another worker with the old row in memory
        move(first, 'sending', expected={'queued'}, lease_token='a')
        with self.assertRaises(StageConflict):
            move(second, 'sending', expected={'queued'}, lease_token='b')
        second.refresh_from_db()
        self.assertEqual((second.stage, second.lease_token), ('sending', 'a'))

    def test_a_mirror_never_moves(self):
        mirror = make_manual()
        Invoice.objects.filter(pk=mirror.pk).update(stage='sending')
        with self.assertRaises(StageConflict):
            move(mirror, 'published', expected={'sending'})

    def test_generation_grows_at_every_confirm(self):
        invoice = at('building', return_code='paused')
        for generation in (1, 2):
            move(invoice, 'queued', expected={'building'}, send_nonce=f'nonce{generation}')
            self.assertEqual((invoice.generation, invoice.return_code), (generation, ''))
            move(invoice, 'building', expected={'queued'})

    def test_nothing_of_a_try_stays_in_the_draft(self):
        invoice = at('sending', next_attempt_at=timezone.now(), window_ends_at=timezone.now(),
                     lease_until=timezone.now(), precheck_at=timezone.now(), scan_id=uuid.uuid4(),
                     send_nonce='nonce', square_invoice_id='inv_1', **SENT)
        move(invoice, 'building', expected={'sending'})
        self.assertEqual(
            (invoice.square_customer_id, invoice.square_order_id, invoice.square_invoice_id, invoice.square_version,
             invoice.square_status, invoice.fingerprint, invoice.scan_id, invoice.gates, invoice.lease_token,
             invoice.lease_until, invoice.next_attempt_at, invoice.window_ends_at, invoice.precheck_at,
             invoice.attempts),
            ('', '', '', None, '', '', None, {}, '', None, None, None, None, 0))
        self.assertEqual((invoice.generation, invoice.revision, invoice.send_nonce), (1, 5, 'nonce'))

    def test_published_and_end_stages_are_stamped(self):
        self.assertIsNotNone(move(at('sending'), 'published', expected={'sending'}).published_at)
        moment = timezone.now() - timedelta(days=1)
        self.assertEqual(move(at('sending', published_at=moment), 'published', expected={'sending'}).published_at,
                         moment)
        self.assertIsNotNone(move(at('building'), 'discarded', expected={'building'}).closed_at)

    def test_second_send_of_one_account_is_refused_by_the_database(self):
        account = make_account()
        at('sending', account=account)
        with self.assertRaises(IntegrityError), transaction.atomic():
            move(make_invoice(account), 'queued', expected={'building'})

    def test_only_states_changes_a_stage(self):
        for path in Path(billing.__path__[0]).rglob('*.py'):
            if 'tests' in path.parts or 'migrations' in path.parts or path.name == 'states.py':
                continue
            source = path.read_text(encoding='utf-8')
            self.assertNotIn('.stage = ', source, path)
            self.assertNotIn("update(stage=", source, path)


class ReturnTests(BillingTestCase):
    def test_without_a_square_invoice_to_building(self):
        for stage in ('queued', 'sending', 'unknown'):
            invoice = return_to_draft(at(stage, **(SENT | {'square_order_id': f'ord_{stage}'})), 'paused')
            self.assertEqual((invoice.stage, invoice.return_code, invoice.square_order_id), ('building', 'paused', ''))
            action = InvoiceAction.objects.get(invoice=invoice)
            self.assertEqual((action.kind, action.data['code'], action.data['from'], action.data['to']),
                             ('returned', 'paused', stage, 'building'))

    def test_with_a_square_draft_to_cleanup_then_building(self):
        for stage in ('sending', 'unknown'):
            invoice = return_to_draft(at(stage, square_invoice_id=f'inv_{stage}', lease_token='x'), 'scan_changed')
            self.assertEqual((invoice.stage, invoice.return_code, invoice.square_invoice_id, invoice.lease_token),
                             ('cleanup', 'scan_changed', f'inv_{stage}', ''))
            self.assertIsNotNone(invoice.next_attempt_at)
            return_to_draft(invoice, 'other')
            self.assertEqual((invoice.stage, invoice.return_code, invoice.square_invoice_id),
                             ('building', 'scan_changed', ''))
            self.assertEqual(InvoiceAction.objects.filter(invoice=invoice, kind='returned').count(), 1)

    def test_not_in_flight(self):
        for stage in set(STAGES) - states.IN_FLIGHT:
            with self.assertRaises(StageConflict):
                return_to_draft(at(stage), 'paused')

    def test_the_returned_draft_wins_over_a_newer_one(self):
        account, user = make_account(), make_user()
        invoice = make_invoice(account, owner=user, stage='sending')
        newer = make_invoice(account, owner=user)
        theirs = make_invoice(account, owner=make_user())

        return_to_draft(invoice, 'price_changed')

        newer.refresh_from_db()
        theirs.refresh_from_db()
        self.assertEqual((invoice.stage, newer.stage, theirs.stage), ('building', 'discarded', 'building'))
        self.assertEqual(InvoiceAction.objects.get(invoice=newer).kind, 'discarded')

    def test_a_send_from_the_old_review_is_stale(self):
        invoice = at('sending', revision=7)
        self.assertEqual(return_to_draft(invoice, 'paused').revision, 8)


class PromoteTests(BillingTestCase):
    def test_from_each_stage(self):
        for stage in set(STAGES) - {'imported', 'published'}:
            with self.subTest(stage=stage):
                mail.outbox.clear()
                invoice = at(stage, mode='dry_run' if stage == 'dry_run' else 'live', closed_at=timezone.now(),
                             lease_token='x', square_invoice_id=f'inv_{stage}')
                with self.captureOnCommitCallbacks(execute=True):
                    promote(invoice, reason='webhook')
                self.assertEqual((invoice.stage, invoice.mode, invoice.closed_at, invoice.lease_token,
                                  invoice.square_invoice_id), ('published', 'live', None, '', f'inv_{stage}'))
                self.assertIsNotNone(invoice.published_at)
                action = InvoiceAction.objects.get(invoice=invoice)
                self.assertEqual((action.kind, action.data), ('promoted_by_sync', {'reason': 'webhook', 'from': stage}))
                self.assertEqual(len(mail.outbox), 0 if stage == 'sending' else 1)

    def test_published_stays_and_is_not_audited(self):
        moment = timezone.now() - timedelta(days=1)
        invoice = promote(at('published', published_at=moment), reason='webhook')
        self.assertEqual((invoice.stage, invoice.published_at), ('published', moment))
        self.assertFalse(InvoiceAction.objects.exists())

    def test_a_mirror_is_refused(self):
        with self.assertRaises(StageConflict):
            promote(make_manual(), reason='webhook')

    def test_the_worker_that_was_sending_finds_a_conflict(self):
        invoice = at('sending')
        promote(Invoice.objects.get(pk=invoice.pk), reason='webhook')
        with self.assertRaises(StageConflict):
            move(invoice, 'unknown', expected={'sending'})
        self.assertFalse(connection.needs_rollback)

"""Billing tables, constraints, migrations, stubs and task limits."""

import importlib
import pkgutil
from datetime import date, timedelta
from io import StringIO

from celery import current_app
from django.apps import apps
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.models import ProtectedError
from django.test import TransactionTestCase
from django.utils import timezone

import billing
from billing.models import (BillingControl, BillingLock, DiscountRule, Invoice, InvoiceAction, InvoiceDecision,
                            InvoiceStep, SquareCustomerLink, SquareEvent)
from billing.tests.support import (GROUPS, BillingTestCase, make_account, make_invoice, make_line, make_manual,
                                   make_price, make_published, make_user)

QUOTES = ('quotes', '0001_initial')


class ModelCase(BillingTestCase):
    def assertRefused(self, call, *args, **fields):
        with transaction.atomic(), self.assertRaises(IntegrityError):
            call(*args, **fields)


class TableTests(ModelCase):
    def test_twelve_tables_without_choices(self):
        models = list(apps.get_app_config('billing').get_models())
        self.assertEqual({model.__name__ for model in models}, {
            'BillingControl', 'BillingLock', 'SquareCustomerLink', 'OrderAccount', 'Invoice', 'InvoiceLine',
            'InvoiceDecision', 'PriceItem', 'DiscountRule', 'InvoiceStep', 'SquareEvent', 'InvoiceAction'})
        for model in models:
            for field in model._meta.fields:
                self.assertFalse(field.choices, f'{model.__name__}.{field.name}')
                if field.name.endswith('_cents'):
                    self.assertEqual(field.get_internal_type(), 'BigIntegerField', f'{model.__name__}.{field.name}')

    def test_control_is_one_row_with_the_documented_limits(self):
        BillingControl.objects.create()
        BillingControl(paused=True).save()

        control = BillingControl.objects.get()

        self.assertEqual((control.pk, control.paused), (1, True))
        self.assertEqual((control.agent_max_total_cents, control.manager_max_total_cents,
                          control.agent_max_typed_cents, control.manager_max_typed_cents),
                         (500000, 2500000, 150000, 1000000))
        self.assertEqual((control.due_days_full, control.due_days_deposit, control.due_days_balance), (7, 3, 14))
        self.assertFalse(control.other_charge_managers_only)

    def test_new_invoice_has_its_own_names(self):
        first, second = make_invoice(), make_invoice()

        self.assertRegex(first.ref, r'^INV-[0-9A-F]{8}$')
        self.assertEqual(len(first.link_token), 22)
        self.assertEqual(len({first.ref, second.ref}), 2)
        self.assertEqual(len({first.link_token, second.link_token}), 2)
        self.assertEqual(len({first.public_id, second.public_id}), 2)
        self.assertEqual((first.stage, first.generation, first.revision, first.send_nonce), ('building', 0, 0, None))

    def test_an_order_is_not_a_test_record_by_default(self):
        self.assertFalse(apps.get_model('billing', 'OrderAccount')(module='Deals').is_test)


class InvoiceConstraintTests(ModelCase):
    def test_one_row_per_square_object_and_environment(self):
        make_manual(square_invoice_id='inv_1', square_order_id='ord_1')

        self.assertRefused(make_manual, square_invoice_id='inv_1', square_order_id='ord_2')
        self.assertRefused(make_manual, square_invoice_id='inv_2', square_order_id='ord_1')
        make_manual(square_invoice_id='inv_1', square_order_id='ord_1', environment='sandbox')
        make_manual(square_invoice_id='', square_order_id='')
        make_manual(square_invoice_id='', square_order_id='')

    def test_one_draft_per_account_and_login(self):
        account, user = make_account(), make_user()
        draft = make_invoice(account, owner=user)

        self.assertRefused(make_invoice, account, owner=user)
        make_invoice(account, owner=make_user())
        make_invoice(make_account(), owner=user)
        Invoice.objects.filter(pk=draft.pk).update(stage='discarded')
        make_invoice(account, owner=user)

    def test_one_live_send_in_flight_per_account(self):
        for stage in ('queued', 'sending', 'unknown', 'cleanup'):
            with self.subTest(stage=stage):
                account = make_account()
                make_invoice(account, stage=stage)
                for other in ('queued', 'sending', 'unknown', 'cleanup'):
                    self.assertRefused(make_invoice, account, stage=other)
                make_invoice(account, stage='queued', mode='dry_run')
                make_invoice(account, stage='published')

    def test_one_open_primary_invoice_per_account(self):
        account = make_account()
        first = make_published(account)

        self.assertRefused(make_published, account)
        make_published(account, is_extra=True)
        make_manual(account)
        make_manual(account)
        Invoice.objects.filter(pk=first.pk).update(is_open=False, square_status='CANCELED')
        make_published(account)

    def test_send_nonce_is_used_once(self):
        make_invoice(send_nonce='a' * 32)

        self.assertRefused(make_invoice, send_nonce='a' * 32)

    def test_money_and_recipient_hold_while_sending(self):
        self.assertRefused(make_invoice, total_cents=-1)
        for stage in ('queued', 'sending', 'dry_run'):
            with self.subTest(stage=stage):
                self.assertRefused(make_invoice, stage=stage, payment_plan='deposit', total_cents=101,
                                   deposit_cents=50, balance_cents_planned=50)
                make_invoice(stage=stage, payment_plan='deposit', total_cents=101, deposit_cents=51,
                             balance_cents_planned=50)
                self.assertRefused(make_invoice, stage=stage, recipient_email='')
                make_invoice(stage=stage, recipient_email='', delivery='link')
                make_invoice(stage=stage, recipient_email='', pii_purged_at=timezone.now())

    def test_square_state_is_never_lost_to_a_check(self):
        """A draft that was edited without an email is found published, with another total than planned."""
        draft = make_invoice(recipient_email='', payment_plan='deposit', total_cents=100, deposit_cents=50,
                             balance_cents_planned=50)

        Invoice.objects.filter(pk=draft.pk).update(stage='published', square_status='UNPAID', total_cents=90)
        Invoice.objects.filter(pk=draft.pk).update(stage='discarded')

        self.assertEqual(Invoice.objects.get(pk=draft.pk).total_cents, 90)

    def test_records_with_invoices_are_not_deleted(self):
        invoice = make_published()
        InvoiceAction.objects.create(invoice=invoice, kind='published', caller='system')

        with self.assertRaises(ProtectedError):
            invoice.account.delete()
        with self.assertRaises(ProtectedError):
            invoice.delete()


class RowConstraintTests(ModelCase):
    def test_line_limits(self):
        invoice = make_invoice()
        make_line(invoice, quantity=99, unit_cents=1, discount_cents=99)

        self.assertRefused(make_line, invoice, position=1)
        self.assertRefused(make_line, invoice, quantity=0)
        self.assertRefused(make_line, invoice, quantity=100)
        self.assertRefused(make_line, invoice, unit_cents=0)
        self.assertRefused(make_line, invoice, quantity=2, unit_cents=50, discount_cents=101)
        self.assertRefused(make_line, invoice, discount_cents=-1)

    def test_prices_need_a_written_approval(self):
        today = date(2026, 12, 4)
        self.assertRefused(make_price, approved_on=None)
        self.assertRefused(make_price, approval_note='')

        price = make_price(valid_from=today, valid_to=today)
        self.assertTrue(price.offered(today))
        self.assertFalse(price.offered(today - timedelta(days=1)))
        self.assertFalse(price.offered(today + timedelta(days=1)))
        self.assertTrue(make_price().offered(today))
        self.assertFalse(make_price(active=False).offered(today))
        self.assertFalse(make_price(approved=False).offered(today))

    def test_discount_limits(self):
        def rule(**fields):
            return DiscountRule.objects.create(**({'code': f'd{DiscountRule.objects.count()}', 'name': 'Follow-up',
                                                   'kind': 'percent', 'percent_bp': 1000, 'cap_cents': 5000} | fields))

        self.assertFalse(rule().approved)
        rule(kind='manual', percent_bp=0)
        rule(percent_bp=5000)
        for bad in ({'cap_cents': 0}, {'percent_bp': 0}, {'percent_bp': 5001}, {'approved': True}):
            with self.subTest(bad=bad):
                self.assertRefused(rule, **bad)

    def test_customer_links(self):
        def link(**fields):
            return SquareCustomerLink.objects.create(**({
                'environment': 'fake', 'party_key': 'zc:1', 'square_customer_id': 'cus_1', 'match_hash': 'h1',
                'origin': 'matched'} | fields))

        link(is_primary=True)
        self.assertRefused(link)
        self.assertRefused(link, square_customer_id='cus_2', is_primary=True)
        link(square_customer_id='cus_2', is_primary=True, state='gone')
        link(square_customer_id='cus_1', party_key='zc:2')
        link(square_customer_id='', party_key='zc:3', state='creating')
        self.assertRefused(link, square_customer_id='', party_key='zc:4', state='creating')
        link(square_customer_id='', party_key='zc:4', state='creating', match_hash='h2')

    def test_unique_keys(self):
        account = make_account()
        invoice = make_published(account)
        InvoiceDecision.objects.create(account=account, invoice=invoice, decision='same')
        InvoiceStep.objects.create(invoice=invoice, name='order', generation=1, idempotency_key='k1')
        SquareEvent.objects.create(event_id='e1', environment='fake', event_type='invoice.updated')
        BillingLock.objects.create(key='zc:1')

        self.assertRefused(make_account, record_id=account.record_id)
        make_account(record_id=account.record_id, environment='sandbox')
        self.assertRefused(InvoiceDecision.objects.create, account=account, invoice=invoice, decision='not')
        self.assertRefused(InvoiceStep.objects.create, invoice=invoice, name='order', generation=1,
                           idempotency_key='k2')
        self.assertRefused(InvoiceStep.objects.create, invoice=invoice, name='invoice', generation=1,
                           idempotency_key='k1')
        InvoiceStep.objects.create(invoice=invoice, name='order', generation=2, idempotency_key='k2')
        self.assertRefused(SquareEvent.objects.create, event_id='e1', environment='fake', event_type='refund.created')
        self.assertRefused(BillingLock.objects.create, key='zc:1')


class MigrationTests(ModelCase):
    def test_no_migration_is_missing(self):
        call_command('makemigrations', 'billing', '--check', '--dry-run', stdout=StringIO())

    def test_production_needs_only_the_billing_migrations(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        dependencies = {dep for key, migration in loader.disk_migrations.items() if key[0] == 'billing'
                        for dep in migration.dependencies if dep[0] != 'billing'}
        self.assertEqual(dependencies, {QUOTES, ('auth', '__first__'), ('auth', '0012_alter_user_first_name_max_length')})

        leaf = next(key for key in loader.graph.leaf_nodes('billing'))
        production = {node for app in ('auth', 'admin', 'sessions', 'contenttypes', 'orders', 'quotes', 'crm', 'reviews')
                      for leaf_node in loader.graph.leaf_nodes(app) for node in loader.graph.forwards_plan(leaf_node)}
        self.assertEqual({app for app, _ in set(loader.graph.forwards_plan(leaf)) - production}, {'billing'})

    def test_groups_are_made_empty(self):
        groups = Group.objects.filter(name__startswith='billing_')

        self.assertEqual(set(groups.values_list('name', flat=True)), set(GROUPS.values()))
        for group in groups:
            self.assertFalse(group.permissions.exists() or group.user_set.exists())


class MigrateFromProductionTests(TransactionTestCase):
    def test_billing_can_be_removed_and_added_again(self):
        """Without `billing` the database is the production schema (its groups may already be there)."""
        def tables():
            return {name for name in connection.introspection.table_names() if name.startswith('billing_')}

        before = tables()
        self.assertEqual(len(before), 12)
        try:
            MigrationExecutor(connection).migrate([('billing', None)])
            self.assertEqual(tables(), set())
        finally:
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes('billing'))
        self.assertEqual(tables(), before)
        self.assertEqual(Group.objects.filter(name__in=GROUPS.values()).count(), 3)


class PackageTests(ModelCase):
    def test_every_module_imports(self):
        names = [module.name for module in pkgutil.walk_packages(billing.__path__, 'billing.')
                 if '.migrations' not in module.name and '.tests' not in module.name]
        for name in names:
            with self.subTest(module=name):
                importlib.import_module(name)
        self.assertIn('billing.square.client', names)

    def test_every_task_has_time_limits(self):
        long = {'billing.tasks.reconcile_invoices', 'billing.tasks.nightly_sweep'}
        tasks = {name: task for name, task in current_app.tasks.items() if name.startswith('billing.')}
        self.assertEqual(set(tasks), {f'billing.tasks.{name}' for name in (
            'process_invoice', 'cleanup_invoice', 'scan_client', 'apply_square_event', 'sync_account', 'tick',
            'reconcile_invoices', 'nightly_sweep', 'purge_billing_pii')})
        for name, task in tasks.items():
            self.assertEqual((task.soft_time_limit, task.time_limit), (110, 120) if name in long else (50, 60), name)

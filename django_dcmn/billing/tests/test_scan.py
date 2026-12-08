"""The client scan: what is found, its classes and relations, scope, failures, fingerprint (DESIGN §2.9)."""

import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings

from billing import drafts, flags, locations, rules, scan
from billing.models import Invoice, InvoiceAction, SquareCustomerLink
from billing.square import fake
from billing.square.client import client as square_client
from billing.tasks import scan_client
from billing.tests.engine_support import CONTACT, EMAIL, NAME, OTHER_CONTACT, PHONE, RECORD, RECORD_2, EngineCase
from billing.tests.support import make_account, make_invoice, make_manual, make_published, make_user
from billing.types import CustomerChoice, RecipientInput

QUOTE = '6686316000033717016'


class ScanCase(EngineCase):
    def scan(self, record_id=RECORD, *, module='Apostille_Services', email=EMAIL, phone=PHONE, user=None, account=None):
        account = account or self.account(record_id, module)
        scan_id = scan.start(account, recipient=drafts.normalise(RecipientInput(NAME, email, phone)),
                             user=user or self.user)
        return scan.load(scan_id, account=account, user=user or self.user)

    def refs(self, rows):
        return [row.ref for row in rows]


class FindingTests(ScanCase):
    def test_nothing(self):
        view = self.scan()
        self.assertEqual((view.state, view.profiles, view.this, view.loose, view.other, view.needs_extra),
                         ('done', (), (), (), (), False))
        self.assertEqual(self.writes(), [])
        self.assertEqual(InvoiceAction.objects.get(kind='scan_done').data, {'state': 'done', 'profiles': 0, 'rows': 0})

    def test_hand_made(self):
        customer = self.customer()
        open_id = self.hand_made(customer=customer)
        draft_id = self.hand_made(customer=customer, draft=True)
        paid_id = self.hand_made(customer=customer)
        self.square.pay(paid_id)
        canceled_id = self.hand_made(customer=customer)
        self.square.cancel_in_dashboard(canceled_id)
        view = self.scan()
        found = {row.number: row for row in view.loose}
        rows = {Invoice.objects.get(invoice_number=number).square_invoice_id: row for number, row in found.items()}
        self.assertEqual({square_id: (row.money_class, row.needs_decision) for square_id, row in rows.items()}, {
            open_id: ('open', True), draft_id: ('open', True), paid_id: ('paid', True), canceled_id: ('closed', False)})
        row = rows[open_id]
        self.assertEqual((row.hand_made, row.line_names, row.recipient), (True, ('Apostille by hand',),
                                                                          f'ZZ TEST Jane Doe, {EMAIL}'))
        self.assertIn('squareupsandbox.com', row.url)
        self.assertEqual(rows[draft_id].square_status, 'DRAFT')
        (profile,) = view.profiles
        self.assertEqual((profile.customer_id, profile.open_count, profile.match, profile.proof),
                         (customer, 2, ('email',), True))

    def test_every_location_the_inactive_one_too(self):
        customer = self.customer()
        self.hand_made(customer=customer, location_id='L_VA')
        old = self.hand_made(customer=customer)
        with self.square._world() as state:
            state['invoices'][old]['location_id'] = 'L_OLD'
        self.assertEqual(len(self.scan().loose), 2)

    def test_every_page(self):
        customer = self.customer()
        for _ in range(4):
            self.hand_made(customer=customer)
        with patch.dict('billing.square.client.PAGE', {'invoices': 2}):
            self.assertEqual(len(self.scan().loose), 4)

    def test_too_many_pages_is_a_failure(self):
        customer = self.customer()
        for _ in range(4):
            self.hand_made(customer=customer)
        with patch.dict('billing.square.client.PAGE', {'invoices': 1}), patch('billing.square.client.MAX_PAGES', 3):
            view = self.scan()
        self.assertEqual((view.state, view.code, view.loose), ('failed', 'square_down', ()))

    def test_the_mirror_is_used_too(self):
        """Known by the hash of the email, with another profile that the search does not find."""
        email_hash = drafts.normalise(RecipientInput('', EMAIL, '')).email_hash
        make_manual(email_hash=email_hash)
        make_manual(email_hash='f' * 64)
        make_manual(square_status='DELETED', email_hash=email_hash)
        self.assertEqual(len(self.scan().loose), 1)

    def test_rows_of_another_environment_and_drafts_are_no_rows(self):
        account = self.account()
        make_invoice(account)
        make_published(account, environment='sandbox')
        make_published(account, mode='dry_run', stage='dry_run')
        view = self.scan()
        self.assertEqual((view.this, view.loose, view.other), ((), (), ()))

    def test_old_closed_rows_are_hidden(self):
        customer = self.customer()
        self.hand_made(customer=customer)
        paid = self.hand_made(customer=customer)
        self.square.pay(paid)
        with self.square._world() as state:
            for item in state['invoices'].values():
                item['created_at'] = '2024-01-01T00:00:00.000Z'
        view = self.scan()
        self.assertEqual([row.money_class for row in view.loose], ['open'])   # an open one is always shown

    def test_ours(self):
        invoice = self.sent()
        view = self.scan()
        (row,) = view.this
        self.assertEqual((row.ref, row.hand_made, row.money_class, row.recipient, row.needs_decision),
                         (invoice.ref, False, 'open', '', False))
        self.assertEqual(row.line_names, ('Test charge',))
        self.assertTrue(row.url.endswith(f'/billing/i/{invoice.link_token}/'))
        self.assertEqual((view.needs_extra, view.extra_reasons), (True, ('open',)))
        self.assertEqual(row.due, invoice.due_full.isoformat())

    def test_the_date_is_the_eastern_day(self):
        """As on the result page: 19:23 in Washington is the next day in UTC."""
        invoice = self.sent()
        Invoice.objects.filter(pk=invoice.pk).update(published_at='2026-12-04T00:23:00Z')
        (row,) = self.scan().this
        self.assertEqual(row.date, '2026-12-03')

    def test_several_profiles(self):
        one, two = self.customer(), self.customer(phone=PHONE)
        SquareCustomerLink.objects.create(environment='fake', party_key='zc:9', zoho_contact_id='9', origin='matched',
                                          square_customer_id=two, state='active')
        view = self.scan()
        self.assertEqual([(profile.customer_id, profile.also_other_contact) for profile in view.profiles],
                         [(one, False), (two, True)])

    def test_phone_overflow(self):
        for _ in range(11):
            self.customer(email='', phone=PHONE)
        view = self.scan()
        self.assertEqual((view.phone_overflow, view.profiles), (True, ()))

    def test_a_row_changed_since_the_mirror_is_read_again(self):
        invoice = self.sent()
        self.square.pay(invoice.square_invoice_id)   # no webhook came
        self.assertEqual(self.scan().this[0].status, 'Paid in Full')


class RelationTests(ScanCase):
    """The rows of §2.9 through the scan."""

    def setUp(self):
        super().setUp()
        self.crm.add('Contacts', id=CONTACT, Full_Name=NAME, Email=EMAIL, Phone=PHONE)
        self.crm.add('Get_A_Quote_Leads', id=QUOTE, Client_Name=NAME, Client_Email=EMAIL, Client_Phone=PHONE,
                     Name_of_Client={'id': CONTACT, 'name': NAME})

    def test_contact_then_order_and_the_other_way(self):
        contact = make_account(module='Contacts', kind='contact', record_id=CONTACT)
        on_contact = make_published(contact)
        view = self.scan()
        self.assertEqual((self.refs(view.loose), view.loose[0].needs_decision), ([on_contact.ref], True))
        on_order = make_published(self.account())
        view = self.scan(CONTACT, module='Contacts')
        self.assertEqual((self.refs(view.this), self.refs(view.loose)), ([on_contact.ref], [on_order.ref]))

    def test_quote_and_a_copy_rule_order_without_a_lookup(self):
        quote = make_account(module='Get_A_Quote_Leads', kind='quote', record_id=QUOTE)
        on_quote = make_published(quote)
        self.assertEqual(self.refs(self.scan().loose), [on_quote.ref])
        on_order = make_published(self.account())
        self.assertEqual(self.refs(self.scan(QUOTE, module='Get_A_Quote_Leads').loose), [on_order.ref])

    def test_family(self):
        self.record(RECORD, Quote_Request={'id': QUOTE, 'name': 'Q'})
        account = self.account()
        self.assertEqual(account.parent_quote_id, QUOTE)
        parent = make_published(next(member for member in rules_family(account) if member.kind == 'quote'))
        mine = make_published(account)
        self.assertEqual(set(self.refs(self.scan().this)), {parent.ref, mine.ref})
        self.assertEqual(set(self.refs(self.scan(QUOTE, module='Get_A_Quote_Leads').this)), {parent.ref, mine.ref})

    def test_another_order_is_information(self):
        self.record(RECORD_2)
        other = make_published(self.account(RECORD_2))
        view = self.scan()
        self.assertEqual((self.refs(view.other), view.needs_extra), ([other.ref], False))

    def test_another_client_is_not_listed(self):
        self.record(RECORD_2, contact=OTHER_CONTACT, Client_Email='x@example.com')
        make_published(self.account(RECORD_2))
        self.assertEqual(self.scan().other, ())

    def test_decisions(self):
        mirror = make_manual(email_hash=drafts.normalise(RecipientInput('', EMAIL, '')).email_hash)
        account = self.account()
        view = self.scan()
        for choice, group in (('not', 'other'), ('same', 'this')):
            rules.decide(account, {str(mirror.public_id): choice}, actor={'kind': 'staff'})
            now = scan.load(view.scan_id, account=account, user=self.user)   # the same scan, the decisions of now
            self.assertEqual(self.refs(getattr(now, group)), [mirror.ref])
            self.assertEqual(now.loose, ())
        self.assertTrue(now.needs_extra)

    def test_typed_email_meets_the_quote_of_that_email(self):
        email_hash = drafts.normalise(RecipientInput('', 'typed@example.com', '')).email_hash
        quote = make_account(module='Get_A_Quote_Leads', kind='quote', record_id=QUOTE, zoho_contact_id='',
                             email_hash=email_hash)
        invoice = make_published(quote, zoho_contact_id='', email_hash=email_hash)
        self.assertEqual(self.refs(self.scan(email='typed@example.com').loose), [invoice.ref])

    def test_payment_hint(self):
        self.crm.records['Apostille_Services'][RECORD]['Payment_Status'] = 'Fully Paid'
        view = self.scan()
        self.assertEqual((view.needs_extra, view.extra_reasons), (True, ('payment_hint',)))

    def test_paid_in_this_order(self):
        invoice = self.sent()
        self.square.pay(invoice.square_invoice_id)
        self.assertEqual(self.scan().extra_reasons, ('paid',))


def rules_family(account):
    from billing.sources import family_of

    return family_of(account)


class StateTests(ScanCase):
    def test_failures(self):
        for op, kind, code in (('search_customers', 'timeout', 'square_down'), ('search_customers', '500', 'square_down'),
                               ('search_customers', '429', 'square_down'), ('search_customers', '401', 'square_auth'),
                               ('search_customers', '400:BAD_REQUEST', 'square_down')):
            with self.subTest(kind=kind):
                for _ in range(3):
                    self.square.fail_next(op, kind)
                view = self.scan()
                self.assertEqual((view.state, view.code, view.profiles), ('failed', code, ()))
                with self.square._world() as state:
                    state['faults'] = []
                for key in ('billing:square:auth_failed', 'billing:square:circuit', 'billing:square:circuit:failures'):
                    cache.delete(key)

    def test_one_read_error_is_tried_again(self):
        self.square.fail_next('search_customers', 'timeout')
        self.assertEqual(self.scan().state, 'done')

    def test_zoho(self):
        account = self.account()
        self.crm.records['Apostille_Services'].pop(RECORD)
        self.assertEqual(self.scan(account=account).code, 'not_found')

    def test_a_bug_is_a_failure_too(self):
        account = self.account()
        with patch.object(scan, 'collect', side_effect=RuntimeError), self.assertLogs(level='ERROR'):
            scan_id = scan.start(account, recipient=drafts.normalise(RecipientInput('', EMAIL, '')), user=self.user)
        self.assertEqual(scan.load(scan_id, account=account, user=self.user).state, 'failed')

    def test_broker_down(self):
        with patch.object(scan_client, 'delay', side_effect=OSError), self.assertLogs(level='ERROR'):
            self.assertEqual(self.scan().code, 'square_down')

    def test_running_then_done(self):
        account = self.account()
        with patch.object(scan_client, 'delay'):
            scan_id = scan.start(account, recipient=drafts.normalise(RecipientInput('', EMAIL, '')), user=self.user)
        self.assertEqual(scan.load(scan_id, account=account, user=self.user).state, 'running')
        scan_client(scan_id)
        self.assertEqual(scan.load(scan_id, account=account, user=self.user).state, 'done')
        self.square.calls.clear()
        scan_client(scan_id)   # queued twice
        scan.run('no such scan')
        self.assertEqual(self.ops(), [])

    def test_not_configured(self):
        with override_settings(SQUARE_ENVIRONMENT='sandbox', INVOICES_MODE='dry_run'):
            account = self.account()
            make_published(account)
            view = self.scan(account=account)
        self.assertEqual((view.state, len(view.this)), ('not_configured', 1))
        self.assertEqual(self.ops(), [])

    def test_off(self):
        account = self.account()
        with patch.object(scan_client, 'delay'):
            scan_id = scan.start(account, recipient=drafts.normalise(RecipientInput('', EMAIL, '')), user=self.user)
        with override_settings(INVOICES_ENABLED='off'):
            self.assertEqual(scan_client(scan_id), 'skipped')
            scan.run(scan_id)
        self.assertEqual(scan.load(scan_id, account=account, user=self.user).code, 'off')
        self.assertEqual(self.ops(), [])

    def test_scope(self):
        account = self.account()
        view = self.scan()
        self.assertIsNone(scan.load(view.scan_id, account=account, user=make_user()))
        self.record(RECORD_2)
        self.assertIsNone(scan.load(view.scan_id, account=self.account(RECORD_2), user=self.user))
        self.assertIsNone(scan.load('', account=account, user=self.user))
        self.assertIsNone(scan.load('x', account=account, user=self.user))

    def test_json_able_and_no_row_ids_in_the_view(self):
        self.hand_made()
        view = self.scan()
        json.dumps(cache.get(scan.CACHE_KEY.format(scan_id=view.scan_id)))
        self.assertFalse(hasattr(view.loose[0], 'pk'))

    def test_reads_only(self):
        """A stray draft of ours is left for a job that may write."""
        self.hand_made()
        with patch.object(flags, 'effective_mode', return_value='dry_run'):
            self.assertEqual(self.scan().state, 'done')
        self.assertEqual(self.writes(), [])


class FingerprintTests(ScanCase):
    def test_what_changes_it(self):
        customer = self.customer()
        first = self.scan().fingerprint
        self.assertEqual(self.scan().fingerprint, first)
        self.hand_made(customer=customer, draft=True)
        second = self.scan().fingerprint
        self.assertNotEqual(first, second)
        mirror = Invoice.objects.get()
        rules.decide(self.account(), {str(mirror.public_id): 'not'}, actor={'kind': 'staff'})
        self.assertEqual(self.scan().fingerprint, first)   # dismissed rows are not in it
        self.customer(phone=PHONE)
        self.assertNotEqual(self.scan().fingerprint, first)

    def test_open_to_paid(self):
        invoice = self.sent()
        before = self.scan().fingerprint
        self.square.pay(invoice.square_invoice_id)
        self.assertNotEqual(self.scan().fingerprint, before)

    def test_amounts_do_not_count(self):
        invoice = self.sent(plan='deposit')
        before = self.scan().fingerprint
        self.square.pay(invoice.square_invoice_id)
        self.assertEqual(self.scan().fingerprint, before)   # still open

    def test_a_profile_bound_to_another_client(self):
        """Other words on the screen: the profile is also used for another contact."""
        one = self.customer()
        before = self.scan().fingerprint
        SquareCustomerLink.objects.create(environment='fake', party_key='zc:9', zoho_contact_id='9', origin='matched',
                                          square_customer_id=one, state='active')
        self.assertNotEqual(self.scan().fingerprint, before)

    def test_a_profile_we_made_does_not_count(self):
        before = self.scan().fingerprint
        customer = self.customer()
        SquareCustomerLink.objects.create(environment='fake', party_key='zc:1', origin='created', state='active',
                                          square_customer_id=customer)
        self.assertEqual(self.scan().fingerprint, before)

    def test_in_flight(self):
        before = self.scan().fingerprint
        other = make_invoice(self.account(), stage='queued')
        self.assertNotEqual(self.scan().fingerprint, before)
        view = scan.view_for(other, square_client('read'))   # its own row is left out
        self.assertEqual(view.fingerprint, before)

    def test_hint(self):
        before = self.scan().fingerprint
        self.crm.records['Apostille_Services'][RECORD]['Payment_Status'] = 'Fully Paid'
        self.assertNotEqual(self.scan().fingerprint, before)

    def test_panel_and_worker_agree(self):
        """The fingerprint of the review is the one of the precheck."""
        customer = self.customer()
        self.hand_made(customer=customer)
        self.scan()
        mirror = Invoice.objects.get(source='square_manual')
        rules.decide(self.account(), {str(mirror.public_id): 'same'}, actor={'kind': 'staff'})
        draft = self.draft(choice=CustomerChoice(customer), extra='A second copy')
        view = scan.view_for(draft, square_client('read'))
        self.assertEqual(view.fingerprint, draft.fingerprint)
        self.assertEqual([row.relation for row in view.this], ['this'])


class LocationTests(ScanCase):
    def test_cache(self):
        self.assertEqual([item.id for item in locations.active()], ['L_DC', 'L_VA'])
        locations.active()
        self.assertEqual(self.ops(), ['list_locations'])
        self.assertEqual(locations.get('L_DC').timezone, 'America/New_York')
        self.assertEqual(self.ops(), ['list_locations'])
        self.assertIsNone(locations.get('L_NEW'))   # a miss is read again
        self.assertEqual(self.ops(), ['list_locations'] * 2)

    def test_names_and_order(self):
        with override_settings(SQUARE_LOCATION_IDS='L_VA, L_OLD, L_NONE, L_DC'):
            self.assertEqual([item.id for item in locations.active()], ['L_VA', 'L_DC'])
        with override_settings(SQUARE_LOCATION_IDS='L_VA'):
            self.assertFalse(locations.usable(locations.get('L_DC')))

    def test_usable(self):
        place = locations.get('L_DC')
        self.assertTrue(locations.usable(place))
        for change in ({'status': 'INACTIVE'}, {'currency': 'CAD'}):
            self.assertFalse(locations.usable(type(place)(**(vars(place) | change))))

    def test_per_environment(self):
        locations.active()
        with override_settings(SQUARE_ENVIRONMENT='sandbox'):
            self.assertIsNone(cache.get(locations.CACHE_KEY.format(environment=flags.environment())))

    def test_fake_resets(self):
        self.assertIs(fake.current(), self.square)

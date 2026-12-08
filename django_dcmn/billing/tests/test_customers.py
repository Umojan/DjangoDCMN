"""Square profiles: search, proof, reservation, merge (DESIGN §2.1, §2.4 step 2, §2.8)."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings

from billing import customers, drafts, scan, sources, status, zoho_sync
from billing.errors import Returned
from billing.models import InvoiceStep, OrderAccount, SquareCustomerLink
from billing.square import fake
from billing.square.client import client as square_client
from billing.square.types import SquareCustomer
from billing.tests.engine_support import (CONTACT, EMAIL, OTHER_CONTACT, PHONE, RECORD, RECORD_2, EngineCase,
                                          Killed)
from billing.tests.support import make_invoice
from billing.types import CustomerChoice, Recipient, RecipientInput

PARTY = f'zc:{CONTACT}'
RECORD_3, QUOTE = '6686316000033717003', '6686316000033717016'


def recipient(name='Jane Doe', email=EMAIL, phone=PHONE) -> Recipient:
    return drafts.normalise(RecipientInput(name, email, phone))


def link(customer_id='cus_x', *, party=PARTY, contact=CONTACT, **fields) -> SquareCustomerLink:
    return SquareCustomerLink.objects.create(**({
        'environment': 'fake', 'party_key': party, 'zoho_contact_id': contact, 'square_customer_id': customer_id,
        'origin': 'matched', 'state': 'active'} | fields))


class PartyAndBodyTests(EngineCase):
    def test_party_key(self):
        self.assertEqual(customers.party_key(CONTACT, 'Deals', '1'), f'zc:{CONTACT}')
        self.assertEqual(customers.party_key(None, 'Deals', '1'), 'rec:Deals:1')
        self.assertEqual(customers.party_key('', 'Deals', '1'), 'rec:Deals:1')

    def test_body(self):
        self.assertEqual(customers.customer_body(recipient('Jane Doe Smith'), reference_id='7', key='k'), {
            'idempotency_key': 'k', 'given_name': 'Jane', 'family_name': 'Doe Smith', 'email_address': EMAIL,
            'phone_number': PHONE, 'reference_id': '7'})
        body = customers.customer_body(recipient('Jane', email='', phone='(202) 555-0123'), reference_id='', key='k')
        self.assertEqual(body, {'idempotency_key': 'k', 'given_name': 'Jane', 'phone_number': PHONE})
        bad = customers.customer_body(recipient('Jane', phone='123'), reference_id='', key='k')
        self.assertNotIn('phone_number', bad)   # a phone that is no number never leaves the app
        long = customers.customer_body(recipient('A' * 400 + ' ' + 'B' * 400), reference_id='', key='k')
        self.assertLessEqual(max(len(value) for value in long.values()), 300)

    def test_a_raw_phone_of_the_row_is_not_sent(self):
        invoice = make_invoice(recipient_phone='call me')
        self.assertEqual(customers.recipient_of(invoice).phone_e164, '')


class SearchTests(EngineCase):
    def find(self, who=None, *, contact=CONTACT, party=PARTY):
        profiles, overflow = customers.find_profiles(party, who or recipient(), contact_id=contact,
                                                     client=square_client('read'))
        return [profile.id for profile in profiles], overflow

    def test_none(self):
        self.assertEqual(self.find(), ([], False))

    def test_each_way(self):
        by_reference = self.customer(email='other@example.com', reference_id=CONTACT)
        by_email = self.customer()
        by_phone = self.customer(email='', phone=PHONE)
        known = self.customer(email='known@example.com')
        link(known)
        self.customer(email='stranger@example.com')
        self.assertEqual(self.find(), ([known, by_reference, by_email, by_phone], False))

    def test_one_profile_once(self):
        one = self.customer(phone=PHONE, reference_id=CONTACT)
        link(one)
        self.assertEqual(self.find(), ([one], False))

    def test_phone_overflow(self):
        for _ in range(11):
            self.customer(email='', phone=PHONE)
        by_email = self.customer()
        self.assertEqual(self.find(), ([by_email], True))

    def test_ten_by_phone_are_listed(self):
        for _ in range(10):
            self.customer(email='', phone=PHONE)
        found, overflow = self.find()
        self.assertEqual((len(found), overflow), (10, False))

    def test_empty_values_never_match(self):
        self.customer()
        self.assertEqual(self.find(recipient(email='', phone=''), contact=None, party=''), ([], False))
        self.assertEqual(self.ops(), [])

    def test_gone_and_merged_are_not_listed(self):
        gone = self.customer(email='a@example.com')
        link(gone, state='gone')
        deleted = self.customer(email='b@example.com')
        link(deleted, party='zc:1', contact='1')
        self.square.delete_customer(deleted)
        self.assertEqual(self.find(party='zc:1', contact='1'), ([], False))

    def test_known_ids(self):
        link('cus_1')
        link('cus_2', is_primary=True)
        link('cus_3', state='gone')
        link('cus_4', party='rec:Deals:1', contact='', match_hash='h' * 64, origin='created')
        link('cus_5', party='rec:Deals:2', contact='', match_hash='h' * 64, origin='picked')
        link('cus_6', environment='sandbox')
        self.assertEqual(customers.known_ids(PARTY, 'h' * 64), ['cus_2', 'cus_1', 'cus_4'])
        self.assertEqual(customers.known_ids('', ''), [])


class ProofTests(EngineCase):
    def profile(self, **fields) -> SquareCustomer:
        return SquareCustomer(**({name: '' for name in (
            'id', 'given_name', 'family_name', 'company_name', 'email', 'phone', 'reference_id', 'created_at')}
            | {'version': 0} | fields))

    def test_is_proof(self):
        zoho = recipient()
        for fields, contact, expected in (
                ({'email': EMAIL}, None, True), ({'email': EMAIL.upper()}, None, True),
                ({'phone': '(202) 555-0123'}, None, True), ({'reference_id': CONTACT}, CONTACT, True),
                ({'reference_id': CONTACT}, None, False), ({'email': 'x@example.com'}, CONTACT, False), ({}, '', False),
                # An office phone: the other email says that it is another person.
                ({'phone': PHONE, 'email': 'bob@agency.com'}, CONTACT, False)):
            self.assertEqual(customers.is_proof(self.profile(**fields), zoho, contact), expected, fields)
        self.assertFalse(customers.is_proof(self.profile(), recipient(email='', phone=''), None))
        self.assertTrue(customers.is_proof(self.profile(phone=PHONE, email='bob@agency.com'), recipient(email=''), None))

    def test_permanent_link_only_on_proof(self):
        mine = self.customer()
        invoice = self.sent(choice=CustomerChoice(mine))
        self.assertEqual(self.links(), [(PARTY, mine, 'matched', 'active', True)])
        self.assertEqual(invoice.square_customer_id, mine)
        self.assertEqual(OrderAccount.objects.get(module='Contacts').record_id, CONTACT)   # it shows the id

    def test_a_typed_email_binds_nothing(self):
        """A typo or a forwarder: the profile is used for this invoice only."""
        forwarder = self.customer(email='boss@example.com', name='ZZ TEST Boss')
        invoice = self.sent(email='boss@example.com', phone='', choice=CustomerChoice(forwarder))
        self.assertEqual((invoice.square_customer_id, self.links()), (forwarder, []))

    def test_our_own_write_is_no_proof(self):
        """Zoho has no email, so an equal phone is proof. The phone we would add ourselves is not."""
        self.crm.records['Apostille_Services'][RECORD]['Client_Email'] = ''
        boss = self.customer(email='boss@example.com', name='ZZ TEST Boss')
        invoice = self.sent(email='boss@example.com', choice=CustomerChoice(boss, add_phone=True))
        self.assertEqual((invoice.square_customer_id, self.links()), (boss, []))
        self.assertNotIn('phone_number', self.world()['customers'][boss])

    def test_our_own_email_is_no_proof(self):
        """The mirror case: a typed phone finds a profile without an email."""
        self.crm.records['Apostille_Services'][RECORD]['Phone_Number'] = ''
        other = self.customer(email='', phone='+13015550199', name='ZZ TEST Boss')
        invoice = self.sent(phone='+13015550199', delivery='link', choice=CustomerChoice(other, add_email=True))
        self.assertEqual((invoice.square_customer_id, self.links()), (other, []))
        self.assertNotIn('email_address', self.world()['customers'][other])

    def test_second_profile_is_not_primary(self):
        one, two = self.customer(), self.customer(phone=PHONE)
        self.sent(choice=CustomerChoice(one))
        self.record(RECORD_2)
        self.sent(RECORD_2, choice=CustomerChoice(two))
        self.assertEqual(self.links(), [(PARTY, one, 'matched', 'active', True), (PARTY, two, 'matched', 'active', False)])

    def test_zoho_changed_since_the_review(self):
        """Proof is what Zoho says now, not what the manager typed."""
        one = self.customer()
        invoice = self.queued(choice=CustomerChoice(one))
        self.crm.records['Apostille_Services'][RECORD] |= {'Client_Email': 'new@example.com', 'Phone_Number': ''}
        invoice.square_customer_id = ''
        profile = customers.resolve(invoice, square_client('write'))
        self.assertEqual((profile.id, self.links()), (one, []))


class ResolveTests(EngineCase):
    def test_new(self):
        invoice = self.sent()
        (row,) = SquareCustomerLink.objects.all()
        self.assertEqual((row.state, row.origin, row.is_primary, row.zoho_contact_id, row.match_hash),
                         ('active', 'created', True, CONTACT, invoice.email_hash))
        self.assertEqual(row.reserved_by, invoice)
        self.assertNotIn('login', row.created_by)
        self.assertIn('customer_created', self.actions(invoice))

    def test_new_is_found_by_the_next_order(self):
        first = self.sent()
        self.record(RECORD_2)
        draft = self.draft(RECORD_2)
        view = scan.load(str(draft.scan_id), account=draft.account, user=self.user)
        self.assertEqual([(profile.customer_id, profile.proof) for profile in view.profiles],
                         [(first.square_customer_id, True)])

    def test_phone_only(self):
        self.crm.records['Apostille_Services'][RECORD]['Client_Email'] = ''
        invoice = self.sent(email='', delivery='link')
        self.assertEqual((invoice.email_hash, len(invoice.phone_hash)), ('', 64))
        self.assertEqual(SquareCustomerLink.objects.get().match_hash, invoice.phone_hash)

    def test_no_contact(self):
        self.record(RECORD_2, contact='')
        invoice = self.sent(RECORD_2)
        (row,) = SquareCustomerLink.objects.all()
        self.assertEqual((row.party_key, row.zoho_contact_id), (f'rec:Apostille_Services:{RECORD_2}', ''))
        self.assertNotIn('reference_id', self.world()['customers'][invoice.square_customer_id])

    def test_picked_is_gone(self):
        one = self.customer()
        invoice = self.queued(choice=CustomerChoice(one))
        self.square.delete_customer(one)
        with self.assertRaises(Returned) as caught:
            customers.resolve(invoice, square_client('write'))
        self.assertEqual(caught.exception.code, 'customer_gone')
        self.process(invoice)
        self.assertEqual(invoice.stage, 'building')

    def test_merged_is_never_followed(self):
        one, two = self.customer(), self.customer(email='b@example.com')
        invoice = self.queued(choice=CustomerChoice(one))
        link(one)
        self.square.merge_customers(one, two)
        customers.apply_merge([one, two], 'cus_0003')
        with self.assertRaises(Returned) as caught:
            customers.resolve(invoice, square_client('write'))
        self.assertEqual(caught.exception.code, 'customer_gone')

    def test_add_a_missing_email_only(self):
        one = self.customer(email='', phone='')
        self.square.edit_customer(one, reference_id=CONTACT)
        invoice = self.sent(choice=CustomerChoice(one, add_email=True))
        profile = self.world()['customers'][one]
        self.assertEqual((profile['email_address'], profile.get('phone_number')), (EMAIL, None))
        body = next(call.json for call in self.square.calls if call.op == 'update_customer')
        self.assertEqual(body, {'version': 1, 'email_address': EMAIL})
        self.assertEqual(self.steps(invoice)['customer_update'], 'ok')
        self.assertIn('customer_completed', self.actions(invoice))

    def test_add_a_missing_phone_only(self):
        one = self.customer()
        self.sent(choice=CustomerChoice(one, add_email=True, add_phone=True))
        body = next(call.json for call in self.square.calls if call.op == 'update_customer')
        self.assertEqual(body, {'version': 0, 'phone_number': PHONE})

    def test_nothing_is_ever_overwritten(self):
        one = self.customer(phone='+13015550100')
        self.sent(choice=CustomerChoice(one, add_email=True, add_phone=True))
        self.assertNotIn('update_customer', self.ops())

    def test_only_a_value_of_zoho_is_added(self):
        self.crm.records['Apostille_Services'][RECORD] |= {'Phone_Number': '+13015550199'}
        one = self.customer()
        self.sent(choice=CustomerChoice(one, add_phone=True))
        self.assertNotIn('update_customer', self.ops())

    def test_without_the_tick(self):
        one = self.customer()
        self.sent(choice=CustomerChoice(one))
        self.assertNotIn('update_customer', self.ops())

    def test_update_conflict(self):
        one = self.customer()
        invoice = self.queued(choice=CustomerChoice(one, add_phone=True))
        self.square.fail_next('update_customer', '409:CONFLICT')
        self.process(invoice)
        self.assert_nothing_asks(invoice, 'customer_changed')
        self.assertEqual(InvoiceStep.objects.get(invoice=invoice).state, 'failed')

    def test_update_answer_lost(self):
        one = self.customer()
        invoice = self.queued(choice=CustomerChoice(one, add_phone=True))
        self.square.fail_next('update_customer', 'timeout', 'after')
        self.process(invoice)
        with self.later(seconds=20):
            self.process(invoice)
        self.assert_one_sent(invoice)
        self.assertEqual(self.ops().count('update_customer'), 1)

    def test_two_sends_of_one_new_client(self):
        """The second one was reviewed before the first one made the profile: the same profile, not a second."""
        self.square = fake.reset(search_lag_s=10 ** 6)
        first, second = self.queued(), self.queued_second()
        self.process(first)
        self.process(second)
        self.assertEqual((first.stage, second.stage), ('published', 'published'))
        self.assertEqual(first.square_customer_id, second.square_customer_id)
        self.assertEqual(self.counts()[0], 1)

    def queued_second(self):
        self.record(RECORD_2)
        return self.queued(RECORD_2)

    def shared(self, **client):
        """Two Zoho contacts with the same email or phone, both reviewed as new."""
        self.square = fake.reset(search_lag_s=10 ** 6)
        fields = {'Client_Email': client.get('email', EMAIL), 'Phone_Number': client.get('phone', PHONE)}
        self.record(**fields)
        self.record(RECORD_2, contact=OTHER_CONTACT, **fields)
        return self.queued(**client), self.queued(RECORD_2, **client)

    def check_second_party(self, first, second):
        self.process(first)
        self.process(second)
        self.assert_one_sent(first)
        self.assertEqual((second.stage, second.return_code, second.square_customer_id),
                         ('building', 'customer_changed', ''))
        self.assertEqual([row[0] for row in self.links()], [f'zc:{CONTACT}'])

    def test_two_parties_share_an_email(self):
        """Nobody has seen that the profile is used for another contact, so it binds nothing."""
        self.check_second_party(*self.shared())

    def test_two_parties_share_a_phone(self):
        self.check_second_party(*self.shared(email='', delivery='link'))

    def test_the_second_party_asks_for_its_own_profile(self):
        """After the new scan the manager has seen the profile of the other contact and wants another one."""
        first, second = self.shared()
        self.check_second_party(first, second)
        again = self.draft(RECORD_2, choice=CustomerChoice('new', checked=True))
        view = scan.load(str(again.scan_id), account=again.account, user=self.user)
        self.assertEqual([(profile.customer_id, profile.also_other_contact) for profile in view.profiles],
                         [(first.square_customer_id, True)])
        again = self.confirm(again)
        self.process(again)
        self.assertEqual((again.stage, self.counts()[0]), ('published', 2))
        self.assertNotEqual(again.square_customer_id, first.square_customer_id)
        self.assertEqual(sorted(row[0] for row in self.links()), [f'zc:{CONTACT}', f'zc:{OTHER_CONTACT}'])

    def test_a_reservation_of_another_party_is_waited_for(self):
        first, second = self.shared()
        row = link('', state='creating', origin='created', match_hash=first.email_hash, reserved_by=first)
        self.assertEqual((self.process(second), second.stage), ('later', 'sending'))
        row.state = 'gone'
        row.save()
        with self.later(seconds=30):
            self.process(second)
        self.assertEqual((second.stage, self.links()[-1][0]), ('published', f'zc:{OTHER_CONTACT}'))

    def test_two_parties_pick_one_profile(self):
        """Both were reviewed before the profile was linked to anybody: the second manager has seen no warning."""
        one = self.customer()
        self.record(RECORD_2, contact=OTHER_CONTACT)
        first, second = (self.queued(record, choice=CustomerChoice(one)) for record in (RECORD, RECORD_2))
        self.process(first)
        self.process(second)
        self.assert_one_sent(first)
        self.assertEqual((second.stage, second.return_code), ('building', 'scan_changed'))
        self.assertEqual(second.customer_choice['customer_id'], '')   # a click is needed under the warning
        self.assertEqual([row[0] for row in self.links()], [PARTY])

    def test_bound_after_the_last_check(self):
        one = self.customer()
        invoice = self.queued(choice=CustomerChoice(one, add_phone=True))
        link(one, party=f'zc:{OTHER_CONTACT}', contact=OTHER_CONTACT)
        with self.assertRaises(Returned) as caught:
            customers.resolve(invoice, square_client('write'))
        self.assertEqual((caught.exception.code, len(self.links())), ('customer_changed', 1))
        self.assertNotIn('update_customer', self.ops())

    def making(self, **client):
        """The CreateCustomer of the first client worked, and its worker died before the link was active."""
        first = self.queued(**client)
        with self.assertRaises(Killed), self.killed(op='create_customer'):
            self.process(first)
        self.record(RECORD_2, contact=OTHER_CONTACT)
        return first, next(iter(self.world()['customers']))

    def test_a_profile_that_another_send_is_making(self):
        first, one = self.making()
        with self.later(seconds=30):
            second = self.queued(RECORD_2, choice=CustomerChoice(one))   # no warning yet: A's link is not active
            self.assertEqual(self.process(second), 'later')
        self.assertEqual([row[0] for row in self.links()], [PARTY])
        with self.later(seconds=200):
            self.process(first)
            self.process(second)
        self.assert_one_sent(first)
        self.assertEqual((second.stage, second.return_code), ('building', 'customer_changed'))
        self.assertEqual(len(self.links()), 1)

    def test_a_profile_with_one_phone_that_another_send_is_making(self):
        """Nothing is written into it, and its own client finds it again."""
        self.record(Client_Email='')
        first, one = self.making(email='', delivery='link')
        self.record(RECORD_2, contact=OTHER_CONTACT, Client_Email='bob@agency.com')
        with self.later(seconds=30):
            second = self.queued(RECORD_2, email='bob@agency.com', choice=CustomerChoice(one, add_email=True))
            self.assertEqual(self.process(second), 'later')
        self.assertNotIn('email_address', self.world()['customers'][one])
        with self.later(seconds=200):
            self.process(first)
        self.assertEqual((first.stage, first.square_customer_id), ('published', one))
        with self.later(seconds=210):
            self.process(second)
        self.assertEqual((second.stage, second.return_code), ('building', 'scan_changed'))
        self.assertEqual((len(self.links()), self.writes().count('update_customer')), (1, 0))

    def test_the_profile_of_a_paused_send_stays_its_own(self):
        first, one = self.making()
        with self.later(seconds=30):
            second = self.queued(RECORD_2, choice=CustomerChoice(one))
            self.process(second)
        self.control(paused=True)
        with self.later(seconds=200):
            self.process(first)
            self.assertEqual((first.stage, first.return_code), ('building', 'paused'))
            customers.settle(SquareCustomerLink.objects.get(), square_client('read'))
        self.assertEqual(self.links(), [(PARTY, one, 'created', 'active', True)])

    def test_a_link_made_after_the_page_is_no_warning(self):
        """The profile is ours, so the fingerprint is the same: only what the page showed counts as seen."""
        first, one = self.making()
        with self.later(seconds=30):
            draft = self.draft(RECORD_2, choice=CustomerChoice(one))
        with self.later(seconds=200):
            self.process(first)
            second = self.confirm(draft)
            self.assertEqual(second.gates['parties'], [])
            self.process(second)
        self.assert_one_sent(first)
        self.assertEqual((second.stage, second.return_code), ('building', 'customer_changed'))
        self.assertEqual([row[0] for row in self.links()], [PARTY])

    def test_a_shared_profile_that_was_seen_is_used(self):
        one = self.customer()
        link(one, party=f'zc:{OTHER_CONTACT}', contact=OTHER_CONTACT, is_primary=True)
        self.assert_one_sent(self.sent(choice=CustomerChoice(one)))

    def test_a_profile_of_another_record_is_of_another_client(self):
        """Two orders without a Contact and one email: the manager sees the warning and can ask for a new one."""
        self.square = fake.reset(search_lag_s=10 ** 6)
        self.record(contact='')
        self.record(RECORD_2, contact='')
        first, second = self.queued(), self.queued(RECORD_2)
        self.process(first)
        self.process(second)
        self.assertEqual((first.stage, second.return_code), ('published', 'customer_changed'))
        again = self.draft(RECORD_2, choice=CustomerChoice('new', checked=True))
        (profile,) = scan.load(str(again.scan_id), account=again.account, user=self.user).profiles
        self.assertTrue(profile.also_other_contact and customers.may_be_another(profile))
        self.process(self.confirm(again))
        again.refresh_from_db()
        self.assertNotEqual(again.square_customer_id, first.square_customer_id)

    def test_a_contact_set_later_is_the_same_client(self):
        self.record(contact='')
        self.sent()
        self.record()
        draft = self.draft(extra='second document')
        (profile,) = scan.load(str(draft.scan_id), account=draft.account, user=self.user).profiles
        self.assertFalse(profile.also_other_contact)

    def seen(self, record_id=RECORD, *, module='Apostille_Services') -> list[bool]:
        """What a new scan says: is the profile of another contact."""
        account = sources.account_for(sources.gate(module, record_id))
        source = sources.gate(module, record_id)
        found = scan.collect(account, recipient(), source, square_client('read'), exclude=None)
        return [profile['also_other_contact'] for profile in found['profiles']]

    def test_a_contact_set_later_is_the_same_client_on_the_next_orders(self):
        self.record(contact='')
        first = self.sent()
        self.record(RECORD_2)
        self.assertEqual(self.seen(RECORD_2), [True])   # the first record has no Contact yet
        self.record()
        sources.account_for(sources.gate('Apostille_Services', RECORD))
        self.assertEqual((self.seen(RECORD_2), first.party_key), ([False], f'rec:Apostille_Services:{RECORD}'))
        self.sent(RECORD_2, choice=CustomerChoice(first.square_customer_id))
        self.record(RECORD_3)
        self.assertEqual(self.seen(RECORD_3), [False])
        self.record(RECORD_3, contact=OTHER_CONTACT)
        self.assertEqual(self.seen(RECORD_3), [True])

    def test_the_profile_of_the_own_quote(self):
        self.crm.add('Get_A_Quote_Leads', id=QUOTE, Client_Name='ZZ TEST Jane Doe', Client_Email=EMAIL,
                     Client_Phone=PHONE)
        self.sent(QUOTE, module='Get_A_Quote_Leads')
        self.record(Quote_Request={'id': QUOTE, 'name': 'Q'})
        self.assertEqual(self.seen(), [False])
        OrderAccount.objects.filter(record_id=QUOTE).update(zoho_contact_id=OTHER_CONTACT)   # of another Contact now
        self.assertEqual(self.seen(), [True])

    def test_made_by_a_reservation_older_than_the_scan(self):
        """The profile is made while the second send waits: what counts is when it was made, not reserved."""
        self.square = fake.reset(search_lag_s=10 ** 6)
        first = self.queued()
        self.square.fail_next('create_customer', '503:SERVICE_UNAVAILABLE')
        self.assertEqual(self.process(first), 'later')
        self.record(RECORD_2)
        with self.later(minutes=11):
            second = self.queued(RECORD_2)
            self.assertEqual(self.process(second), 'later')
        with self.later(minutes=12):
            self.process(first)
        with self.later(minutes=13):
            self.process(second)
        self.assertEqual((first.stage, second.stage), ('published', 'published'))
        self.assertEqual((second.square_customer_id, self.counts()[0], len(self.links())),
                         (first.square_customer_id, 1, 1))

    def test_an_older_one_is_not_taken_silently(self):
        """Made before the scan: the manager saw it and asked for a new one."""
        first = self.sent()
        SquareCustomerLink.objects.update(created_at='2026-01-01T00:00:00Z')
        self.record(RECORD_2)
        second = self.sent(RECORD_2, choice=CustomerChoice('new', checked=True))
        self.assertNotEqual(first.square_customer_id, second.square_customer_id)

    def test_permanent_error_frees_the_reservation(self):
        invoice = self.queued()
        self.square.fail_next('create_customer', '400:INVALID_EMAIL_ADDRESS')
        self.process(invoice)
        self.assert_nothing_asks(invoice, 'square:INVALID_EMAIL_ADDRESS')
        self.assertEqual([row[3] for row in self.links()], ['gone'])

    def test_profile_was_linked_meanwhile(self):
        """Another send matched the new profile first: one link, and the send goes on."""
        invoice = self.queued()
        real = self.square.request

        def request(op, *args, **options):
            answer = real(op, *args, **options)
            if op == 'create_customer':
                link(answer['customer']['id'], is_primary=True)
            return answer

        with patch.object(self.square, 'request', request):
            self.process(invoice)
        self.assert_one_sent(invoice)
        self.assertEqual(sorted(row[3] for row in self.links()), ['active', 'gone'])

    @override_settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=EMAIL)
    def test_a_profile_we_made_may_be_used_in_test_only(self):
        one = self.customer(name='Jane')
        link(one, origin='created')
        self.assert_one_sent(self.sent(choice=CustomerChoice(one)))


class MergeTests(EngineCase):
    def merged(self):
        one, two = self.customer(), self.customer(email='b@example.com')
        link(one, is_primary=True)
        link(two, party='zc:2', contact='2', is_primary=True)
        link(two, party=PARTY)
        new = self.square.merge_customers(one, two)
        return one, two, new

    def check(self, one, two, new):
        rows = {(row.party_key, row.square_customer_id): row for row in SquareCustomerLink.objects.all()}
        for customer_id in (one, two):
            for row in rows.values():
                if row.square_customer_id == customer_id:
                    self.assertEqual((row.state, row.merged_into), ('gone', new))
        for party in (PARTY, 'zc:2'):
            row = rows[(party, new)]
            self.assertEqual((row.state, row.origin, row.is_primary), ('active', 'merged', True))
        self.assertEqual(len(rows), 5)

    def test_both_orders_and_replay(self):
        for order in ('sent', 'reversed', 'random'):
            with self.scratch(), self.subTest(order), override_settings(
                    SQUARE_WEBHOOK_URL='https://x.test/api/square/webhook/', SQUARE_WEBHOOK_SIGNATURE_KEY='k'):
                self.square.emit()
                one, two, new = self.merged()
                requests = self.square.emit(order=order, duplicate=True)
                self.deliver(requests)
                self.check(one, two, new)
                customers.apply_merge([one, two], new)
                self.check(one, two, new)

    def test_contact_gets_the_new_id(self):
        one, two, new = self.merged()
        customers.apply_merge([one, two], new)
        account = sources.contact_account(CONTACT)
        fields = zoho_sync.desired_fields(account, status.rollup([]))
        self.assertEqual(fields['Square_Customer_ID'], new)

    def test_odd_input(self):
        one = link('cus_1')
        for from_ids, to_id in (([], 'x'), (['cus_1'], ''), (['cus_1'], 'cus_1'), ([''], 'x')):
            customers.apply_merge(from_ids, to_id)
        one.refresh_from_db()
        self.assertEqual((one.state, one.merged_into), ('active', ''))

    def test_deleted_without_a_merge(self):
        row = link('cus_1', is_primary=True)
        customers.mark_deleted('cus_1')
        row.refresh_from_db()
        self.assertEqual((row.state, row.merged_into), ('gone', ''))

    def test_deleted_never_over_a_merge(self):
        row = link('cus_1')
        customers.apply_merge(['cus_1'], 'cus_2')
        customers.mark_deleted('cus_1')
        row.refresh_from_db()
        self.assertEqual(row.merged_into, 'cus_2')

    def test_unlinked_profiles_make_no_links(self):
        customers.apply_merge(['cus_1', 'cus_2'], 'cus_3')
        self.assertEqual(SquareCustomerLink.objects.count(), 0)


class SettleTests(EngineCase):
    def test_only_its_own_profile(self):
        """An old profile with the same email was not made by our call."""
        old = self.customer()
        with self.square._world() as state:
            state['customers'][old]['created_at'] = '2026-01-01T00:00:00.000Z'
        row = link('', state='creating', origin='created', match_hash=recipient().email_hash, body_sha256='x',
                   reserved_by=make_invoice())
        cache.clear()
        self.assertIsNone(customers.settle(row, square_client('read')))
        self.assertEqual(row.state, 'gone')

    def test_nothing_was_sent(self):
        row = link('', state='creating', origin='created', match_hash=recipient().email_hash)
        self.assertIsNone(customers.settle(row, square_client('read')))
        self.assertEqual((row.state, self.ops()), ('gone', []))

    def test_pending_profile_is_not_news(self):
        """A profile that another send is making is not a difference of the scan."""
        self.assertEqual(customers.being_created([], ''), set())
        one = self.customer(reference_id=CONTACT)
        link('', state='creating', origin='created', match_hash=recipient().email_hash)
        profiles = square_client('read').search_customers(email=EMAIL)
        self.assertEqual(customers.being_created(profiles, recipient().email_hash), {one})
        self.assertEqual(customers.being_created(profiles, 'x' * 64), set())

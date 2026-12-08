"""Decisions, Square customer, Review and the send (DESIGN §1.4, §1.6)."""

from django.core.cache import cache
from django.utils import timezone

from billing import flags, scan, sync
from billing.models import Invoice, InvoiceAction, InvoiceDecision, SquareCustomerLink
from billing.tests.panel_support import CONTACT, EMAIL, RECORD, PanelCase, form_of
from quotes.models import GAQL_MODULE

QUOTE = '6686316000033719001'


class CommonPathTests(PanelCase):
    def test_panel_common_path(self):
        """Open, choose the plan, Review, Send: two POSTs; nothing else is needed."""
        page = self.open()
        data = form_of(page) | {'plan': ['deposit']}
        review = self.post('review', data)
        self.assertEqual(len(review.redirect_chain), 1)
        self.assert_says(review, 'Send $97.50 deposit invoice')
        done = self.post('send', form_of(review, 'send'))
        done = self.client.get(done.redirect_chain[-1][0])   # the job ran after the commit
        invoice = Invoice.objects.get()
        self.assertEqual((invoice.stage, invoice.square_status, invoice.delivery), ('published', 'UNPAID', 'email'))
        self.assert_says(done, f'Sent by Square to {EMAIL}. Invoice #{invoice.invoice_number}.')
        self.assertNotContains(done, 'delivered')
        self.assertEqual(invoice.confirmed_by['login'], 'AB')


class ReviewTests(PanelCase):
    def test_panel_review(self):
        page = self.review(name='Jane Payer', plan='deposit')
        for text in ('Apostille Service', 'Jane Payer', EMAIL, '(202) 555-0123', 'Apostille Jane', 'Washington DC',
                     'New profile', 'DC apostille', '$195.00', 'Deposit now', '$97.50', 'Balance',
                     'Square emails the client. This cannot be undone.',
                      'A manager can cancel an unpaid invoice later.'):
            self.assert_says(page, text)
        self.assertEqual(form_of(page, 'send')['delivery'], ['email'])
        self.assert_safe(page)
        self.assertEqual(self.square.store.load()['invoices'], {})

    def test_manager_text(self):
        self.login('manager')
        self.assert_says(self.review(), 'You can cancel an unpaid invoice later.')

    def test_link_is_preselected_from_gmail(self):
        page = self.review(query={'from': 'gmail'})
        self.assertEqual(form_of(page, 'send')['delivery'], ['link'])
        self.assert_says(page, 'Square sends nothing. You send the link yourself.')

    def test_no_email(self):
        self.record(Client_Email='')
        page = self.review()
        self.assertEqual(form_of(page, 'send')['delivery'], ['link'])
        self.assert_says(page, 'There is no email on this invoice.')

    def test_edit_goes_back(self):
        page = self.review(line_note='kept')
        back = self.post('edit', form_of(page, 'back'))
        self.assertEqual(form_of(back)['line_note'], ['kept'])

    def test_existing_profile(self):
        self.square.make_customer(given_name='Jane', family_name='Square', email_address=EMAIL)
        page = self.review()
        self.assert_says(page, f'<dd>Jane Square, {EMAIL}<small>Square will print this name and email')
        self.assert_says(page, '…s_0001')

    def test_same_total_is_named(self):
        self.hand_made(cents=19500)
        row = Invoice.objects.filter(source='square_manual')
        self.open()
        page = self.review(**{f'decide_{row.get().public_id}': 'not'})
        self.assert_says(page, 'Same total as this invoice:')
        self.assert_says(page, 'Not for this order')

    def test_dry_run_button(self):
        with self.settings(INVOICES_MODE='dry_run'):
            page = self.review()
            self.assert_says(page, 'Run the dry run (nothing is sent)')
            self.assertNotContains(page, 'This cannot be undone')

    def test_paused_blocks_the_button(self):
        page = self.review()
        self.pause()
        self.assert_says(self.client.get(page.request['PATH_INFO'] + '?' + page.request['QUERY_STRING']),
                         'id="go" disabled')

    def pause(self):
        control = flags.control()
        control.paused, control.reason, control.changed_by = True, 'price check', self.user
        control.save()

    def test_old_scan_is_made_again(self):
        page = self.review()
        seen = str(Invoice.objects.get().scan_id)
        self.age(seen)
        answer = self.send(page)
        self.assert_says(answer, 'Send $195.00 invoice')
        draft = Invoice.objects.get()
        self.assertEqual(draft.stage, 'building')
        self.assertNotEqual(str(draft.scan_id), seen)
        self.send(answer)
        self.assertEqual(Invoice.objects.get().stage, 'published')

    def test_old_scan_that_changed(self):
        page = self.review()
        self.hand_made()
        self.age(str(Invoice.objects.get().scan_id))
        answer = self.send(page)
        self.assert_says(answer, 'New in Square: #')
        self.assert_says(answer, 'Please decide')
        self.assertEqual(Invoice.objects.get(source='dcmn').stage, 'building')

    def age(self, scan_id: str):
        key = scan.CACHE_KEY.format(scan_id=scan_id)
        cache.set(key, {**cache.get(key), 'started_at': timezone.now().timestamp() - 700})

    def test_send_after_a_change_shows_the_list_of_now(self):
        """The client paid between Review and Send: a new scan, not the list of before, and no loop."""
        first = self.sent()
        page = self.review(extra='on', extra_reason='second document')
        self.square.pay(first.square_invoice_id)
        sync.sync_invoice(first.square_invoice_id, reason='test')
        answer = self.send(page)
        self.assert_says(answer, 'Something changed in Square since your review.', 409)
        self.assert_says(answer, 'Paid in Full')
        self.assertNotContains(answer, 'An invoice is already open', status_code=409)
        self.send(self.post('review', form_of(answer)), delivery='link')
        self.assertEqual(Invoice.objects.filter(stage='published').count(), 2)

    def test_double_click(self):
        page = self.review()
        first, second = self.send(page), self.send(page)
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(first.redirect_chain, second.redirect_chain)
        self.assertEqual(len(self.square.store.load()['invoices']), 1)

    def test_send_without_a_review(self):
        page = self.review()
        self.post('rescan', self.fill())
        answer = self.send(page)
        self.assert_says(answer, 'This draft was changed in another window.', 409)
        self.assertEqual(self.square.store.load()['invoices'], {})

    def test_changed_email_looks_again(self):
        page = self.review(email='other@example.com')
        self.assert_says(page, 'The email or phone changed, so we looked in Square again.', 400)
        self.assert_says(self.post('review', form_of(page)), 'Send $195.00 invoice')


class DecisionTests(PanelCase):
    def setUp(self):
        super().setUp()
        self.hand_made()
        self.open()
        self.row = Invoice.objects.get(source='square_manual')

    def test_not_for_this_order_is_remembered(self):
        self.assert_says(self.review(**{f'decide_{self.row.public_id}': 'not'}), 'Not for this order')
        self.assertEqual(InvoiceDecision.objects.get().decision, 'not')
        page = self.post('start_over', form_of(self.open()))
        self.assertNotContains(page, 'Please decide')

    def test_for_this_order_attaches_and_asks_the_extra(self):
        page = self.review(**{f'decide_{self.row.public_id}': 'same'})
        self.assert_says(page, 'Confirm that this is an extra charge.', 400)
        self.row.refresh_from_db()
        self.assertEqual(self.row.account, self.account())
        page = self.review(extra='on', extra_reason='second document')
        self.assert_says(page, 'second document')
        self.send(page)
        sent = Invoice.objects.get(source='dcmn')
        self.assertEqual((sent.stage, sent.is_extra, sent.extra_reason), ('published', True, 'second document'))
        self.assertEqual(sent.extra_confirmed_against, [str(self.row.public_id)])

    def test_extra_in_one_go(self):
        page = self.review(extra='on', extra_reason='second document', **{f'decide_{self.row.public_id}': 'same'})
        self.assert_says(page, 'Send $195.00 invoice')

    def test_short_reason(self):
        page = self.review(extra='on', extra_reason='x', **{f'decide_{self.row.public_id}': 'same'})
        self.assert_says(page, 'Write why this is an extra charge (3 to 200 characters).', 400)

    def test_detach(self):
        self.review(**{f'decide_{self.row.public_id}': 'same'})
        page = self.open()
        self.assert_says(page, 'Not for this order')
        self.post('', self.fill(page, line_note='kept') | {'detach': [str(self.row.public_id)]})
        self.row.refresh_from_db()
        self.assertIsNone(self.row.account)
        self.assertEqual(form_of(self.open())['line_note'], ['kept'])
        self.assertTrue(InvoiceAction.objects.filter(kind='detached').exists())

    def test_detach_of_another_person_needs_a_manager(self):
        self.review(**{f'decide_{self.row.public_id}': 'same'})
        InvoiceDecision.objects.update(by=self.login('agent', username='CD'))
        self.client.force_login(self.user)
        page = self.post('detach', {'invoice': str(self.row.public_id)})
        self.assert_says(page, 'This invoice can not be taken off this record.', 409)
        self.login('manager')
        self.post('detach', {'invoice': str(self.row.public_id)})
        self.row.refresh_from_db()
        self.assertIsNone(self.row.account)

    def test_detach_is_only_for_today(self):
        self.review(**{f'decide_{self.row.public_id}': 'same'})
        InvoiceDecision.objects.update(at=timezone.now() - timezone.timedelta(days=2))
        self.assert_says(self.post('detach', {'invoice': str(self.row.public_id)}), 'can not be taken off', 409)


class CustomerTests(PanelCase):
    def two(self) -> list[str]:
        return [self.square.make_customer(given_name=name, email_address=EMAIL) for name in ('Jane', 'Janet')]

    def test_the_picked_profile_is_used(self):
        _, second = self.two()
        self.send(self.review(customer=second))
        self.assertEqual(Invoice.objects.get().square_customer_id, second)
        self.assertTrue(InvoiceAction.objects.filter(kind='customer_picked').exists())

    def test_new_profile_needs_the_tick(self):
        self.two()
        self.assert_says(self.review(customer='new'),
                         'Tick &quot;I checked the list&quot; to create a new profile.', 400)
        self.send(self.review(customer='new', checked='on'))
        self.assertEqual(len(self.square.store.load()['customers']), 3)

    def test_a_profile_outside_the_scan_is_refused(self):
        self.two()
        stranger = self.square.make_customer(given_name='Other', email_address='other@example.com')
        self.assert_says(self.review(customer=stranger), 'Choose the Square customer.', 400)

    def known_by_phone(self) -> str:
        return self.square.make_customer(given_name='Jane', email_address='office@example.com',
                                         phone_number='+12025550123')

    def test_profile_with_another_email(self):
        customer = self.known_by_phone()
        self.assert_says(self.review(customer=customer), 'Choose where Square sends the invoice.', 400)
        page = self.review(customer=customer, mail='link')
        self.assert_says(page, 'Square would email office@example.com.')
        self.assertEqual(form_of(page, 'send')['delivery'], ['link'])

    def test_send_to_the_email_of_the_profile(self):
        page = self.review(customer=self.known_by_phone(), mail='profile')
        self.assert_says(page, 'we looked in Square again', 400)
        page = self.post('review', form_of(page))
        self.send(page)
        self.assertEqual(Invoice.objects.get().recipient_email, 'office@example.com')

    def test_missing_email_is_added(self):
        customer = self.square.make_customer(given_name='Jane', phone_number='+12025550123')
        page = self.open()
        self.assert_says(page, 'Add this email to the Square profile')
        self.send(self.review(page, customer=customer))
        self.assertEqual(self.square.store.load()['customers'][customer]['email_address'], EMAIL)

    def test_not_added_when_it_is_not_the_zoho_value(self):
        customer = self.square.make_customer(given_name='Jane', phone_number='+12025550123')
        page = self.review(customer=customer, email='typo@example.com')
        page = self.post('review', form_of(page) | {'customer': [customer]})
        self.assert_says(page, 'The Square profile has no email.')
        self.send(page)
        self.assertNotIn('email_address', self.square.store.load()['customers'][customer])

    def test_the_only_profile_is_another_person(self):
        """An office phone: Jane is never forced on the profile of Bob."""
        bob = self.square.make_customer(given_name='Bob', family_name='Agency', email_address='bob@agency.com',
                                        phone_number='+12025550123')
        page = self.open()
        self.assert_says(page, 'Bob Agency')
        self.assert_says(page, 'None of these, create a new profile')
        self.assertNotIn('customer', form_of(page))   # no default
        self.assert_says(self.review(), 'Choose the Square customer.', 400)
        self.assert_says(self.review(customer='new'), 'Tick &quot;I checked the list&quot;', 400)
        self.send(self.review(customer='new', checked='on'), delivery='email')
        invoice = Invoice.objects.get()
        self.assertEqual((invoice.stage, invoice.delivery), ('published', 'email'))
        self.assertNotEqual(invoice.square_customer_id, bob)
        self.assertEqual(SquareCustomerLink.objects.get().square_customer_id, invoice.square_customer_id)

    def test_the_other_person_binds_nothing(self):
        bob = self.square.make_customer(given_name='Bob', email_address='bob@agency.com', phone_number='+12025550123')
        self.send(self.review(customer=bob, mail='link'))
        self.assertEqual(Invoice.objects.get().square_customer_id, bob)
        self.assertFalse(SquareCustomerLink.objects.exists())

    def test_a_shared_profile_is_not_forced(self):
        first = self.sent()
        other = '6686316000033717002'
        self.record(record_id=other, Client_Contact={'id': '6686316000000900005', 'name': 'Other'})
        page = self.open(record_id=other)
        self.assertNotIn('customer', form_of(page))
        self.send(self.review(page, query={'record_id': other}, customer='new', checked='on'),
                  query={'record_id': other})
        second = Invoice.objects.get(account__record_id=other)
        self.assertEqual(second.stage, 'published')
        self.assertNotEqual(second.square_customer_id, first.square_customer_id)

    def test_the_exact_profile_is_not_made_twice(self):
        self.square.make_customer(given_name='Jane', email_address=EMAIL)
        self.assertNotContains(self.open(), 'create a new profile')
        self.assert_says(self.review(customer='new', checked='on'), 'Choose the Square customer.', 400)

    def test_test_only_and_a_real_profile(self):
        """The $1 check with the owner's own email: it has a profile that test only may not use."""
        self.record(Client_Name='ZZ TEST Jane')
        owner = self.square.make_customer(given_name='Aziz', family_name='Owner', email_address=EMAIL)
        with self.settings(INVOICES_TEST_ONLY='on', INVOICES_TEST_EMAILS=EMAIL):
            self.assert_says(self.review(customer=owner), 'this Square profile is not a test profile', 400)
            page = self.review(customer='new', checked='on')
            self.send(page, delivery='email')
        invoice = Invoice.objects.get()
        self.assertEqual((invoice.stage, invoice.delivery), ('published', 'email'))
        self.assertNotEqual(invoice.square_customer_id, owner)

    def test_a_forwarder_default_ticks(self):
        """Zoho has no email; the profile of the typed email gets nothing from us and is bound to nobody."""
        self.record(Client_Email='')
        boss = self.square.make_customer(given_name='Boss', email_address='boss@example.com')
        page = self.post('review', self.fill(email='boss@example.com'))   # looks again
        self.assertNotIn('data-proof="1"', page.content.decode())
        page = self.post('review', form_of(page))
        self.assertFalse(Invoice.objects.get().customer_choice['add_phone'])
        self.send(page, delivery='email')
        self.assertEqual(Invoice.objects.get().square_customer_id, boss)
        self.assertNotIn('phone_number', self.square.store.load()['customers'][boss])
        self.assertFalse(SquareCustomerLink.objects.exists())

    def test_an_email_is_not_added_to_a_profile_without_proof(self):
        """Email delivery is closed on Review already: the profile has none and gets none."""
        self.record(Phone_Number='')
        other = self.square.make_customer(given_name='Boss', phone_number='+13015550199')
        page = self.post('review', self.fill(phone='(301) 555-0199'))
        page = self.post('review', form_of(page) | {'customer': [other], 'add_email': ['on']})
        self.assert_says(page, 'The Square profile has no email.')
        self.send(page)
        self.assertEqual(Invoice.objects.get().square_customer_id, other)
        self.assertNotIn('email_address', self.square.store.load()['customers'][other])

    def test_a_profile_bound_since_the_page_was_opened(self):
        """The page of the second client is older than the link of the first: the warning comes before the send."""
        self.square.make_customer(given_name='Jane', email_address=EMAIL)
        query = {'record_id': '6686316000033717002'}
        self.record(Client_Contact={'id': '6686316000000900005', 'name': 'Mary'}, **query)
        page = self.open(**query)
        self.assertEqual(form_of(page)['customer'], ['cus_0001'])
        self.sent()
        answer = self.send(self.review(page, query=query), query=query)
        self.assert_says(answer, 'This Square profile is also used for another contact.', 409)
        self.assertNotIn('customer', form_of(answer))   # a click is needed
        self.assertEqual(Invoice.objects.filter(stage='published').count(), 1)
        self.assertEqual(SquareCustomerLink.objects.get().zoho_contact_id, CONTACT)

    def test_shared_profile_is_named(self):
        self.sent()
        other = '6686316000033717002'
        self.record(record_id=other, Client_Contact={'id': '6686316000000900005', 'name': 'Other'})
        self.assert_says(self.open(record_id=other), 'This Square profile is also used for another contact.')


class ContactFlowTests(PanelCase):
    def test_contact_then_order(self):
        """An invoice on the Contact must be decided on when its order is billed."""
        self.contact()
        query = {'module': 'Contacts', 'record_id': CONTACT}
        page = self.review(self.open(**query), query=query, title='Apostille Service', line_item='dc', line_name='',
                           line_quantity='1', line_unit='', line_note='')
        self.send(page, query=query)
        invoice = Invoice.objects.get()
        self.assertEqual((invoice.stage, invoice.account.kind), ('published', 'contact'))
        page = self.open()
        self.assert_says(page, 'Please decide')
        page = self.review(page, **{f'decide_{invoice.public_id}': 'same'})
        self.assert_says(page, 'Confirm that this is an extra charge.', 400)
        invoice.refresh_from_db()
        self.assertEqual(invoice.account.record_id, RECORD)

class ZohoChangedTests(PanelCase):
    """The client of the Zoho record was corrected after the draft was made."""

    def correct(self):
        self.crm.records['Apostille_Services'][RECORD] |= {'Client_Email': 'new@example.com',
                                                           'Phone_Number': '(301) 555-0199'}

    def test_a_saved_draft(self):
        self.review()
        self.assertNotContains(self.open(), 'Zoho now has')
        self.correct()
        page = self.open()
        self.assertEqual(form_of(page)['email'], [EMAIL])   # the draft is as it was saved
        for text in ('Zoho now has new@example.com', 'data-use="email" data-value="new@example.com"',
                     'Zoho now has (301) 555-0199'):
            self.assert_says(page, text)
        page = self.post('review', form_of(page))
        self.assert_says(page, 'Zoho now has new@example.com', 200)

    def test_the_new_value_is_used(self):
        self.review()
        self.correct()
        page = self.post('review', form_of(self.open()) | {'email': ['new@example.com'], 'phone': ['(301) 555-0199']})
        page = self.post('review', form_of(page))
        self.assertNotContains(page, 'Zoho now has')
        self.send(page, delivery='email')
        self.assertEqual(Invoice.objects.get().recipient_email, 'new@example.com')

    def test_a_page_that_was_open_when_zoho_changed(self):
        data = self.fill()
        self.correct()
        self.assert_says(self.post('review', data), 'Zoho now has new@example.com', 200)

    def test_a_review_that_was_open_when_zoho_changed(self):
        page = self.review()
        self.correct()
        answer = self.send(page, delivery='email')
        self.assert_says(answer, 'Zoho now has new@example.com', 200)
        self.assertEqual(Invoice.objects.get().stage, 'building')
        self.send(answer, delivery='email')   # seen, and the manager wants the old one
        self.assertEqual(Invoice.objects.get().recipient_email, EMAIL)

    def test_a_draft_that_came_back(self):
        page = self.review()
        self.square.fail_next('create_order', '400:BAD_REQUEST')
        self.send(page)
        self.assertEqual(Invoice.objects.get().stage, 'building')
        self.correct()
        self.assert_says(self.open(), 'Zoho now has new@example.com')

    def test_a_corrected_invoice(self):
        self.login('manager')
        invoice = self.sent()
        self.correct()
        page = self.post('cancel', {'invoice': invoice.public_id})
        page = self.post('cancel', form_of(page, 'cancel') | {'reason': ['wrong email'], 'then': ['corrected']})
        self.assert_says(page, 'Zoho now has new@example.com')

    def test_a_typed_email_alone_says_nothing(self):
        page = self.review(email='other@example.com')
        self.assertNotContains(self.post('review', form_of(page)), 'Zoho now has')

    def test_no_email_any_more(self):
        self.review()
        self.crm.records['Apostille_Services'][RECORD]['Client_Email'] = ''
        page = self.open()
        self.assert_says(page, 'Zoho now has no email')
        self.assertNotContains(page, 'data-use="email"')


class WordsTests(PanelCase):
    def test_what_is_billed(self):
        self.contact()
        self.record(GAQL_MODULE, QUOTE, Name='Quote Jane', Client_Name='Jane Doe', Client_Email=EMAIL)
        for query, word in (({}, 'Order'), ({'module': 'Contacts', 'record_id': CONTACT}, 'Without an order'),
                            ({'module': GAQL_MODULE, 'record_id': QUOTE}, 'Quote')):
            page = self.review(self.open(**query), query=query, title='Apostille Service', line_item='dc', line_name='',
                               line_quantity='1', line_unit='', line_note='')
            self.assert_says(page, f'<dt>{word}</dt>', 200)

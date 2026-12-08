"""Opening the panel (DESIGN §1.1 to §1.4, §1.12): login, record, drafts, scan, headers."""

import time
from unittest.mock import patch

from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing import scan
from billing.models import Invoice, InvoiceAction, OrderAccount
from billing.panel.context import panel_url
from billing.panel.roles import role_of
from billing.security import AUTH_AT
from billing.tests.panel_support import CONTACT, EMAIL, LOOKUP, MODULE, RECORD, PanelCase, form_of
from billing.tests.support import make_invoice, make_user
from crm import zoho
from crm.testing import FakeResponse
from quotes.models import GAQL_MODULE

RECORDS = {
    'Deals': {'Deal_Name': 'FBI Jane', 'Name1': 'Jane Doe', 'Email_1': EMAIL, 'Client_Contact': LOOKUP},
    'Apostille_Services': {'Name': 'Apostille Jane', 'Client_Name': 'Jane Doe', 'Client_Email': EMAIL},
    'Embassy_Legalization': {'Name': 'Embassy Jane', 'Client_Name': 'Jane Doe', 'Email': EMAIL},
    'Translation_Services': {'Name': 'Translation Jane', 'Client_Name1': 'Jane Doe', 'Email': EMAIL},
    'FINGERPRINT_SERVICES': {'Name': 'Fingerprints Jane', 'Client_Name': LOOKUP, 'Email': EMAIL},
    'Notary_Services': {'Name': 'Notary Jane', 'Client_Name': LOOKUP, 'Client_Email': EMAIL},
    'I_9_Verification': {'Name': 'I-9 Jane', 'Client_Name': 'Jane Doe', 'Client_Email': EMAIL},
    'Triple_Seal_Apostilles': {'Name': 'Triple Jane', 'Client_Name': 'Jane Doe', 'Client_Email': EMAIL},
    GAQL_MODULE: {'Name': 'Quote Jane', 'Client_Name': 'Jane Doe', 'Client_Email': EMAIL},
    'Contacts': {'Full_Name': 'Jane Doe', 'Email': EMAIL},
}


class OpenTests(PanelCase):
    def test_panel_open(self):
        """Every module opens with the name and the email of its record."""
        for number, (module, fields) in enumerate(RECORDS.items(), start=1):
            with self.subTest(module):
                record_id = f'668631600003371800{number}'
                self.record(module, record_id, **fields)
                page = self.open(module=module, record_id=record_id)
                data = form_of(page)
                self.assertEqual((page.status_code, data['name'], data['email']), (200, ['Jane Doe'], [EMAIL]))
                self.assert_safe(page)

    def test_header_and_steps(self):
        page = self.open()
        for text in ('Jane Doe', EMAIL, '(202) 555-0123', 'Apostille Jane', 'aria-current="step">Invoice', 'DEMO'):
            self.assert_says(page, text)
        self.assertNotContains(page, 'TEST ONLY')

    def test_prefilled_from_the_record(self):
        self.record(Number_of_copies='3')
        data = form_of(self.open())
        self.assertEqual((data['title'], data['line_item'], data['line_quantity']),
                         (['Apostille Service'], ['dc'], ['3']))
        self.assertNotIn('plan', data)   # always a choice

    def test_nothing_is_stored_by_opening(self):
        self.open()
        self.assertFalse(Invoice.objects.exists())
        self.assertEqual(self.zoho_writes(), [])
        opened = InvoiceAction.objects.get(kind='panel_opened')
        self.assertEqual(opened.actor, {'kind': 'staff', 'staff_user_id': self.user.pk})

    def test_no_row_ids_in_the_page(self):
        self.sent()
        page = self.review(extra='on', extra_reason='second document')
        invoice = Invoice.objects.get(stage='building')
        for name, values in (form_of(page, 'send') | form_of(self.open())).items():
            self.assertNotIn(str(invoice.pk), values, name)
        self.assertEqual(form_of(page, 'send')['draft'], [str(invoice.public_id)])

    def test_html_in_names_is_text(self):
        self.record(Client_Name='<script>alert(1)</script>', Name='"><img src=x onerror=1>')
        page = self.open()
        self.assertNotContains(page, '<script>alert(1)')
        self.assertNotContains(page, '<img src=x')
        self.assert_says(page, '&lt;script&gt;alert(1)&lt;/script&gt;')

    def test_panel_url(self):
        url = panel_url('Deals', RECORD, origin='gmail')
        self.assertTrue(url.endswith(f'/billing/panel/?module=Deals&id={RECORD}&from=gmail'), url)


class LoginTests(PanelCase):
    def test_sign_in_comes_back_to_the_record(self):
        page = Client().get(self.url())
        self.assert_says(page, 'Sign in with your own DCMN login.', 403)
        self.assert_says(page, f'{reverse("admin:login")}?next=%2Fbilling%2Fpanel%2F%3Fmodule%3DApostille_Services')
        self.assert_safe(page)

    def test_roles(self):
        self.assertEqual([role_of(make_user(role)) for role in ('agent', 'manager', 'owner', None)],
                         ['agent', 'manager', 'owner', None])
        self.assertEqual(role_of(make_user(None, is_superuser=True)), 'owner')
        self.assertIsNone(role_of(make_user('manager', is_staff=False)))
        self.assertIsNone(role_of(make_user('manager', is_active=False)))

    def test_group_needed_on_every_route(self):
        self.login(None)
        for name in ('billing_panel', 'billing_panel_state', 'billing_panel_unlinked'):
            self.assert_says(self.client.get(self.url(name=name)), 'may not use the invoice panel', 403)

    def test_csrf_needed(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post(self.url(), {'op': 'review'}).status_code, 403)

    def test_csrf_holds_for_a_browser(self):
        """A page with `no-referrer` makes the browser post `Origin: null`, which Django refuses."""
        page = self.open()
        self.assertEqual(page['Referrer-Policy'], 'same-origin')
        self.assertContains(page, '<meta name="referrer" content="same-origin">')
        self.assertNotContains(page, 'content="no-referrer"')

    def test_old_login_keeps_the_draft(self):
        page = self.review()
        session = self.client.session
        session[AUTH_AT] = int(time.time()) - 13 * 3600
        session.save()
        self.assert_says(self.send(page), 'Please sign in again to send. Your draft is saved.', 403)
        self.assertEqual(Invoice.objects.get().stage, 'building')
        self.assertEqual(self.open().status_code, 200)   # reading goes on


class DraftTests(PanelCase):
    def test_own_draft_opens_again(self):
        self.review(line_note='two originals')
        draft = Invoice.objects.get()
        page = self.open()
        self.assert_says(page, 'You started this at')
        self.assertEqual(form_of(page)['line_note'], ['two originals'])
        self.assertEqual(form_of(page)['draft'], [str(draft.public_id)])

    def test_the_time_of_a_draft_has_its_day(self):
        self.review()
        for created, text in (('2026-12-01T22:00:00Z', 'You started this at Dec 1, 17:00 ET.'),
                              (timezone.now().isoformat(), ' ET.')):
            Invoice.objects.update(created_at=created)
            self.assert_says(self.open(), text)
        self.login('agent', username='CD')
        Invoice.objects.update(created_at='2026-12-01T22:00:00Z')
        self.assert_says(self.open(), 'AB also has a draft open (Dec 1, 17:00 ET).')

    def test_another_draft_is_named(self):
        self.review()
        self.login('agent', username='CD')
        page = self.open()
        self.assert_says(page, 'AB also has a draft open')
        self.assertEqual(form_of(page)['draft'], [''])
        self.review(page)
        self.assertEqual(Invoice.objects.filter(stage='building').count(), 2)

    def test_start_over(self):
        self.review(line_note='x')
        page = self.post('start_over', form_of(self.open()))
        self.assertEqual(Invoice.objects.get().stage, 'discarded')
        self.assertEqual(form_of(page)['line_note'], [''])
        self.assertTrue(InvoiceAction.objects.filter(kind='discarded').exists())

    def test_returned_draft_says_why(self):
        self.review()
        Invoice.objects.update(return_code='scan_changed')
        self.assert_says(self.open(), 'Nothing was sent. A new or changed invoice was found for this client.')

    def test_in_flight_opens_the_result(self):
        self.open()
        make_invoice(self.account(), stage='sending', owner=make_user('agent', username='CD'),
                     confirmed_by={'login': 'CD', 'staff_user_id': 0})
        self.assert_says(self.open(), 'CD is sending this now (INV-')


class ScanTests(PanelCase):
    def test_nothing_found(self):
        page = self.open()
        self.assert_says(page, 'No open or recent invoices for this client.')
        self.assert_says(page, 'Not in Square yet. A customer profile will be created when you send.')

    def test_poll_while_running(self):
        with patch('billing.tasks.scan.scan_client.delay'):
            page = self.open()
        self.assert_says(page, 'Looking in Square…')
        scan_id = form_of(page)['scan'][0]
        poll = self.client.get(self.url(name='billing_panel_state', scan=scan_id))
        self.assertEqual((poll['X-Scan-State'], poll.content), ('running', b''))
        scan.run(scan_id)
        poll = self.client.get(self.url(name='billing_panel_state', scan=scan_id))
        self.assertEqual(poll['X-Scan-State'], 'done')
        self.assert_says(poll, 'No open or recent invoices')
        self.assert_safe(poll)

    def test_hand_made_rows(self):
        self.hand_made(email=EMAIL)
        page = self.open()
        for text in ('Please decide', 'Made by hand', 'Apostille by hand', '$249.00', 'Unpaid', 'For this order'):
            self.assert_says(page, text)
        self.assertNotIn(f'decide:{Invoice.objects.get().public_id}', form_of(page))   # no default

    def test_hand_made_draft(self):
        self.hand_made(draft=True)
        self.assert_says(self.open(), 'draft, not sent yet')

    def test_bulk_none_needs_two(self):
        self.hand_made()
        self.assertNotContains(self.open(), 'None of these is for this order')
        self.hand_made()
        self.assert_says(self.open(), 'None of these is for this order')

    def test_own_row_with_the_open_warning(self):
        invoice = self.sent()
        page = self.open()
        self.assert_says(page, 'This order')
        self.assert_says(page, f'An invoice is already open: #{invoice.invoice_number}, $195.00, Unpaid. '
                               'Sending another one is an extra charge.')
        self.assert_says(page, 'Details')

    def test_overdue_row(self):
        self.sent()
        row = Invoice.objects.get()
        row.requests = [{**row.requests[0], 'due_date': '2026-01-05'}]
        row.save()
        self.assert_says(self.open(), 'overdue since Jan 5, 2026')
        self.assert_says(self.open(invoice=row.public_id), 'overdue')

    def test_payment_hint(self):
        self.record(Payment_Status='Fully Paid')
        page = self.open()
        self.assert_says(page, 'Zoho says: Fully Paid')
        self.assert_says(page, 'This order already has a payment.')

    def test_other_orders_are_information(self):
        self.sent()
        other = '6686316000033717002'
        self.record(MODULE, other, Name='Second order')
        page = self.open(record_id=other)
        self.assert_says(page, 'No invoices for this order.')
        self.assert_says(page, 'Other orders of this client (1) · 1 open, $195.00 due')
        self.assertNotContains(page, 'Please decide')
        self.assert_says(self.review(page, query={'record_id': other}), 'Send $195.00 invoice')

    def test_one_profile_is_chosen(self):
        self.square.make_customer(given_name='Jane', family_name='Doe', email_address=EMAIL)
        page = self.open()
        self.assert_says(page, 'Found in Square:')
        self.assertEqual(form_of(page)['customer'], ['cus_0001'])

    def test_words_of_a_contact(self):
        """There is no order to decide about."""
        self.hand_made()
        self.contact()
        page = self.open(module='Contacts', record_id=CONTACT)
        for text in ('Please decide', 'For this client bill', 'Not for it'):
            self.assert_says(page, text)
        self.assertNotContains(page, 'or this order<')

    def test_the_home_of_an_invoice_is_named(self):
        """On a Contact and on a quote an invoice of an order is listed: which order?"""
        self.sent()
        self.contact()
        page = self.open(module='Contacts', record_id=CONTACT)
        self.assert_says(page, 'Please decide')
        self.assert_says(page, 'on Apostille Services …717001')
        self.assertNotContains(self.open(), 'on Apostille Services')

    def test_several_profiles_have_no_default(self):
        for name in ('Jane', 'Janet'):
            self.square.make_customer(given_name=name, email_address=EMAIL)
        page = self.open()
        self.assert_says(page, '2 profiles in Square fit this client')
        self.assert_says(page, 'None of these, create a new profile')
        self.assertNotIn('customer', form_of(page))

    def test_phone_overflow(self):
        for number in range(12):
            self.square.make_customer(given_name=f'N{number}', phone_number='+12025550123')
        self.assert_says(self.open(), 'Too many profiles share this phone.')


class ContactTests(PanelCase):
    def test_orders_of_the_contact(self):
        self.contact()
        page = self.open(module='Contacts', record_id=CONTACT)
        self.assert_says(page, 'Paste a Zoho record link')
        part = self.client.get(self.url('Contacts', CONTACT, name='billing_panel_state', orders=1))
        self.assert_says(part, 'This client has 1 open order. You are billing without an order.', 200)
        self.assert_says(part, 'Apostille Jane')
        self.assert_says(part, f'id={RECORD}&amp;contact={CONTACT}')

    def test_orders_are_counted_and_named_as_in_zoho(self):
        self.contact()
        self.record('Deals', '6686316000033718001', **RECORDS['Deals'])
        self.record(GAQL_MODULE, '6686316000033719001', **RECORDS[GAQL_MODULE])
        part = self.client.get(self.url('Contacts', CONTACT, name='billing_panel_state', orders=1))
        self.assert_says(part, 'This client has 2 open orders. You are billing without an order.', 200)
        self.assert_says(part, '<small>FBI Background Checks')
        self.assert_says(part, '<small>Get A Quote Leads')
        self.assertNotContains(part, '<small>Deals')

    def test_partial_list(self):
        self.contact()
        self.crm.fail[('GET', 'Deals')] = [FakeResponse(500, {})] * 5
        part = self.client.get(self.url('Contacts', CONTACT, name='billing_panel_state', orders=1))
        self.assert_says(part, 'Some records could not be loaded.')

    def test_pasted_link(self):
        self.contact()
        link = zoho.record_url('CustomModule2', RECORD)
        answer = self.client.get(self.url('Contacts', CONTACT, link=link))
        self.assertRedirects(answer, f'/billing/panel/?module={MODULE}&id={RECORD}&contact={CONTACT}')

    def test_same_email_is_the_same_client(self):
        self.contact()
        self.open(module='Contacts', record_id=CONTACT)
        self.record(Client_Contact={'id': '6686316000000900009', 'name': 'Other'})
        self.assertEqual(self.open(contact=CONTACT).status_code, 200)

    def test_contact_account(self):
        self.contact()
        self.open(module='Contacts', record_id=CONTACT)
        self.assertEqual(OrderAccount.objects.get(module='Contacts').kind, 'contact')

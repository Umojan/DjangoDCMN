"""From the form to the calendar of Square, the emails and Zoho."""

from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.test import override_settings
from django.utils import timezone

from billing.models import SquareCustomerLink
from billing.tests.panel_support import CONTACT, EMAIL, MODULE, RECORD, form_of
from booking import engine, messages, tasks
from booking.models import Appointment, Notice
from booking.tests.support import PHONE, BookingCase, workday, z


class BookTests(BookingCase):
    def test_the_whole_way(self):
        review = self.review(staff_note='Two documents')
        self.assertIn('Notary services', self.text(review))
        self.assertEqual(self.bookings(), [])

        page = self.confirm(review)

        row = Appointment.objects.get()
        self.assertEqual((row.stage, row.square_status, row.start_at, row.minutes, row.team_name),
                         ('booked', 'ACCEPTED', self.start, 60, 'Ann'))
        booking = self.booking(row)
        self.assertEqual((booking['customer_id'], booking['location_type'], booking['start_at']),
                         (self.profile, 'BUSINESS_LOCATION', z(self.start)))
        self.assertNotIn('address', booking)
        self.assertEqual(booking['customer_note'], messages.INSTRUCTIONS['office'])
        self.assertIn('Two documents', booking['seller_note'])
        self.assertIn(row.ref, booking['seller_note'])
        self.assertIn('Being sent', self.text(page))

        (client,), (staff,) = self.mails(EMAIL), self.mails('ann@staff.example')
        self.assertIn('Your appointment on', client.subject)
        for body in (client.body, client.alternatives[0][0]):
            self.assertIn('1629 K St NW, Suite 300, Washington, DC 20006', body)
            self.assertIn('10:00 AM to 11:00 AM ET', body)
            self.assertNotIn('Two documents', body)
        self.assertIn('Two documents', staff.body)
        invite = self.calendar(client)
        self.assertIn('METHOD:REQUEST', invite)
        self.assertIn(f'UID:{row.public_id}@dcmobilenotary.com', invite)
        self.assertIn('SEQUENCE:0', invite)
        self.assertNotIn('Two documents', invite)

        self.assertIn('Up to date', self.text(self.page(appointment=row.public_id)))
        state = self.page('booking_state', appointment=row.public_id).json()
        self.assertEqual(state, {'done': True, 'told': True})
        record = self.zoho()
        self.assertEqual((record['Square_Appointment_Status'], record['Square_Appointment_Type'],
                          record['Square_Appointment_With']), ('Booked', 'Office', 'Ann'))
        self.assertEqual(record['Square_Appointment_Time'], self.start.isoformat())
        self.assertIn(row.ref, record['Square_Appointments'])
        (note,) = [item for item in self.notes() if row.ref in item['Note_Title']]
        self.assertIn('Internal note: Two documents', note['Note_Content'])

    def test_a_double_click_makes_one(self):
        review = form_of(self.review(), 'send')
        data = {'payload': review['payload'], 'nonce': review['nonce']}
        for _ in range(2):
            self.assertEqual(self.send('book', data).status_code, 200)
        self.assertEqual(len(self.bookings()), 1)
        self.assertEqual(len(self.mails(EMAIL)), 1)

    def test_mobile_and_online(self):
        row = self.book(kind='mobile', street='1 Main St', unit='4', city='Arlington', state='va', zip='22201')
        booking = self.booking(row)
        self.assertEqual(booking['location_type'], 'CUSTOMER_LOCATION')
        self.assertEqual(booking['address'], {
            'address_line_1': '1 Main St', 'address_line_2': '4', 'locality': 'Arlington',
            'administrative_district_level_1': 'VA', 'postal_code': '22201'})
        self.assertEqual(self.zoho()['Square_Appointment_Place'], '1 Main St, 4, Arlington, VA 22201')
        self.assertIn('We come to you', self.mails(EMAIL)[0].body)

        online = self.book(kind='online', link='https://meet.example.com/abc', service='SVC_RON',
                           minutes='30', again='1',
                           slot=f'{z(self.start + timedelta(hours=2))}|TM_CAT')
        booking = self.booking(online)
        self.assertEqual(booking['location_type'], 'BUSINESS_LOCATION')
        self.assertTrue(booking['seller_note'].startswith('ONLINE appointment. https://meet.example.com/abc'))
        self.assertIn('https://meet.example.com/abc', self.mails(EMAIL)[1].body)
        self.assertNotIn('1629 K St', self.mails(EMAIL)[1].body)

    def test_the_form_says_what_is_missing(self):
        page = self.review(kind='mobile', street='', city='', zip='12', slot='', phone='123', link='')
        self.assertEqual(page.status_code, 400)
        for place in ('street', 'city', 'state', 'zip', 'slot', 'phone'):
            self.assertIn(messages.PROBLEMS[place], self.text(page), place)
        page = self.review(kind='online', link='javascript:alert(1)')
        self.assertIn(messages.PROBLEMS['link'], self.text(page))
        page = self.review(email='', tell='1')
        self.assertIn(messages.CODES['no_email'][1], self.text(page))
        self.assertEqual(self.bookings(), [])

    def test_no_email_when_it_is_not_wanted(self):
        values = self.values()
        values.pop('tell')
        self.confirm(self.send('review', values))
        self.assertEqual(self.mails(EMAIL), [])
        self.assertEqual(len(self.mails('ann@staff.example')), 1)
        self.assertEqual(Appointment.objects.get().stage, 'booked')

    @override_settings(BOOKINGS_STAFF_EMAILS='off')
    def test_staff_emails_can_be_off(self):
        self.book()
        self.assertEqual(self.mails('ann@staff.example'), [])

    def test_a_person_without_an_address_is_said(self):
        row = self.book(service='SVC_FINGER', minutes='30', slot=f'{z(self.start)}|TM_CAT')
        self.assertEqual(Notice.objects.get(audience='staff').state, 'skipped')
        self.assertIn('No address in Square', self.text(self.page(appointment=row.public_id)))

    def test_a_signed_form_of_another_record_or_an_old_one(self):
        form = form_of(self.review(), 'send')
        self.record(record_id='6686316000033717002')
        page = self.send('book', {'payload': form['payload'], 'nonce': form['nonce']}, record_id='6686316000033717002')
        self.assertIn(messages.CODES['expired'][1], self.text(page))
        page = self.send('book', {'payload': 'broken', 'nonce': form['nonce']})
        self.assertEqual(page.status_code, 400)
        self.assertEqual(self.bookings(), [])


class TimeTests(BookingCase):
    def test_somebody_took_the_time_after_the_review(self):
        review = self.review()
        self.square.book_by_hand(self.profile, self.start)
        page = self.confirm(review)
        self.assertEqual(page.status_code, 409)
        self.assertIn(messages.CODES['busy'][1], self.text(page))
        self.assertEqual(len(self.bookings()), 1)
        self.assertEqual(Appointment.objects.count(), 0)
        form = form_of(page)   # the time is kept in the fields of "Another time"
        self.assertEqual((form['custom'], form['time'], form['custom_team']), (['1'], ['10:00'], ['TM_ANN']))

    def test_a_busy_time_needs_a_yes_for_this_very_time(self):
        self.square.book_by_hand(self.profile, self.start, minutes=90)
        typed = {'custom': '1', 'date': f'{self.start:%Y-%m-%d}', 'time': '11:00', 'custom_team': 'TM_ANN'}
        page = self.review(**typed)
        self.assertIn(messages.ACCEPT['busy'], self.text(page))
        what = form_of(page)['accept_for'][0]
        self.assertEqual(self.review(**typed | {'time': '10:30'}, accept='busy', accept_for=what).status_code, 409)
        self.confirm(self.review(**typed, accept='busy', accept_for=what))
        self.assertEqual(len(self.bookings()), 2)

    def test_outside_the_hours_and_a_person_who_is_not_offered(self):
        evening = {'custom': '1', 'date': f'{self.start:%Y-%m-%d}', 'time': '19:00', 'custom_team': 'TM_ANN'}
        page = self.review(**evening)
        self.assertIn(messages.CODES['closed'][1], self.text(page))
        row = self.book(**evening, accept='closed', accept_for=form_of(page)['accept_for'][0])
        self.assertEqual((row.team_name, row.start_at), ('Ann', self.start.replace(hour=19)))
        # Cat is not on the list of the service, so nobody knows the hours: an empty calendar is enough until 8 PM.
        self.assertEqual(self.book(**evening | {'custom_team': 'TM_CAT'}, again='1').team_name, 'Cat')
        page = self.review(**evening | {'custom_team': 'TM_CAT', 'time': '20:30'}, again='1')
        self.assertIn(messages.CODES['closed'][1], self.text(page))

    def test_a_time_that_passed(self):
        past = timezone.now() - timedelta(hours=1)
        page = self.review(slot=f'{z(past)}|TM_ANN')
        self.assertIn(messages.CODES['past'][1], self.text(page))

    def test_two_managers_at_once(self):
        """The first call to Square is on its way when the second manager books the same person."""
        review = self.review()
        self.record(record_id='6686316000033717002')
        other = Appointment(environment='fake', stage='sending', kind='office', service_id='SVC_NOTARY',
                            team_id='TM_ANN', location_id='LOC', minutes=60,
                            start_at=self.start + timedelta(minutes=30),
                            account=self.account())
        other.save()
        page = self.confirm(review)
        self.assertEqual(page.status_code, 409)
        self.assertEqual(self.bookings(), [])

    def test_free_times(self):
        self.square.book_by_hand(self.profile, self.start)
        query = {'service': 'SVC_NOTARY', 'office': form_of(self.page())['office'][0], 'day': f'{self.start:%Y-%m-%d}'}
        page = self.page('booking_times', **query, team='TM_ANN', minutes='60')
        self.assertNotIn(f'{z(self.start)}|TM_ANN', page.content.decode())
        self.assertIn(f'{z(self.start + timedelta(hours=1))}|TM_ANN', page.content.decode())
        page = self.page('booking_times', **query, team='', minutes='60')
        self.assertIn(f'{z(self.start)}|TM_BOB', page.content.decode())
        # Two hours before a meeting of one hour can not start: only the start is free.
        page = self.page('booking_times', **query, team='TM_ANN', minutes='120')
        self.assertNotIn(f'{z(self.start - timedelta(hours=1))}|', page.content.decode())
        self.assertIn(f'{z(self.start + timedelta(hours=1))}|TM_ANN', page.content.decode())
        self.square.book_by_hand(self.profile, self.start, team_id='TM_CAT', minutes=90)
        page = self.page('booking_times', **query, team='TM_CAT', minutes='60')
        self.assertIn('Cat is not on the list of this service', self.text(page))
        html = page.content.decode()
        for hours, free in ((-2, True), (-1, True), (-.5, False), (0, False), (1, False), (1.5, True), (9, True),
                            (9.5, False)):
            self.assertEqual(f'{z(self.start + timedelta(hours=hours))}|TM_CAT' in html, free, hours)
        self.square.fail_next('search_availability', '500')
        self.square.fail_next('search_availability', '500')
        self.assertIn('not answering', self.text(self.page('booking_times', **query, team='', minutes='60')))


class ClientTests(BookingCase):
    def forget(self):
        with self.square._world() as state:
            state['customers'].clear()

    def test_a_new_client_is_made_once_and_linked(self):
        self.forget()
        review = self.review()
        self.assertIn('A new client is made', self.text(review))
        self.square.fail_next('create_booking', '400:BAD_REQUEST')
        self.assertEqual(self.confirm(review).status_code, 409)
        self.book()
        (customer,) = self.square.store.load()['customers'].values()
        self.assertEqual((customer['phone_number'], customer['reference_id']), (PHONE, CONTACT))
        self.assertEqual(SquareCustomerLink.objects.get(origin='created').square_customer_id, customer['id'])

    def test_the_phone_is_added_to_a_known_client(self):
        with self.square._world() as state:
            state['customers'][self.profile].pop('phone_number')
        self.assertIn('this phone will be added', self.text(self.review()))
        row = self.book()
        self.assertEqual(self.booking(row)['customer_id'], self.profile)
        self.assertEqual(self.square.store.load()['customers'][self.profile]['phone_number'], PHONE)

    def test_the_same_phone_of_somebody_else_is_asked(self):
        self.forget()
        stranger = self.square.make_customer(given_name='John', family_name='Roe', email_address='john@example.com',
                                             phone_number=PHONE)
        page = self.review()
        self.assertIn('John Roe', self.text(page))
        self.assertIn(messages.PROBLEMS['customer'], self.text(page))
        row = self.book(customer='new')
        self.assertNotEqual(row.square_customer_id, stranger)
        page = self.review(customer='cus_9999', again='1', slot=f'{z(self.start + timedelta(hours=3))}|TM_ANN')
        self.assertEqual(page.status_code, 409)

    def test_a_second_appointment_needs_a_yes(self):
        self.book()
        later = f'{z(self.start + timedelta(hours=3))}|TM_ANN'
        self.assertIn(messages.PROBLEMS['again'], self.text(self.review(slot=later)))
        self.book(slot=later, again='1')
        self.assertEqual(len(self.bookings()), 2)
        self.assertEqual(self.zoho()['Square_Appointment_Time'], self.start.isoformat())   # the nearest one


class LostAnswerTests(BookingCase):
    def test_square_booked_and_the_answer_was_lost(self):
        self.square.fail_next('create_booking', 'timeout', when='after')
        page = self.confirm(self.review())
        self.assertIn(messages.CHECKING, self.text(page))
        self.assertEqual(self.mails(EMAIL), [])
        self.tick()
        row = Appointment.objects.get()
        self.assertEqual((row.stage, row.square_booking_id), ('booked', self.bookings()[0]['id']))
        self.assertEqual((len(self.bookings()), len(self.mails(EMAIL))), (1, 1))

    def test_square_did_nothing_so_the_same_call_goes_again(self):
        self.square.fail_next('create_booking', 'timeout')
        self.confirm(self.review())
        self.tick()
        self.assertEqual(Appointment.objects.get().stage, 'booked')
        self.assertEqual(len(self.bookings()), 1)

    def test_the_time_was_taken_meanwhile(self):
        self.square.fail_next('create_booking', 'timeout')
        self.confirm(self.review())
        self.square.book_by_hand(self.square.make_customer(given_name='X', phone_number='+12025550188'), self.start)
        self.tick()
        row = Appointment.objects.get()
        self.assertEqual((row.stage, row.error_code), ('failed', 'busy'))
        self.assertEqual(self.mails(EMAIL), [])
        self.assertTrue(any('NOT booked' in note['Note_Title'] for note in self.notes()))
        self.assertEqual(len([message for message in mail.outbox if 'not booked' in message.subject]), 1)

    def test_a_refusal_and_no_connection_book_nothing(self):
        self.square.fail_next('create_booking', '400:BAD_REQUEST')
        self.assertIn(messages.CODES['square_refused'][1], self.text(self.confirm(self.review())))
        self.square.fail_next('create_booking', 'connection')
        self.square.fail_next('create_booking', 'connection')
        self.assertIn(messages.CODES['square_down'][1], self.text(self.confirm(self.review())))
        self.assertEqual(set(Appointment.objects.values_list('stage', flat=True)), {'failed'})
        self.assertEqual(self.bookings(), [])

    def tick(self):
        Appointment.objects.update(next_try_at=timezone.now())
        with self.captureOnCommitCallbacks(execute=True):
            tasks.tick()


class GateTests(BookingCase):
    def test_off_and_test_only(self):
        with override_settings(BOOKINGS_ENABLED=''):
            page = self.page()
            self.assertEqual(page.status_code, 503)
            self.assertIn(messages.CODES['off'][1], self.text(page))
        with override_settings(BOOKINGS_TEST_ONLY=''):
            self.assertEqual(self.page().status_code, 403)
            self.record(Client_Name='ZZ TEST Jane')
            self.assertEqual(self.page().status_code, 200)
        with override_settings(INVOICES_MODE='dry_run'):
            self.assertEqual(self.page().status_code, 503)

    def test_logins(self):
        self.client.logout()
        self.assertIn('login', self.page().content.decode().lower())
        self.login(None)
        self.assertEqual(self.page().status_code, 403)
        self.login('agent')
        with patch('booking.panel.views.login_is_fresh', return_value=False):
            self.assertEqual(self.page().status_code, 403)

    def test_an_appointment_of_another_record_is_not_shown(self):
        row = self.book()
        self.record(record_id='6686316000033717002', Client_Contact=None)
        page = self.page(record_id='6686316000033717002', appointment=row.public_id)
        self.assertEqual(page.status_code, 404)
        self.assertEqual(self.page(appointment='x').status_code, 404)

    def test_the_moves_refuse_a_card_with_a_coming_appointment(self):
        from crm import moves

        self.assertIsNone(moves._refusal(MODULE, self.zoho()))
        row = self.book()
        self.assertEqual(moves._refusal(MODULE, self.zoho()).code, 'has_appointment')
        with self.captureOnCommitCallbacks(execute=True):
            engine.cancel(row, reason='changed plans', tell_client=False, user=self.user)
        self.assertIsNone(moves._refusal(MODULE, self.zoho()))

    def test_defaults_from_zoho(self):
        self.record('FINGERPRINT_SERVICES', '6686316000033717009', Name='F', Client_Name='Jane Doe', Client_Email=EMAIL,
                    Client_Phone='2025550123', Appointment_Type='Mobile',
                    Service_Address_for_mobile='1 Main St, Arlington, VA 22201',
                    Appointment_Date_Time=workday(5, 14).isoformat())
        page = self.page(module='FINGERPRINT_SERVICES', record_id='6686316000033717009')
        form = form_of(page)
        self.assertEqual((form['service'], form['kind'], form['minutes']), (['SVC_FINGER'], ['mobile'], ['30']))
        self.assertEqual([form[name][0] for name in ('street', 'city', 'state', 'zip')],
                         ['1 Main St', 'Arlington', 'VA', '22201'])
        self.assertIn('The client asked for', self.text(page))

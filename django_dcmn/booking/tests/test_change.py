"""Move, cancel, changes made in the Square app, and the outbox."""

from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from billing.tests.panel_support import EMAIL, RECORD, form_of
from booking import engine, ics, messages, notices, tasks, zoho_sync
from booking.models import Appointment, Notice, RecordSync
from booking.panel.forms import split_address
from booking.tests.support import BookingCase, workday, z


class ChangeCase(BookingCase):
    def setUp(self):
        super().setUp()
        self.row = self.book()
        mail.outbox.clear()

    def move(self, **changes):
        return self.send('move', self.fields(self.page(move=self.row.public_id)) | changes)

    def cancel(self, **changes):
        values = form_of(self.page(cancel=self.row.public_id), 'cancel')
        return self.send('cancel', {
            'appointment': values['appointment'], 'version': values['version'], 'reason': 'Client is ill',
            'tell': '1'} | changes)

    def again(self) -> Appointment:
        self.row.refresh_from_db()
        return self.row

    def hook(self):
        """The webhook of Square."""
        with self.captureOnCommitCallbacks(execute=True):
            return engine.sync(self.row.square_booking_id)


class MoveTests(ChangeCase):
    def test_another_time(self):
        later = self.start + timedelta(days=0, hours=3)
        page = self.move(slot=f'{z(later)}|TM_ANN')
        self.assertIn('The appointment was updated.', self.text(page))
        row = self.again()
        self.assertEqual((row.start_at, row.sequence, row.change_op, row.client_behind), (later, 1, '', False))
        self.assertEqual(self.booking(row)['start_at'], z(later))
        (client,), (staff,) = self.mails(EMAIL), self.mails('ann@staff.example')
        self.assertIn('Updated', client.subject)
        self.assertIn('SEQUENCE:1', self.calendar(client))
        self.assertIn(f'UID:{row.public_id}@', self.calendar(client))
        self.assertIn('Updated', staff.subject)
        self.assertEqual(self.zoho()['Square_Appointment_Time'], later.isoformat())

    def test_another_person_tells_both(self):
        self.move(slot=f'{z(self.start)}|TM_BOB', team='TM_BOB')
        self.assertEqual(self.again().team_name, 'Bob')
        (ann,), (bob,) = self.mails('ann@staff.example'), self.mails('bob@staff.example')
        self.assertIn('METHOD:CANCEL', self.calendar(ann))
        self.assertIn('METHOD:REQUEST', self.calendar(bob))
        self.assertIn('New appointment', bob.subject)

    def test_a_longer_one_over_its_own_time(self):
        self.move(minutes='30')
        self.assertEqual(self.again().minutes, 30)
        self.assertEqual(self.booking(self.row)['appointment_segments'][0]['duration_minutes'], 30)

    def test_nothing_new_busy_and_past(self):
        self.assertIn(messages.CODES['same'][1], self.text(self.move()))
        self.square.book_by_hand(self.profile, self.start + timedelta(hours=2))
        page = self.move(slot=f'{z(self.start + timedelta(hours=2))}|TM_ANN')
        self.assertIn(messages.ACCEPT['busy'], self.text(page))
        page = self.move(slot=f'{z(timezone.now() - timedelta(days=1))}|TM_ANN')
        self.assertIn(messages.CODES['past'][1], self.text(page))
        self.assertEqual((self.again().start_at, mail.outbox), (self.start, []))

    def test_it_was_changed_in_square_a_moment_ago(self):
        self.square.change_by_hand(self.row.square_booking_id, start=self.start + timedelta(hours=1))
        page = self.move(slot=f'{z(self.start + timedelta(hours=4))}|TM_ANN')
        self.assertIn(messages.CODES['changed'][1], self.text(page))
        self.assertEqual(self.again().start_at, self.start + timedelta(hours=1))
        self.assertIn(messages.BEHIND, self.text(page))

    def test_the_answer_was_lost(self):
        later = self.start + timedelta(hours=3)
        self.square.fail_next('update_booking', 'timeout', when='after')
        self.move(slot=f'{z(later)}|TM_ANN')
        self.assertEqual((self.again().start_at, self.row.sequence, self.row.change_op), (later, 1, ''))
        self.assertEqual(len(self.mails(EMAIL)), 1)

    def test_square_did_not_move_it(self):
        self.square.fail_next('update_booking', 'timeout')
        page = self.move(slot=f'{z(self.start + timedelta(hours=3))}|TM_ANN')
        self.assertIn(messages.CHECKING, self.text(page))
        Appointment.objects.update(change_at=timezone.now() - timedelta(minutes=3))
        with self.captureOnCommitCallbacks(execute=True):
            tasks.tick()
        self.assertEqual((self.again().change_op, self.row.start_at, self.row.error_code),
                         ('', self.start, 'move_lost'))
        self.assertEqual(self.mails(EMAIL), [])
        self.assertIn(messages.LOST, self.text(self.page(appointment=self.row.public_id)))


class CancelTests(ChangeCase):
    def test_cancel(self):
        self.assertEqual(self.cancel(reason='x').status_code, 400)
        page = self.cancel()
        self.assertIn('The appointment was canceled.', self.text(page))
        self.assertEqual(self.booking(self.row)['status'], 'CANCELLED_BY_SELLER')
        (client,) = self.mails(EMAIL)
        self.assertIn('Canceled', client.subject)
        self.assertNotIn('Client is ill', client.body + client.alternatives[0][0])
        self.assertIn('METHOD:CANCEL', self.calendar(client))
        self.assertIn('STATUS:CANCELLED', self.calendar(client))
        self.assertIn('Client is ill', self.mails('ann@staff.example')[0].body)
        self.assertEqual(self.zoho()['Square_Appointment_Status'], 'Canceled')
        self.assertEqual(self.cancel_page().status_code, 409)

    def cancel_page(self):
        return self.page(cancel=self.row.public_id)

    def test_without_an_email(self):
        self.cancel(tell='')
        self.assertEqual(self.mails(EMAIL), [])
        page = self.page(appointment=self.row.public_id)
        self.assertIn(messages.BEHIND, self.text(page))
        self.send('send_again', {'appointment': str(self.row.public_id)})
        self.assertIn('Canceled', self.mails(EMAIL)[0].subject)

    def test_the_answer_was_lost(self):
        self.square.fail_next('cancel_booking', 'timeout', when='after')
        self.cancel()
        self.assertEqual((self.again().square_status, self.row.cancel_reason), ('CANCELLED_BY_SELLER', 'Client is ill'))
        self.assertEqual(len(self.mails(EMAIL)), 1)


class SquareAppTests(ChangeCase):
    def test_a_change_by_hand_reaches_zoho_and_not_the_client(self):
        later = self.start + timedelta(hours=2)
        self.square.change_by_hand(self.row.square_booking_id, start=later)
        self.hook()
        self.assertEqual(self.zoho()['Square_Appointment_Time'], later.isoformat())
        self.assertEqual(self.mails(EMAIL), [])
        self.assertTrue(self.again().client_behind)
        self.hook()
        self.assertEqual(Notice.objects.filter(event='changed').count(), 1)
        self.send('send_again', {'appointment': str(self.row.public_id)})
        self.assertIn('12:00 PM', self.mails(EMAIL)[0].body)
        self.assertIn('Updated', self.mails(EMAIL)[0].subject)
        self.assertFalse(self.again().client_behind)

    def test_no_show(self):
        self.square.change_by_hand(self.row.square_booking_id, status='NO_SHOW')
        self.hook()
        self.assertEqual(self.zoho()['Square_Appointment_Status'], 'No show')

    def test_an_older_answer_changes_nothing(self):
        old = self.booking(self.row) | {'version': -1, 'start_at': z(workday(9))}
        from billing.square.types import SquareBooking

        engine._apply(self.row.pk, SquareBooking.parse(old))
        self.assertEqual(self.again().start_at, self.start)

    def test_the_webhook_event(self):
        from billing import events
        from billing.models import SquareEvent

        self.square.change_by_hand(self.row.square_booking_id, status='CANCELLED_BY_CUSTOMER')
        event = SquareEvent(event_type='booking.updated', object_id=f'{self.row.square_booking_id}:2',
                            refs={'booking_id': self.row.square_booking_id})
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(events._dispatch(event), 'done')
        self.assertEqual(self.zoho()['Square_Appointment_Status'], 'Canceled by client')
        other = SquareEvent(event_type='booking.created', object_id='bkg_9999', refs={'booking_id': 'bkg_9999'})
        self.assertEqual(events._dispatch(other), 'ignored')

    def test_the_sweep_reads_what_the_webhook_missed(self):
        self.square.change_by_hand(self.row.square_booking_id, status='CANCELLED_BY_SELLER')
        Appointment.objects.update(last_synced_at=timezone.now() - timedelta(hours=7))
        with self.captureOnCommitCallbacks(execute=True):
            tasks.tick()
        self.assertEqual(self.again().square_status, 'CANCELLED_BY_SELLER')


class ByHandTests(BookingCase):
    def test_save_on_this_record(self):
        booking_id = self.square.book_by_hand(self.profile, self.start, location_type='CUSTOMER_LOCATION', address={
            'address_line_1': '9 Oak Rd', 'locality': 'Bethesda', 'administrative_district_level_1': 'MD',
            'postal_code': '20814'})
        page = self.page('booking_client')
        self.assertIn('Notary services', self.text(page))
        self.send('attach', {'booking': booking_id})
        row = Appointment.objects.get()
        self.assertEqual((row.source, row.kind, row.place, row.tell_client),
                         ('square', 'mobile', '9 Oak Rd, Bethesda, MD 20814', False))
        self.assertEqual(mail.outbox, [])
        self.assertEqual(self.zoho()['Square_Appointment_Status'], 'Booked')
        self.assertNotIn('Notary services', self.text(self.page('booking_client')))
        page = self.send('attach', {'booking': booking_id})   # a double click
        self.assertEqual((page.redirect_chain[-1][0].split('appointment=')[1], Appointment.objects.count()),
                         (str(row.public_id), 1))
        self.assertIn(messages.CODES['booking_gone'][1], self.text(self.send('attach', {'booking': 'bkg_9999'})))

    def test_not_of_somebody_else(self):
        other = self.square.make_customer(given_name='X', email_address='x@example.com', phone_number='+12025550188')
        booking_id = self.square.book_by_hand(other, self.start)
        self.assertEqual(self.text(self.page('booking_client')).strip(), '')
        self.send('attach', {'booking': booking_id})
        self.assertEqual(Appointment.objects.count(), 0)


class OutboxTests(ChangeCase):
    def test_a_mail_that_failed_is_sent_later_with_the_facts_of_then(self):
        with patch('booking.mail.EmailMultiAlternatives.send', side_effect=OSError):
            self.cancel()
        notice = Notice.objects.get(audience='client', event='canceled')
        self.assertEqual((notice.state, notice.attempts), ('pending', 1))
        Notice.objects.filter(pk=notice.pk).update(next_try_at=timezone.now())
        with self.captureOnCommitCallbacks(execute=True):
            tasks.tick()
        self.assertEqual(len(self.mails(EMAIL)), 1)

    def test_it_gives_up_and_tells_us(self):
        notice = Notice.objects.create(appointment=self.row, audience='client', event='booked',
                                       facts=notices.facts(self.row), attempts=len(notices.RETRY_S))
        with patch('booking.mail.to_client', side_effect=OSError):
            self.assertEqual(notices.deliver(notice.pk), 'failed')
        self.assertIn('could not be delivered', mail.outbox[0].subject)
        self.assertIn('Could not be sent. Call the client.', self.text(self.page(appointment=self.row.public_id)))

    def test_one_note_only(self):
        count = len(self.notes())
        Notice.objects.filter(audience='note').update(state='pending')
        notices.deliver(Notice.objects.get(audience='note').pk)
        self.assertEqual(len(self.notes()), count)

    def test_zoho_is_written_again_after_a_failure_and_not_for_nothing(self):
        sync = RecordSync.objects.get()
        self.assertEqual(sync.state, 'clean')
        before = len(self.http.calls)
        self.assertEqual(zoho_sync.write(sync.account_id), 'clean')
        self.assertEqual(len(self.http.calls), before)

    def test_purge(self):
        Appointment.objects.update(start_at=timezone.now() - timedelta(days=200))
        self.assertEqual(tasks.purge(), 1)
        row = self.again()
        self.assertEqual((row.client_name, row.client_email, row.client_phone, row.client_note), ('', '', '', ''))
        self.assertEqual(Notice.objects.count(), 0)
        self.assertEqual(tasks.purge(), 0)

    @override_settings(BOOKINGS_ENABLED='')
    def test_off_sends_nothing(self):
        self.assertEqual(tasks.tick(), 'skipped')


class SmallTests(SimpleTestCase):
    def test_calendar_lines(self):
        text = ics.event(uid='u@x', sequence=2, start=workday(), minutes=30, title='A, B; C', place='Straße ' * 30,
                         text='one\r\ntwo\\', organizer='o@x.com', attendee='a@x.com')
        self.assertTrue(all(len(line.encode()) <= 75 for line in text.split('\r\n')))
        flat = text.replace('\r\n ', '')
        self.assertIn('SUMMARY:A\\, B\\; C', flat)
        self.assertIn('DESCRIPTION:one\\ntwo\\\\', flat)

    def test_addresses(self):
        self.assertEqual(split_address('1629 K St NW, Suite 300, Washington, DC 20006, USA'), {
            'street': '1629 K St NW, Suite 300', 'city': 'Washington', 'state': 'DC', 'zip': '20006'})
        self.assertEqual(split_address('Hotel near the White House'), {'street': 'Hotel near the White House'})
        self.assertEqual(split_address(''), {})

"""What the review found: two people at once, answers that were lost, and what Square may do and its docs do not say."""

from datetime import timedelta
from unittest.mock import patch

from django.core import mail, signing
from django.test import override_settings
from django.utils import timezone

from billing.tests.panel_support import EMAIL, form_of
from billing.square.types import SquarePermanent
from billing.zoho_port import CrmPort
from booking import catalog, engine, messages, notices, tasks, times, zoho_sync
from booking.models import Appointment, Notice, RecordSync
from booking.words import split_address
from booking.tests.support import PHONE, BookingCase, workday, z
from booking.tests.test_change import ChangeCase
from crm import zoho

MOBILE = {'kind': 'mobile', 'street': '9 Oak Rd', 'city': 'Bethesda', 'state': 'MD', 'zip': '20814'}
OAK = {'address_line_1': '9 Oak Rd', 'locality': 'Bethesda', 'administrative_district_level_1': 'MD',
       'postal_code': '20814'}


def run_tick(case, **changes):
    """Everything that waits is due."""
    Appointment.objects.filter(next_try_at__isnull=False).update(next_try_at=timezone.now())
    Appointment.objects.exclude(change_op='').update(change_at=timezone.now() - timedelta(minutes=3))
    Notice.objects.filter(state__in=notices.WAITING).update(next_try_at=timezone.now() - timedelta(seconds=1))
    RecordSync.objects.filter(state='retry').update(next_try_at=timezone.now())
    with case.captureOnCommitCallbacks(execute=True):
        return tasks.tick()


class TwoAtOnceTests(ChangeCase):
    def test_the_target_of_a_move_is_taken_while_square_answers(self):
        for hours in (72, -1.5, 3):
            start = self.start + timedelta(hours=hours)
            Appointment.objects.filter(pk=self.row.pk).update(change_op='move', change={
                'start_at': z(start), 'minutes': 60, 'team_id': 'TM_BOB'})
            self.assertTrue(times.ours_in_the_way('TM_BOB', start + timedelta(minutes=30), 60), hours)
            self.assertFalse(times.ours_in_the_way('TM_BOB', start + timedelta(minutes=60), 60), hours)
            self.assertFalse(times.ours_in_the_way('TM_BOB', start, 60, exclude=self.row.pk), hours)

    def test_an_old_row_of_ours_does_not_say_busy_when_square_says_free(self):
        self.assertTrue(times.ours_in_the_way('TM_ANN', self.start, 60))
        Appointment.objects.update(updated_at=timezone.now() - timedelta(minutes=5))
        self.assertFalse(times.ours_in_the_way('TM_ANN', self.start, 60))

    def test_a_yes_to_busy_stays_when_only_our_own_row_is_in_the_way(self):
        later = self.start + timedelta(hours=3)
        Appointment.objects.create(environment='fake', stage='sending', kind='office', account=self.row.account,
                                   team_id='TM_ANN', start_at=later, minutes=60)
        slot = f'{z(later)}|TM_ANN'
        page = self.confirm(self.review(slot=slot, again='1'))
        self.assertIn(messages.ACCEPT['busy'], self.text(page))
        values = self.fields(page) | {'accept': 'busy', 'again': '1'}
        self.assertEqual(self.confirm(self.send('review', values)).status_code, 200)
        self.assertEqual(len(self.bookings()), 2)

    def test_the_same_form_twice_gives_its_own_appointment(self):
        review = self.review(slot=f'{z(self.start + timedelta(hours=3))}|TM_ANN', again='1')
        verdict, seen = times.verdict, []

        def slow(*args, **kwargs):   # the second click overtakes the first one here
            if not seen:
                seen.append(1)
                self.confirm(review)
            return verdict(*args, **kwargs)

        with patch('booking.times.verdict', slow):
            page = self.confirm(review)
        self.assertEqual((page.status_code, len(self.bookings())), (200, 2))
        self.assertIn('Booked', self.text(page))

    def test_the_tick_decided_while_the_page_was_waiting(self):
        create = self.square.request

        def late(op, *args, **kwargs):
            answer = create(op, *args, **kwargs)
            if op == 'create_booking':
                run_tick(self)
                from billing.square.types import SquareUnknown

                raise SquareUnknown('TIMEOUT')
            return answer

        with patch.object(self.square, 'request', late):
            self.confirm(self.review(slot=f'{z(self.start + timedelta(hours=3))}|TM_ANN', again='1'))
        run_tick(self)
        row = Appointment.objects.latest('pk')
        self.assertEqual((row.stage, row.error_code, len(self.bookings())), ('booked', '', 2))
        self.assertFalse(any('NOT booked' in note['Note_Title'] for note in self.notes()))


class LostTests(BookingCase):
    def lose(self, when: str = 'after', **changes) -> Appointment:
        self.square.fail_next('create_booking', 'timeout', when=when)
        self.confirm(self.review(**changes))
        return Appointment.objects.latest('pk')

    def test_our_own_booking_is_not_offered_as_made_by_hand(self):
        self.lose()
        self.assertEqual(self.text(self.page('booking_client')).strip(), '')
        self.send('attach', {'booking': self.bookings()[0]['id']})
        run_tick(self)
        self.assertEqual((Appointment.objects.get().stage, len(self.mails(EMAIL))), ('booked', 1))

    def test_a_yes_to_a_busy_time_survives_a_lost_answer(self):
        self.square.book_by_hand(self.profile, self.start, minutes=90)
        typed = {'custom': '1', 'date': f'{self.start:%Y-%m-%d}', 'time': '11:00', 'custom_team': 'TM_ANN'}
        what = form_of(self.review(**typed))['accept_for'][0]
        self.lose('before', **typed, accept='busy', accept_for=what)
        run_tick(self)
        self.assertEqual((Appointment.objects.get().stage, len(self.bookings())), ('booked', 2))

    def test_it_was_canceled_in_square_before_we_found_it(self):
        self.lose()
        self.square.change_by_hand(self.bookings()[0]['id'], status='CANCELLED_BY_SELLER')
        run_tick(self)
        self.assertEqual((Appointment.objects.get().square_status, mail.outbox), ('CANCELLED_BY_SELLER', []))
        self.assertEqual(self.zoho()['Square_Appointment_Status'], 'Canceled')
        self.assertIn('In Square: Canceled', self.notes()[-1]['Note_Content'])

    def test_the_staff_moved_it_before_we_found_it(self):
        for hours in (4, .5):
            with self.subTest(hours):
                Appointment.objects.all().delete()
                with self.square._world() as state:
                    state['bookings'].clear()
                mail.outbox.clear()
                self.lose()
                later = self.start + timedelta(hours=hours)
                self.square.change_by_hand(self.bookings()[0]['id'], start=later)
                self.assertEqual(self.text(self.page('booking_client')).strip(), '')
                run_tick(self)
                row = Appointment.objects.get()
                self.assertEqual((row.stage, row.start_at, len(self.bookings())), ('booked', later, 1))
                self.assertIn('2:00 PM' if hours == 4 else '10:30 AM', self.mails(EMAIL)[0].body)

    def test_a_profile_that_was_deleted_today_is_made_again(self):
        def clean():
            with self.square._world() as state:
                state['customers'].clear()

        clean()
        self.confirm(self.review())
        clean()
        self.square.advance(minutes=5)
        with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(minutes=5)):
            self.confirm(self.review(slot=f'{z(self.start + timedelta(hours=3))}|TM_ANN', again='1'))
        self.assertEqual((len(self.bookings()), len(self.square.store.load()['customers'])), (2, 1))

    def test_a_client_is_made_once(self):
        with self.square._world() as state:
            state['customers'].clear()
        self.square.search_lag_s = 60
        self.square.fail_next('create_customer', 'timeout', when='after')
        page = self.confirm(self.review())
        self.assertIn(messages.CODES['square_down'][1], self.text(page))
        self.confirm(self.review(page))
        self.assertEqual((len(self.square.store.load()['customers']), len(self.bookings())), (1, 1))

    def test_make_a_new_client_is_done_once(self):
        with self.square._world() as state:
            state['customers'].clear()
        self.square.make_customer(given_name='John', email_address='john@example.com', phone_number=PHONE)
        page = self.review(customer='new')
        for _try in range(2):
            self.square.fail_next('create_booking', '400:BAD_REQUEST')
            page = self.review(self.confirm(page))
        self.confirm(page)
        self.assertEqual((len(self.square.store.load()['customers']), len(self.bookings())), (2, 1))


class LostChangeTests(ChangeCase):
    def test_a_cancel_that_was_not_made_is_told(self):
        self.square.fail_next('cancel_booking', 'timeout')
        self.cancel()
        mail.outbox.clear()
        run_tick(self)
        self.assertIn('one was not canceled', mail.outbox[0].subject)
        note = self.notes()[-1]
        self.assertIn('NOT made', note['Note_Title'])
        self.assertIn('did not make the cancellation asked by', note['Note_Content'])
        self.assertIn(messages.LOST, self.text(self.page()))
        self.square.change_by_hand(self.row.square_booking_id, start=self.start + timedelta(hours=1))
        self.hook()
        self.assertNotIn(messages.LOST, self.text(self.page()))   # that was about the time before

    def test_only_the_instructions_and_the_answer_was_lost(self):
        self.square.fail_next('update_booking', 'timeout')
        page = self.move(client_note='Bring two copies.')
        self.assertIn(messages.CHECKING, self.text(page))
        run_tick(self)
        self.assertEqual(self.again().error_code, 'move_lost')
        self.assertNotIn('two copies', self.row.client_note)
        self.move(client_note='Bring two copies.')
        self.assertEqual(self.booking(self.again())['customer_note'], 'Bring two copies.')

    def test_a_reload_never_repeats_a_change(self):
        self.square.change_by_hand(self.row.square_booking_id, start=self.start + timedelta(hours=1))
        for page in (self.send('move', self.fields(self.page(move=self.row.public_id)) | {
                         'slot': f'{z(self.start + timedelta(hours=4))}|TM_ANN'}, follow=False),
                     self.send('send_again', {'appointment': str(self.row.public_id)}, follow=False)):
            self.assertEqual(page.status_code, 302)


class MoveTimeTests(ChangeCase):
    def test_its_own_time_is_not_in_the_way(self):
        for start, minutes in ((self.start, 90), (self.start + timedelta(minutes=30), 60),
                               (self.start - timedelta(minutes=30), 90)):
            self.move(slot=f'{z(start)}|TM_ANN', minutes=str(minutes))
            self.assertEqual((self.again().start_at, self.row.minutes), (start, minutes))

    def test_but_the_end_of_the_day_is(self):
        self.move(slot=f'{z(self.start.replace(hour=16))}|TM_ANN')
        page = self.move(minutes='90')   # until 5:30 PM, and the office closes at 5
        self.assertIn(messages.CODES['closed'][1], self.text(page))
        self.assertEqual(self.again().minutes, 60)

    def test_the_list_on_the_move_page(self):
        url = self.page(move=self.row.public_id).context['times_url']
        page = self.client.get(f'{url}&service=SVC_NOTARY&office={self.row.location_id}&team=&minutes=60'
                               f'&day={self.start:%Y-%m-%d}').content.decode()
        for minutes in (-30, 0, 30):
            self.assertIn(f'{z(self.start + timedelta(minutes=minutes))}|TM_ANN', page)

    def test_a_service_that_is_not_open_for_booking(self):
        page = self.page('booking_times', service='SVC_FEE', office=self.row.location_id, minutes='30')
        self.assertIn(messages.NOT_OFFERED, self.text(page))
        self.assertIn('Choose the service first.', self.text(self.page('booking_times', minutes='30')))


    def test_every_half_hour_that_is_really_free(self):
        self.square.book_by_hand(self.profile, self.start + timedelta(minutes=90))   # 11:30
        for start, minutes in ((self.start, 45), (self.start, 60), (self.start + timedelta(minutes=30), 60),
                               (self.start, 90), (self.start + timedelta(minutes=15), 60),
                               (self.start + timedelta(minutes=15), 75), (self.start, 60)):
            page = self.move(custom='1', date=f'{start:%Y-%m-%d}', time=f'{start:%H:%M}', custom_team='TM_ANN',
                             minutes=str(minutes))
            self.assertEqual((self.again().start_at, self.row.minutes), (start, minutes), self.text(page)[:900])
        page = self.move(minutes='120')
        self.assertIn(messages.CODES['busy'][1], self.text(page))

    def test_anyone_on_the_move_page_is_who_square_offers(self):
        booking_id = self.square.book_by_hand(self.profile, workday(5), team_id='TM_CAT')
        self.send('attach', {'booking': booking_id})
        row = Appointment.objects.get(square_booking_id=booking_id)
        url = self.page(move=row.public_id).context['times_url'] + (
            f'&service=SVC_NOTARY&office={row.location_id}&minutes=60&day={workday(5):%Y-%m-%d}')
        anyone = self.client.get(f'{url}&team=').content.decode()
        self.assertIn('|TM_ANN', anyone)
        self.assertNotIn('|TM_CAT', anyone)
        self.assertIn('Cat is not on the list', self.text(self.client.get(f'{url}&team=TM_CAT')))

    def test_an_edited_service_does_not_stop_a_move(self):
        with self.square._world() as state:
            state['services'][0]['item_data']['variations'][0]['version'] += 5
        self.move(minutes='30')
        self.assertEqual(self.again().minutes, 30)


class OldPageTests(ChangeCase):
    """The page was open while somebody changed the appointment in the Square app, and our row has followed."""

    def setUp(self):
        super().setUp()
        self.old_move = self.fields(self.page(move=self.row.public_id))
        self.old_cancel = {name: value for name, value in form_of(
            self.page(cancel=self.row.public_id), 'cancel').items() if name not in ('op', 'csrfmiddlewaretoken')}
        self.later = self.start + timedelta(hours=1)
        self.square.change_by_hand(self.row.square_booking_id, start=self.later, team_id='TM_BOB')
        self.hook()
        mail.outbox.clear()

    def test_nothing_is_overwritten(self):
        for page in (self.send('move', self.old_move | {'client_note': 'New'}),
                     self.send('cancel', self.old_cancel | {'reason': 'Client is ill', 'tell': '1'}),
                     self.send('cancel', self.old_cancel | {'reason': ''})):
            self.assertIn(messages.CODES['changed'][1], self.text(page))
        self.assertEqual((self.again().start_at, self.row.team_id, self.row.square_status, mail.outbox),
                         (self.later, 'TM_BOB', 'ACCEPTED', []))


class ChosenTimeTests(ChangeCase):
    def test_a_far_time_survives_an_error(self):
        far = workday(20)
        self.square.fail_next('get_booking', '500')
        self.square.fail_next('get_booking', '500')
        page = self.move(slot=f'{z(far)}|TM_BOB', team='TM_BOB')
        self.assertIn(messages.CODES['square_down'][1], self.text(page))
        self.assertEqual(page.context['first_day'], f'{far:%Y-%m-%d}')
        again = self.send('move', self.fields(page))   # the list has not loaded, and Save is pressed once more
        self.assertIn(messages.PROBLEMS['slot'], self.text(again))
        self.assertEqual(self.again().start_at, self.start)
        self.send('move', self.fields(again) | {'slot': f'{z(far)}|TM_BOB'})
        self.assertEqual((self.again().start_at, self.row.team_id), (far, 'TM_BOB'))

    def test_the_person_was_changed_after_the_time(self):
        page = self.move(slot=f'{z(self.start + timedelta(hours=3))}|TM_ANN', team='TM_BOB')
        self.assertIn(messages.PROBLEMS['slot'], self.text(page))
        self.assertEqual((self.again().start_at, mail.outbox), (self.start, []))

    def test_only_the_note(self):
        self.move(client_note='Bring two copies.')
        self.assertEqual(self.again().client_note, 'Bring two copies.')


class AddressTests(BookingCase):
    hook = ChangeCase.hook

    def setUp(self):
        super().setUp()
        self.row = self.book(**MOBILE)
        mail.outbox.clear()
        self.later = self.start + timedelta(hours=3)

    def move(self):
        return self.send('move', self.fields(self.page(move=self.row.public_id)) | {'slot': f'{z(self.later)}|TM_ANN'})

    def test_a_move_keeps_the_address(self):
        for hours in (3, 4):
            self.later = self.start + timedelta(hours=hours)
            page = self.move()
            self.row.refresh_from_db()
            self.assertEqual((self.row.start_at, self.row.error_code, self.row.square_place, self.row.sequence),
                             (self.later, '', self.row.place, hours - 2))
            self.assertEqual(self.booking(self.row)['address'], OAK)
            self.assertNotIn(messages.LOST_ADDRESS, self.text(page))
        self.hook()
        self.assertEqual((len(self.mails(EMAIL)), len(mail.outbox)), (2, 4))   # and nobody hears of the second call

    def test_a_webhook_between_the_two_calls(self):
        real = engine._address_back

        def between(square, booking, change):
            engine.sync(booking.id)
            return real(square, booking, change)

        with patch('booking.engine._address_back', between):
            self.move()
        self.kept()
        self.assertEqual((len(self.mails(EMAIL)), len(mail.outbox)), (1, 2))

    def test_the_first_answer_was_lost(self):
        self.square.fail_next('update_booking', 'timeout', when='after')
        self.move()
        self.kept()

    def test_the_second_answer_was_lost(self):
        real = engine._address_back
        for when in ('before', 'after'):
            def lose(square, booking, change):
                self.square.fail_next('update_booking', 'timeout', when=when)
                return real(square, booking, change)

            with self.subTest(when), patch('booking.engine._address_back', lose):
                self.later += timedelta(minutes=30)
                self.move()
                self.kept()

    def kept(self):
        self.row.refresh_from_db()
        self.assertEqual((self.row.start_at, self.row.change_op, self.row.error_code), (self.later, '', ''))
        self.assertEqual(self.booking(self.row)['address'], OAK)

    def test_an_address_that_was_lost_before_comes_back(self):
        self.square.set_quirk('address', 'lose')
        self.move()
        self.square.set_quirk('address', '')
        self.later += timedelta(hours=1)
        self.assertNotIn(messages.LOST_ADDRESS, self.text(self.move()))
        self.row.refresh_from_db()
        self.assertEqual((self.booking(self.row)['address'], self.row.error_code), (OAK, ''))

    def test_an_address_with_a_country(self):
        with self.square._world() as state:
            next(iter(state['bookings'].values()))['address']['country'] = 'US'
        self.move()
        self.assertEqual(self.booking(self.row)['address'], OAK)

    def test_square_asks_for_the_address_again(self):
        self.square.set_quirk('address', 'ask')
        self.move()
        self.row.refresh_from_db()
        self.assertEqual((self.row.start_at, self.row.error_code), (self.later, ''))
        self.assertEqual(self.booking(self.row)['address'], OAK)
        self.assertEqual(len(self.mails(EMAIL)), 1)

    def test_square_loses_the_address(self):
        self.square.set_quirk('address', 'lose')
        page = self.move()
        self.row.refresh_from_db()
        self.assertEqual((self.row.start_at, self.row.place), (self.later, '9 Oak Rd, Bethesda, MD 20814'))
        self.assertIn(messages.LOST_ADDRESS, self.text(page))
        self.assertTrue(any('check an address' in message.subject for message in mail.outbox))
        self.assertIn('9 Oak Rd', self.mails(EMAIL)[0].body)

    def test_an_address_corrected_in_the_square_app(self):
        self.square.change_by_hand(self.row.square_booking_id, address=OAK | {'address_line_1': '11 Oak Rd'})
        with self.captureOnCommitCallbacks(execute=True):
            engine.sync(self.row.square_booking_id)
        self.row.refresh_from_db()
        self.assertEqual((self.row.place, self.row.client_behind), ('11 Oak Rd, Bethesda, MD 20814', True))
        self.assertEqual(self.zoho()['Square_Appointment_Place'], '11 Oak Rd, Bethesda, MD 20814')
        self.assertIn('Updated', self.mails('ann@staff.example')[0].subject)

    def test_the_warning_stays_until_it_is_corrected(self):
        self.square.set_quirk('address', 'lose')
        self.move()
        self.later += timedelta(hours=1)
        self.assertIn(messages.LOST_ADDRESS, self.text(self.move()))
        self.square.change_by_hand(self.row.square_booking_id, start=self.start)
        self.sync()
        self.assertIn(messages.LOST_ADDRESS, self.text(self.page()))
        self.square.change_by_hand(self.row.square_booking_id, address=OAK)
        self.sync()
        self.assertNotIn(messages.LOST_ADDRESS, self.text(self.page()))

    def test_it_was_corrected_while_a_lost_move_was_open(self):
        self.square.fail_next('update_booking', 'timeout')
        self.move()
        self.square.change_by_hand(self.row.square_booking_id, address=OAK | {'address_line_1': '11 Oak Rd'})
        self.sync()
        run_tick(self)
        self.row.refresh_from_db()
        self.assertEqual((self.row.place, self.row.error_code), ('11 Oak Rd, Bethesda, MD 20814', 'move_lost'))

    def test_a_purged_address_does_not_come_back(self):
        Appointment.objects.update(start_at=timezone.now() - timedelta(days=200))
        tasks.purge()
        Appointment.objects.update(last_synced_at=timezone.now() - timedelta(days=1))
        self.page(appointment=self.row.public_id)
        self.sync()
        self.row.refresh_from_db()
        self.assertEqual((self.row.place, self.row.square_place), ('', ''))

    def sync(self):
        with self.captureOnCommitCallbacks(execute=True):
            engine.sync(self.row.square_booking_id)

    def test_only_a_zip_is_no_street(self):
        self.assertEqual(split_address('ZIP 20001'), {'zip': '20001'})


class SquareSaysNoTests(ChangeCase):
    def test_a_person_square_does_not_take(self):
        self.square.set_quirk('only_bookable', True)
        slot = f'{z(self.start + timedelta(hours=3))}|TM_CAT'
        page = self.confirm(self.review(slot=slot, again='1'))
        self.assertIn(messages.CODES['not_bookable'][1], self.text(page))
        self.assertIn(messages.CODES['not_bookable'][1], self.text(self.move(slot=slot, team='TM_CAT')))
        self.assertEqual((self.again().change_op, len(self.bookings())), ('', 1))

    def test_another_reason_is_not_blamed_on_the_person(self):
        self.row.team_id = 'TM_CAT'
        codes = {field: engine.refusal(SquarePermanent('BAD_REQUEST', field=field), self.row).code
                 for field in ('', 'base', 'team_member_id', 'customer_id', 'location_id', 'start_at')}
        self.assertEqual([field for field, code in codes.items() if code == 'not_bookable'],
                         ['', 'base', 'team_member_id'])

    def test_a_request_of_the_client(self):
        booking_id = self.square.book_by_hand(self.profile, self.start + timedelta(hours=3), status='PENDING')
        self.send('attach', {'booking': booking_id})
        row = Appointment.objects.latest('pk')
        page = self.page(appointment=row.public_id)
        self.assertIn(messages.PENDING, self.text(page))
        self.assertNotIn('Cancel appointment', self.text(page))
        self.assertNotIn('Email the client', self.text(page))
        for name in ('move', 'cancel'):
            self.assertIn(messages.CODES['pending'][1], self.text(self.page(**{name: row.public_id})))
        page = self.send('move', {'appointment': str(row.public_id), 'version': '0', 'minutes': '30'})
        self.assertIn(messages.CODES['pending'][1], self.text(page))
        page = self.send('send_again', {'appointment': str(row.public_id)})
        self.assertIn(messages.CODES['pending'][1], self.text(page))
        self.assertEqual(self.mails(EMAIL), [])

    def test_an_appointment_by_phone(self):
        booking_id = self.square.book_by_hand(self.profile, self.start + timedelta(hours=3), location_type='PHONE')
        self.send('attach', {'booking': booking_id})
        row = Appointment.objects.latest('pk')
        self.assertEqual((row.kind, row.place), ('phone', ''))
        self.send('send_again', {'appointment': str(row.public_id)})
        self.assertIn(messages.BY_PHONE, self.mails(EMAIL)[0].body)

    def test_no_access_is_not_a_full_calendar(self):
        query = {'service': 'SVC_NOTARY', 'office': self.row.location_id, 'minutes': '60'}
        self.square.fail_next('search_availability', '401')
        self.assertIn(messages.CODES['square_auth'][1], self.text(self.page('booking_times', **query)))
        self.square.fail_next('list_bookings', '401')
        self.assertIn(messages.CODES['square_auth'][1], self.text(self.review(again='1')))

    def test_one_refused_person_does_not_hide_the_others(self):
        self.square.fail_next('search_availability', '400:BAD_REQUEST')   # Ann, who is asked first
        page = self.page('booking_times', service='SVC_NOTARY', office=self.row.location_id, minutes='90',
                         day=f'{self.start:%Y-%m-%d}')
        self.assertIn(f'{z(self.start)}|TM_BOB', page.content.decode())

    def test_a_service_of_one_office_and_one_with_a_fee(self):
        with self.square._world() as state:
            state['services'][0]['absent_at_location_ids'] = ['L_VA']
            state['services'][1]['item_data']['variations'][0]['item_variation_data']['no_show_fee'] = {
                'amount': 2500, 'currency': 'USD'}
        found = {item.id: item for item in catalog.services(fresh=True)}
        self.assertNotIn('SVC_FINGER', found)
        self.assertEqual([catalog.at_office(found['SVC_NOTARY'], office) for office in ('L_VA', self.row.location_id)],
                         [False, True])

    def test_a_name_that_could_not_be_read_comes_later(self):
        self.square.change_by_hand(self.row.square_booking_id, team_id='TM_BOB')
        with patch('booking.catalog.name_of', side_effect=engine.SquareError('500')):
            self.hook()
        self.assertEqual((self.again().team_id, self.row.team_name), ('TM_BOB', ''))
        self.hook()
        self.assertEqual((self.again().team_name, self.zoho()['Square_Appointment_With']), ('Bob', 'Bob'))


class TrueTextTests(ChangeCase):
    def test_nothing_is_offered_that_can_not_work(self):
        self.square.change_by_hand(self.row.square_booking_id, start=self.start + timedelta(hours=1))
        self.hook()
        with patch('django.utils.timezone.now', return_value=self.start + timedelta(days=2)):
            page = self.text(self.page(appointment=self.row.public_id))
            self.assertNotIn('Email the client', page.replace('Email to the client', ''))
            for name in ('move', 'cancel'):
                self.assertIn(messages.CODES['over'][1], self.text(self.page(**{name: self.row.public_id})))

    def test_the_green_line_is_true(self):
        self.square.fail_next('cancel_booking', 'timeout')
        self.cancel()
        run_tick(self)
        page = self.text(self.page(appointment=self.row.public_id, done='canceled'))
        self.assertNotIn('The appointment was canceled.', page)
        self.assertIn(messages.LOST, page)


class PageTests(BookingCase):
    def test_an_old_review_keeps_what_was_typed(self):
        review = form_of(self.review(**MOBILE, staff_note='gate code 4411'), 'send')
        with patch.object(signing.time, 'time', return_value=timezone.now().timestamp() + 3600):
            page = self.send('book', {'payload': review['payload'], 'nonce': review['nonce']})
            self.assertIn(messages.CODES['expired'][1], self.text(page))
            again = self.send('edit', {'payload': review['payload']})
        for form in (self.fields(page), self.fields(again)):
            self.assertEqual((form['kind'], form['street'], form['staff_note']),
                             (['mobile'], ['9 Oak Rd'], ['gate code 4411']))
        self.assertEqual((again.status_code, self.bookings()), (200, []))

    def test_a_yes_stays_when_the_form_comes_back_for_another_reason(self):
        evening = {'custom': '1', 'date': f'{self.start:%Y-%m-%d}', 'time': '19:00', 'custom_team': 'TM_ANN'}
        what = form_of(self.review(**evening))['accept_for'][0]
        page = self.review(**evening, accept='closed', accept_for=what, phone='1')
        self.assertIn(messages.PROBLEMS['phone'], self.text(page))
        self.assertEqual(form_of(page)['accept'], ['closed'])
        self.assertNotIn(messages.PROBLEMS['accept'], self.text(page))
        review = self.send('review', self.fields(page) | {'phone': PHONE})
        again = self.send('edit', {'payload': form_of(review, 'back')['payload']})
        self.assertEqual((form_of(again)['accept'], form_of(again)['accept_for']), (['closed'], [what]))

    def test_the_time_the_client_asked_for_stays(self):
        self.zoho()['Appointment_Date_Time'] = self.start.isoformat()
        for page in (self.page(), self.review(slot='', phone='1')):
            self.assertIn('The client asked for', self.text(page))
            self.assertEqual(page.context['first_day'], f'{self.start:%Y-%m-%d}')

    def test_sign_in_again_leads_back(self):
        with patch('booking.panel.views.login_is_fresh', return_value=False):
            page = self.send('review', {})
        self.assertEqual(page.status_code, 403)
        self.assertIn('Sign in again', self.text(page))

    def test_a_person_without_an_address_is_said_before(self):
        self.assertIn('Ann gets an email too', self.text(self.review()))
        page = self.review(service='SVC_FINGER', minutes='30', slot=f'{z(self.start)}|TM_CAT')
        self.assertIn('Cat has no email address in Square.', self.text(page))

    def test_a_profile_that_is_gone(self):
        with self.square._world() as state:
            state['customers'].clear()
        john = self.square.make_customer(given_name='John', email_address='john@example.com', phone_number=PHONE)
        review = self.review(customer=john)
        with self.square._world() as state:
            state['customers'].clear()
        page = self.confirm(review)
        self.assertIn(messages.CODES['client_gone'][1], self.text(page))
        self.assertNotIn('customer', self.fields(page))
        self.confirm(self.review(page))
        self.assertEqual(len(self.bookings()), 1)


class TellTests(ChangeCase):
    BROKEN = 'booking.mail.EmailMultiAlternatives.send'

    def test_the_old_person_hears_the_old_time(self):
        self.move(slot=f'{z(self.start + timedelta(hours=4))}|TM_BOB', team='TM_BOB')
        (ann,), (bob,) = self.mails('ann@staff.example'), self.mails('bob@staff.example')
        self.assertIn('10:00 AM', ann.subject)
        self.assertNotIn('2:00 PM', ann.body)
        self.assertIn(f'DTSTART:{z(self.start).replace("-", "").replace(":", "")}', self.calendar(ann))
        self.assertIn('2:00 PM', bob.subject)

    def test_what_still_waits_is_dropped_after_a_change(self):
        """The first emails failed. A change without an email to the client must not let them out later."""
        Notice.objects.exclude(audience='note').update(state='pending', attempts=1)
        self.move(slot=f'{z(self.start + timedelta(hours=4))}|TM_ANN', tell='')
        self.waits_for_nothing('Updated')

    def test_and_after_a_cancel(self):
        Notice.objects.exclude(audience='note').update(state='sending', attempts=1)
        self.cancel(tell='')
        self.waits_for_nothing('Canceled')

    def test_and_after_a_change_in_the_square_app(self):
        Notice.objects.exclude(audience='note').update(state='pending', attempts=1)
        self.square.change_by_hand(self.row.square_booking_id, status='CANCELLED_BY_CUSTOMER')
        self.hook()
        self.waits_for_nothing('Canceled')

    def waits_for_nothing(self, word: str):
        run_tick(self)
        self.assertEqual(self.mails(EMAIL), [])
        self.assertEqual([word in message.subject for message in self.mails('ann@staff.example')], [True])

    def test_an_email_that_fails_after_it_was_replaced_does_not_come_back(self):
        notice = Notice.objects.get(audience='client')
        Notice.objects.filter(pk=notice.pk).update(state='pending')

        def slow(*_args):
            self.move(slot=f'{z(self.start + timedelta(hours=4))}|TM_ANN')
            raise OSError

        with patch.dict(notices.DELIVERIES, {'client': slow}):
            notices.deliver(notice.pk)
        run_tick(self)
        self.assertTrue(all('Updated' in message.subject for message in self.mails(EMAIL)))

    def test_changes_in_the_square_app_reach_the_calendar_of_the_person(self):
        self.square.change_by_hand(self.row.square_booking_id, team_id='TM_BOB')
        self.hook()
        self.assertIn('METHOD:CANCEL', self.calendar(self.mails('ann@staff.example')[0]))
        self.assertIn('New appointment', self.mails('bob@staff.example')[0].subject)
        self.square.change_by_hand(self.row.square_booking_id, status='CANCELLED_BY_SELLER')
        self.hook()
        self.assertEqual(len(self.mails('ann@staff.example')), 1)
        self.assertIn('METHOD:CANCEL', self.calendar(self.mails('bob@staff.example')[1]))
        self.assertEqual(self.mails(EMAIL), [])

    def test_nobody_is_named_for_a_change_in_the_square_app(self):
        self.hook_after(start=self.start + timedelta(hours=2))
        self.assertNotIn(' by ', self.mails('ann@staff.example')[0].body)
        self.cancel()
        self.assertIn(f'by {self.row.made_by}', self.mails('ann@staff.example')[1].body)

    def hook_after(self, **change):
        self.square.change_by_hand(self.row.square_booking_id, **change)
        self.hook()

    def test_a_correction_after_it_took_place_tells_nobody(self):
        for hours, change in ((5, {'start': self.start - timedelta(minutes=30)}), (6, {'team_id': 'TM_BOB'}),
                              (.4, {'minutes': 90})):
            now = self.start + timedelta(hours=hours)
            with self.subTest(hours), patch('django.utils.timezone.now', return_value=now):
                self.hook_after(**change)
                self.assertEqual(mail.outbox, [])

    def test_a_cancel_names_the_time_the_reader_knows(self):
        self.move(slot=f'{z(self.start + timedelta(hours=4))}|TM_ANN', tell='')
        self.cancel()
        body = self.mails(EMAIL)[0].body
        self.assertIn('2:00 PM to 3:00 PM', body)
        self.assertIn('Our last email said', body)
        self.assertIn('10:00 AM ET. That time is off too.', body)
        self.assertNotIn('Our last email said', self.mails('ann@staff.example')[-1].body)

    def test_the_old_person_without_an_address_is_said(self):
        self.move(slot=f'{z(self.start)}|TM_CAT', team='TM_CAT')
        self.move(slot=f'{z(self.start)}|TM_ANN', team='TM_ANN')
        page = self.page(appointment=self.row.public_id)
        self.assertIn('Email to Cat No address in Square. Tell them yourself.', self.text(page))
        self.assertIn('Email to Ann Sent', self.text(page))

    def test_a_worker_with_the_flag_still_off_loses_nothing(self):
        notices_ = Notice.objects.filter(audience__in=('client', 'staff'))
        notices_.update(state='pending')
        with override_settings(BOOKINGS_ENABLED=''):
            self.assertEqual({notices.deliver(item.pk) for item in notices_}, {'waiting'})
        run_tick(self)
        self.assertEqual((len(self.mails(EMAIL)), len(self.mails('ann@staff.example'))), (1, 1))
        notices_.update(state='pending', error_code='off')
        with patch('django.utils.timezone.now', return_value=self.start + timedelta(days=3)):
            self.assertEqual({notices.deliver(item.pk) for item in notices_}, {'skipped'})
        self.assertEqual(len(mail.outbox), 2)

    def test_a_person_who_never_got_our_event_gets_nothing(self):
        booking_id = self.square.book_by_hand(self.profile, workday(5))
        self.send('attach', {'booking': booking_id})
        self.square.change_by_hand(booking_id, start=workday(5) + timedelta(hours=2))
        with self.captureOnCommitCallbacks(execute=True):
            engine.sync(booking_id)
        self.assertEqual(mail.outbox, [])

    def test_email_again_says_updated_only_when_something_is_new(self):
        again = {'appointment': str(self.row.public_id)}
        self.send('send_again', again)
        self.send('send_again', again)
        self.assertEqual(['Updated' in message.subject for message in self.mails(EMAIL)], [False, False])
        self.square.change_by_hand(self.row.square_booking_id, start=self.start + timedelta(hours=4))
        self.hook()
        self.send('send_again', again)
        self.assertIn('Updated', self.mails(EMAIL)[-1].subject)

    def test_a_no_show_is_not_told_to_the_client(self):
        self.square.change_by_hand(self.row.square_booking_id, status='NO_SHOW')
        self.hook()
        self.assertFalse(self.again().client_behind)
        page = self.send('send_again', {'appointment': str(self.row.public_id)})
        self.assertIn(messages.CODES['started'][1], self.text(page))
        self.assertEqual(mail.outbox, [])

    def test_nothing_is_confirmed_after_the_start(self):
        Notice.objects.exclude(audience='note').update(state='pending')
        with patch('django.utils.timezone.now', return_value=self.start + timedelta(hours=1)):
            self.assertEqual({notices.deliver(item.pk) for item in Notice.objects.exclude(audience='note')}, {'failed'})
        self.assertTrue(all('could not be delivered' in message.subject for message in mail.outbox))

    def test_shortly_before_the_start_we_hear_of_it_at_once(self):
        notice = Notice.objects.get(audience='client')
        Notice.objects.filter(pk=notice.pk).update(state='pending', attempts=2)
        with patch('django.utils.timezone.now', return_value=self.start - timedelta(minutes=20)), \
                patch('booking.mail.to_client', side_effect=OSError):
            self.assertEqual(notices.deliver(notice.pk), 'failed')
        self.assertIn('could not be delivered', mail.outbox[0].subject)

    @override_settings(INVOICES_ZOHO_WRITEBACK='off')
    def test_notes_wait_while_zoho_is_switched_off(self):
        before = len(self.notes())
        self.cancel()
        notice = Notice.objects.get(audience='note', event='canceled')
        self.assertEqual((len(self.notes()), notice.state, notice.attempts), (before, 'pending', 0))
        with override_settings(INVOICES_ZOHO_WRITEBACK=''):
            run_tick(self)
        self.assertEqual(len(self.notes()), before + 1)


class ZohoTests(ChangeCase):
    def test_the_next_one_is_shown_when_the_first_is_over(self):
        second = workday(9)
        self.book(slot=f'{z(second)}|TM_ANN', again='1')
        self.assertEqual(self.zoho()['Square_Appointment_Time'], self.start.isoformat())
        with patch('django.utils.timezone.now', return_value=self.start + timedelta(hours=2)):
            with self.captureOnCommitCallbacks(execute=True):
                zoho_sync.mark_passed()
            self.assertEqual(self.zoho()['Square_Appointment_Time'], second.isoformat())
            zoho_sync.mark_passed()
        self.assertEqual(RecordSync.objects.get().state, 'clean')

    def test_also_when_the_next_one_starts_right_then(self):
        self.book(slot=f'{z(self.start + timedelta(hours=1))}|TM_ANN', again='1')
        with patch('django.utils.timezone.now', return_value=self.start + timedelta(minutes=61)):
            with self.captureOnCommitCallbacks(execute=True):
                zoho_sync.mark_passed()
        self.assertEqual(self.zoho()['Square_Appointment_Time'], (self.start + timedelta(hours=1)).isoformat())

    def test_a_write_whose_answer_was_lost_is_repeated(self):
        update = CrmPort.update

        def lost(port, *args, **kwargs):
            update(port, *args, **kwargs)
            raise zoho.ZohoTransient('timeout', code='TIMEOUT')

        with patch.object(CrmPort, 'update', lost):
            self.move(slot=f'{z(self.start + timedelta(hours=4))}|TM_ANN')
        self.move(slot=f'{z(self.start)}|TM_ANN')
        run_tick(self)
        self.assertEqual(self.zoho()['Square_Appointment_Time'], self.start.isoformat())

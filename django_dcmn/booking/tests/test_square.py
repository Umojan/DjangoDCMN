"""The shapes of Square Appointments as production sends them (read on 2026-12-24, ids and people replaced)."""

from datetime import timedelta
from unittest.mock import patch

from django.test import SimpleTestCase

from billing.square import client as module
from billing.square.client import client
from billing.square.types import Availability, SquareBooking, SquareService, TeamProfile
from booking.tests.support import BookingCase, workday

BOOKING = {
    'id': 'bkg1', 'version': 3, 'status': 'ACCEPTED', 'created_at': '2026-12-20T15:00:00Z',
    'updated_at': '2026-12-21T15:00:00Z', 'location_id': 'L1', 'customer_id': 'CUS', 'seller_note': 'gate code',
    'start_at': '2026-12-29T15:00:00Z', 'all_day': False, 'source': 'FIRST_PARTY_MERCHANT',
    'location_type': 'CUSTOMER_LOCATION',
    'address': {'address_line_1': '1 Main St', 'locality': 'Arlington', 'administrative_district_level_1': 'VA',
                'postal_code': '22201'},
    'creator_details': {'creator_type': 'TEAM_MEMBER', 'team_member_id': 'TM1'},
    'appointment_segments': [
        {'duration_minutes': 60, 'service_variation_id': 'SV1', 'service_variation_version': 1700000000001,
         'team_member_id': 'TM1', 'any_team_member': False, 'intermission_minutes': 0},
        {'duration_minutes': 30, 'service_variation_id': 'SV2', 'service_variation_version': 1700000000002,
         'team_member_id': 'TM2', 'any_team_member': False, 'intermission_minutes': 0}]}


class ParseTests(SimpleTestCase):
    def test_booking(self):
        found = SquareBooking.parse(BOOKING)
        self.assertEqual((found.minutes, found.address, found.segments[1].team_id),
                         (90, '1 Main St, Arlington, VA 22201', 'TM2'))
        self.assertNotIn('gate code', repr(found))
        self.assertEqual(SquareBooking.parse({'id': 'x'}).segments, ())

    def test_services(self):
        item = {'id': 'I', 'present_at_all_locations': False, 'present_at_location_ids': ['L1'], 'item_data': {
            'name': 'Notary services ', 'variations': [
                {'id': 'V1', 'version': 5, 'item_variation_data': {'name': 'Regular', 'service_duration': 3600000,
                                                                  'available_for_booking': True,
                                                                  'team_member_ids': ['T']}},
                {'id': 'V2', 'version': 5, 'item_variation_data': {'name': 'Evening', 'service_duration': 1800000}},
                {'id': 'V3', 'is_deleted': True}]}}
        first, second = SquareService.parse_item(item)
        self.assertEqual((first.name, first.minutes, first.bookable, first.location_ids),
                         ('Notary services', 60, True, ('L1',)))
        self.assertEqual((second.name, second.bookable), ('Notary services, Evening', False))

    def test_the_rest(self):
        found = Availability.parse({'start_at': '2026-12-29T15:00:00Z', 'location_id': 'L1', 'appointment_segments': [
            {'duration_minutes': 60, 'service_variation_id': 'SV1', 'team_member_id': 'TM1'}]})
        self.assertEqual((found.team_id, found.minutes), ('TM1', 60))
        self.assertFalse(TeamProfile.parse({'team_member_id': 'T', 'display_name': 'Ann'}).bookable)


class CallTests(BookingCase):
    def test_a_range_in_utc_and_the_filters(self):
        client('read').search_availability(service_id='SVC_NOTARY', location_id=self.any_office(), team_id='TM_ANN',
                                           start=workday(), end=workday() + timedelta(days=2))
        sent = self.square.calls[-1].json['query']['filter']
        self.assertRegex(sent['start_at_range']['start_at'], r'^\d{4}-\d\d-\d\dT1[45]:00:00Z$')
        self.assertEqual(sent['segment_filters'], [{'service_variation_id': 'SVC_NOTARY',
                                                    'team_member_id_filter': {'any': ['TM_ANN']}}])

    def test_many_pages(self):
        for number in range(3):
            self.square.book_by_hand(self.profile, self.start + timedelta(hours=number))
        with patch.dict(module.PAGE, {'bookings': 2}):
            found = client('read').list_bookings(start=self.start - timedelta(days=1),
                                                 end=self.start + timedelta(days=1),
                                                 customer_id=self.profile)
        self.assertEqual(len(found), 3)

    def any_office(self) -> str:
        return next(iter(self.square.store.load()['locations']))

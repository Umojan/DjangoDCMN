"""Every text of the appointments: panel, emails, Zoho Notes."""

from datetime import datetime

from . import words
from .models import ACTIVE

# --- Panel: code -> (HTTP status, text) ---------------------------------------------------------------

CODES: dict[str, tuple[int, str]] = {
    'off': (503, 'Appointments are switched off now. Book in Square as before.'),
    'test_only': (403, 'Test mode: only a client whose name starts with ZZ TEST can be booked.'),
    'reauth': (403, 'Please sign in again to book. Nothing was changed.'),
    'square_down': (503, 'Square is not answering. Nothing was changed. Try again in a minute.'),
    'square_auth': (503, 'Square refused our access. Tell Vlad. Nothing was changed.'),
    'square_refused': (409, 'Square did not accept this. Nothing was changed. Check the person, the time and the '
                            'service.'),
    'busy': (409, 'This person already has an appointment at that time.'),
    'closed': (409, 'This is not one of the free times in Square: outside working hours, a day off, or too soon.'),
    'past': (400, 'This time has passed. Choose a later one.'),
    'same': (400, 'Nothing is different yet. Choose another time, length or person.'),
    'service_gone': (409, 'This service can not be booked at this office any more. Choose another one.'),
    'office_gone': (409, 'This office is not active in Square. Choose another one.'),
    'need_phone': (400, 'Square needs a phone number of the client. Add it and try again.'),
    'client_gone': (409, 'This Square profile is not there any more. Press Review to look again.'),
    'client_changed': (409, 'The Square profile was changed a moment ago. Try again.'),
    'client_busy': (409, 'An invoice for this client is being made right now. Try again in a minute.'),
    'changed': (409, 'This appointment was changed in Square a moment ago. This is how it is now.'),
    'changing': (409, 'A change of this appointment is still being confirmed by Square. Wait a minute.'),
    'not_active': (409, 'This appointment is canceled or not booked, so it can not be changed.'),
    'several_services': (409, 'This appointment has several services. Move it in the Square app; Zoho will follow.'),
    'pending': (409, 'The client asked for this time, and nobody accepted it yet. Accept or decline it in the Square '
                     'app first.'),
    'started': (409, 'This appointment is over or has started, so the client gets no email about it.'),
    'over': (409, 'This appointment is over. Correct it in the Square app, and Zoho will follow.'),
    'mobile_move': (409, 'Square can not move this mobile appointment from here. Move it in the Square app, and Zoho '
                         'will follow. Nothing was changed.'),
    'bad_address': (409, 'Square did not accept this address. Check the street, the city, the state and the ZIP.'),
    'not_bookable': (409, 'Square does not let us book this person from here. Choose another person, or book in the '
                          'Square app. Nothing was changed.'),
    'booking_gone': (409, 'This appointment is on a record already, or it was canceled.'),
    'appointment_gone': (404, 'This appointment was not found for this record.'),
    'no_email': (400, 'There is no email of this client.'),
    'need_reason': (400, 'Write the reason (3 to 200 characters).'),
    'expired': (400, 'This page was open for too long. Check the time and review again.'),
}
CHECKING = 'Square has not confirmed it yet. We are checking. Do not book it again.'
FAILED = 'This was not booked, and the client was not told. Open the record and book it again.'
LOST = 'Square did not make the last change. The appointment is as shown here.'
LOST_ADDRESS = 'The address in Square is missing or different after the last change. Open this appointment in the ' \
               'Square app and correct it.'
PENDING = 'Square shows this as a request. Accept or decline it in the Square app.'
BEHIND = 'It was changed, and the client did not get an email from us about it.'
UPCOMING = 'This client already has an appointment: {what}. Move that one, or confirm that this is one more.'
GAPS = '{name} is not on the list of this service in Square. These are the empty times in this calendar, 8 AM to 8 PM.'
NO_GAPS = '{name} has no empty time from 8 AM to 8 PM in these days. Try later days or another person.'
NOT_OFFERED = 'Square shows no free times for this service. Use "Another time" below.'
NO_TIMES = 'No free times in these days. Try later days, another person, or "Another time" below.'
ACCEPT = {'busy': 'Book it anyway. I know that this person is busy then.',
          'closed': 'Book it anyway. I checked that this person can come.'}

PROBLEMS = {
    'service': 'Choose the service.', 'kind': 'Choose office, mobile or online.', 'office': 'Choose the office.',
    'minutes': 'Choose how long it takes.', 'slot': 'Choose a time.',
    'custom': 'Fill in the date, the time and the person.',
    'street': 'Write the street address.', 'city': 'Write the city.', 'state': 'Two letters, for example VA.',
    'zip': 'Five digits, for example 22201.', 'link': 'A link starts with https://',
    'name': 'Write the name of the client.',
    'email': 'Check the email address.', 'phone': 'Check the phone number. Square needs one.',
    'again': 'Confirm that this is one more appointment.', 'customer': 'Choose who this is in Square.',
    'accept': 'Confirm the time, or choose another one.',
}

INSTRUCTIONS = {
    'office': 'Please bring a valid government-issued photo ID and your documents.',
    'mobile': 'Please have a valid government-issued photo ID and your documents ready.',
    'online': 'You need a computer or phone with a camera and a microphone, a good internet connection and a valid '
              'government-issued photo ID. Please have your documents ready as files.',
}
DO_NOT_SIGN = 'Please do not sign anything that has to be notarized before the appointment.'


def instructions(kind: str, service_name: str) -> str:
    text = INSTRUCTIONS[kind]
    return f'{text} {DO_NOT_SIGN}' if is_notary(service_name) else text


def is_notary(service_name: str) -> bool:
    return 'notar' in service_name.lower()


# --- Emails ---------------------------------------------------------------------------------------------

SUBJECTS = {
    'client': {'booked': 'Your appointment on {when}', 'moved': 'Updated: your appointment on {when}',
               'canceled': 'Canceled: your appointment on {when}'},
    'staff': {'booked': 'New appointment: {when}, {service}', 'moved': 'Updated appointment: {when}, {service}',
              'canceled': 'Canceled appointment: {when}, {service}'},
}
HEADLINES = {
    'client': {'booked': 'Your appointment is confirmed', 'moved': 'Your appointment was updated',
               'canceled': 'Your appointment was canceled'},
    'staff': {'booked': 'You have a new appointment', 'moved': 'Your appointment was updated',
              'canceled': 'This appointment is not yours any more'},
}
QUESTIONS = 'Questions or changes? Call {phone}.'
LINK_LATER = 'Online. We will send you the link before the appointment.'
BY_PHONE = 'By phone. We will call you.'


def where(facts: dict) -> str:
    if facts['kind'] == 'online':
        return 'Online' if facts['link'] else LINK_LATER
    if facts['kind'] == 'phone':
        return BY_PHONE
    return facts['place']


def join_text(facts: dict) -> str:
    return f'Join: {facts["link"]}' if facts['kind'] == 'online' and facts['link'] else ''


# --- Notes on the Zoho record -----------------------------------------------------------------------------

NOTE_EVENTS = {'booked': 'Appointment booked', 'moved': 'Appointment updated', 'canceled': 'Appointment canceled',
               'changed': 'Appointment changed in Square', 'attached': 'Appointment put on this record',
               'failed': 'Appointment NOT booked', 'lost': 'Appointment change NOT made'}


def note_title(notice) -> str:
    """Also the key: a Note with this title is never written twice."""
    number = ''
    if notice.event == 'moved':
        number = f' ({notice.sequence})'
    elif notice.event == 'changed':
        number = f' (v{notice.facts.get("version")})'
    elif notice.event == 'lost':
        number = f' ({notice.pk})'
    return f'DCMN · {notice.appointment.ref} · {NOTE_EVENTS[notice.event]}{number}'


def note_text(notice) -> str:
    facts = notice.facts
    if notice.event == 'failed':
        return f'{FAILED} It was for {line(facts)}.'
    if notice.event == 'lost':
        what = {'move': 'move', 'cancel': 'cancellation'}[facts['op']]
        return f'Square did not make the {what} asked by {facts["by"]}. It is still: {line(facts)}. Please do it again.'
    status = '' if facts['status'] in ACTIVE else f'In Square: {words.STATUSES.get(facts["status"], facts["status"])}'
    parts = [status if notice.event == 'changed' else '', line(facts), where(facts),
             facts['link'] if facts['kind'] == 'online' else '']
    if notice.event == 'canceled' and facts['reason']:
        parts.append(f'Reason: {facts["reason"]}')
    if facts['staff_note'] and notice.event in ('booked', 'moved'):
        parts.append(f'Internal note: {facts["staff_note"]}')
    by = f'by {facts["by"]}' if facts['by'] and notice.event != 'changed' else ''
    return '\n'.join(part for part in (*parts, by) if part)


def line(facts: dict) -> str:
    """'Tue, Dec 29, 2026 at 10:00 AM ET · 1 hour · Office · Notary services · with Ann'"""
    parts = [words.when(datetime.fromisoformat(facts['start_at']), facts['timezone']), words.length(facts['minutes']),
             words.KINDS[facts['kind']], facts['service'], f'with {facts["team"]}' if facts['team'] else '']
    return ' · '.join(part for part in parts if part)

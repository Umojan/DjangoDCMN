"""The calendar event of an appointment (RFC 5545). The same UID with a higher SEQUENCE moves or removes it."""

from datetime import datetime, timedelta, timezone

PRODID = '-//DC Mobile Notary//Appointments//EN'


def event(*, uid: str, sequence: int, start: datetime, minutes: int, title: str, place: str, text: str,
          organizer: str, attendee: str, canceled: bool = False) -> str:
    lines = [
        'BEGIN:VCALENDAR', f'PRODID:{PRODID}', 'VERSION:2.0', 'CALSCALE:GREGORIAN',
        f'METHOD:{"CANCEL" if canceled else "REQUEST"}', 'BEGIN:VEVENT', f'UID:{uid}', f'SEQUENCE:{sequence}',
        f'DTSTAMP:{_utc(datetime.now(timezone.utc))}', f'DTSTART:{_utc(start)}',
        f'DTEND:{_utc(start + timedelta(minutes=minutes))}', f'SUMMARY:{_escape(title)}',
        f'STATUS:{"CANCELLED" if canceled else "CONFIRMED"}', 'TRANSP:OPAQUE',
        f'ORGANIZER;CN=DC Mobile Notary:mailto:{organizer}',
        f'ATTENDEE;CUTYPE=INDIVIDUAL;ROLE=REQ-PARTICIPANT;PARTSTAT=ACCEPTED;RSVP=FALSE:mailto:{attendee}']
    if place:
        lines.append(f'LOCATION:{_escape(place)}')
    if text:
        lines.append(f'DESCRIPTION:{_escape(text)}')
    lines += ['END:VEVENT', 'END:VCALENDAR']
    return ''.join(f'{_fold(line)}\r\n' for line in lines)


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')


def _escape(text: str) -> str:
    text = text.replace('\\', '\\\\').replace(';', '\\;').replace(',', '\\,')
    return '\\n'.join(text.replace('\r\n', '\n').replace('\r', '\n').split('\n'))


def _fold(line: str) -> str:
    """At most 75 octets in a line; a letter is never cut."""
    parts, current = [], ''
    for char in line:
        if len((current + char).encode()) > (75 if not parts else 74):
            parts.append(current)
            current = ''
        current += char
    return '\r\n '.join([*parts, current])

"""The emails: to the client, and to the person who has to be there. Both carry the calendar event."""

from datetime import datetime
from email.mime.text import MIMEText
from urllib.parse import urlencode

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string

from quotes.antispam import has_url
from quotes.emails import OFFICE_PHONE
from quotes.flags import reply_to

from . import ics, messages, words
from .models import Notice


def to_client(notice: Notice) -> EmailMultiAlternatives:
    facts = notice.facts
    name = '' if has_url(facts['name']) else facts['name']   # the greeting never carries a link
    return _message(
        notice, 'client', to=facts['email'], sender=settings.EMAIL_CLIENT_FROM, context={'name': name},
        title=f'{facts["service"]} with DC Mobile Notary', uid=str(notice.appointment.public_id),
        text='\n\n'.join(part for part in (facts['client_note'], messages.join_text(facts), messages.QUESTIONS.format(
            phone=OFFICE_PHONE)) if part))


def to_staff(notice: Notice, address: str) -> EmailMultiAlternatives:
    facts = notice.facts
    details = [f'{facts["name"]} {facts["phone"]}'.strip(), facts['link'], facts['staff_note'], facts['record_url']]
    return _message(
        notice, 'staff', to=address, sender=settings.DEFAULT_FROM_EMAIL, context={},
        title=f'{facts["service"]}: {facts["name"]}', uid=f'{notice.appointment.public_id}-{notice.team_id[-8:]}',
        text='\n'.join(part for part in details if part))


def _message(notice: Notice, audience: str, *, to: str, sender: str, context: dict, title: str, uid: str, text: str
             ) -> EmailMultiAlternatives:
    facts, ref = notice.facts, notice.appointment.ref
    start = datetime.fromisoformat(facts['start_at'])
    there = words.local(start, facts['timezone'])
    canceled = notice.event == 'canceled'
    context |= {
        'event': notice.event, 'canceled': canceled, 'ref': ref, 'facts': facts, 'day': words.long_day(there),
        'span': words.span(start, facts['minutes'], facts['timezone']), 'length': words.length(facts['minutes']),
        'kind': words.KINDS[facts['kind']], 'where': messages.where(facts), 'map_url': _map_url(facts),
        'headline': messages.HEADLINES[audience][notice.event], 'phone': OFFICE_PHONE, 'phone_href': 'tel:+12022470837',
        'told': words.when(datetime.fromisoformat(facts['told_at']), facts['timezone']) if facts.get('told_at') else '',
        'reply_to': reply_to()}
    message = EmailMultiAlternatives(
        subject=messages.SUBJECTS[audience][notice.event].format(
            when=words.when(start, facts['timezone'], year=False), service=facts['service']),
        body=render_to_string(f'booking/emails/{audience}.txt', context), from_email=sender, to=[to],
        reply_to=[reply_to()],
        headers={'Message-ID': f'<{ref.lower()}-{audience}-{notice.pk}@dcmobilenotary.com>'})
    message.attach_alternative(render_to_string(f'booking/emails/{audience}.html', context), 'text/html')
    calendar = ics.event(
        uid=f'{uid}@dcmobilenotary.com', sequence=notice.sequence, start=start, minutes=facts['minutes'], title=title,
        place=facts['link'] or 'Online' if facts['kind'] == 'online' else facts['place'], text=text,
        organizer=reply_to(), attendee=to, canceled=canceled)
    part = MIMEText(calendar, 'calendar', 'utf-8')   # a MIME part: the only way to send `method` with the type
    part.set_param('method', 'CANCEL' if canceled else 'REQUEST')
    part.add_header('Content-Disposition', 'attachment', filename='invite.ics')
    message.attach(part)
    return message


def _map_url(facts: dict) -> str:
    if facts['kind'] == 'online' or not facts['place']:
        return ''
    return f'https://www.google.com/maps/search/?{urlencode({"api": 1, "query": facts["place"]})}'

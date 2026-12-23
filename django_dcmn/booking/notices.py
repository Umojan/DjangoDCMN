"""What has to be told about an appointment. `tell` runs in the transaction that saves the change; a task delivers."""

import logging
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from billing import flags as billing
from billing.sources import SOURCE_MAPS
from billing.square.client import client as square_client
from billing.square.types import SquareError
from billing.zoho_port import get_port
from crm import zoho
from crm.alerts import alert_ops

from . import flags, mail, messages
from .models import ACTIVE, Appointment, Notice

logger = logging.getLogger(__name__)

RETRY_S = (30, 120, 600, 3600, 4 * 3600)
LEASE_S = 120
GATE_S = 600
TOO_LATE = timedelta(minutes=15)   # before the start: an email will not be read any more, somebody has to phone
OUR_CHANGES = ('booked', 'moved', 'canceled')
WAITING = ('pending', 'sending')


def tell(row: Appointment, event: str, *, old_team: str = '', was: dict | None = None, by: str | None = None,
         **more) -> None:
    """event: booked · moved · canceled (by us), changed (in the Square app), attached, failed, lost. `was`: the start
    and the length before. `by`: None is who booked it, '' is nobody we know. `more` goes into the facts of the Note."""
    if event in ('moved', 'canceled', 'changed'):   # an email that still waits would say what is not true any more
        _drop(row.notices.filter(audience='client'))
    if event in OUR_CHANGES and row.tell_client:
        tell_client(row, event, by=by)
    if flags.staff_emails():
        _tell_staff(row, event, old_team or row.team_id, was or {}, by)
    _add(row, 'note', event, by=by, **more)


def tell_client(row: Appointment, event: str, *, by: str | None = None) -> None:
    if not row.client_email:
        return
    _drop(row.notices.filter(audience='client'))
    _add(row, 'client', event, by=by)


def _tell_staff(row: Appointment, event: str, old_team: str, was: dict, by: str | None) -> None:
    active = row.square_status in ACTIVE
    if event == 'changed':
        # Whoever has our calendar event gets a new one: it would stay at the old time. Others hear it from Square.
        if row.square_status == 'NO_SHOW' or not _has_event(row, old_team) or _too_late_to_tell(row, old_team, was):
            return
        event = 'moved' if active else 'canceled'
    elif event not in OUR_CHANGES:
        return
    if old_team == row.team_id:
        _add(row, 'staff', event, by=by, team_id=row.team_id)
        return
    _add(row, 'staff', 'canceled', by=by, team_id=old_team, **was)
    if active:
        _add(row, 'staff', 'booked', by=by, team_id=row.team_id)


def _has_event(row: Appointment, team_id: str) -> bool:
    last = row.notices.filter(audience='staff', team_id=team_id).exclude(state='skipped').last()
    return last is not None and last.event != 'canceled'


def _too_late_to_tell(row: Appointment, old_team: str, was: dict) -> bool:
    """A correction in the Square app of what already took place, or of the length while it runs."""
    if not was:
        return False
    now, start = timezone.now(), parse_datetime(was['start_at'])
    if row.end_at < now and start + timedelta(minutes=was['minutes']) < now:
        return True
    return old_team == row.team_id and row.square_status in ACTIVE and row.start_at < now and start < now


def client_knows_other(row: Appointment) -> bool:
    """The last email this client got says something else than the appointment is now."""
    last = row.notices.filter(audience='client', state='sent').last()
    if last is None or last.event == 'canceled':
        return False
    now = facts(row)
    return any(last.facts.get(name) != now[name] for name in ('start_at', 'minutes', 'place', 'link', 'client_note'))


def _drop(waiting) -> None:
    waiting.filter(state__in=WAITING).update(state='skipped', error_code='replaced', next_try_at=None)


def _add(row: Appointment, audience: str, event: str, *, by: str | None, team_id: str = '', **more) -> None:
    if audience == 'staff':
        _drop(row.notices.filter(audience='staff', team_id=team_id))
    said = facts(row, by=by) | more
    if event == 'canceled' and audience != 'note':   # the reader may know another time than the one that is canceled
        last = row.notices.filter(audience=audience, team_id=team_id, state='sent').last()
        if last is not None and last.event != 'canceled' and last.facts['start_at'] != said['start_at']:
            said['told_at'] = last.facts['start_at']
    notice = Notice.objects.create(appointment=row, audience=audience, event=event, sequence=row.sequence,
                                   team_id=team_id, facts=said)
    # robust: a broker that is down must not undo the appointment; the tick finds the row.
    transaction.on_commit(lambda: _queue(notice.pk), robust=True)


def _queue(notice_id: int) -> None:
    from .tasks import deliver   # the task imports this module

    deliver.delay(notice_id)


def facts(row: Appointment, *, by: str | None = None) -> dict:
    """The appointment at this moment: a later change must not rewrite an email that is still waiting."""
    account = row.account
    return {
        'start_at': row.start_at.isoformat(), 'minutes': row.minutes, 'timezone': row.timezone, 'kind': row.kind,
        'service': row.service_name, 'place': row.place, 'link': row.link, 'team': row.team_name,
        'client_note': row.client_note, 'staff_note': row.staff_note, 'reason': row.cancel_reason,
        'name': row.client_name, 'email': row.client_email, 'phone': row.client_phone, 'status': row.square_status,
        'version': row.square_version, 'by': row.made_by if by is None else by,
        'record_url': zoho.record_url(SOURCE_MAPS[account.module].tab, account.record_id)}


# --- Delivery -----------------------------------------------------------------------------------------

def due(limit: int = 20) -> list[int]:
    """Those the queue lost, those to try again and those whose worker died."""
    now = timezone.now()
    rows = Notice.objects.filter(
        Q(state='pending', next_try_at__isnull=True, created_at__lte=now - timedelta(seconds=30))
        | Q(state__in=WAITING, next_try_at__lte=now))
    return list(rows.values_list('pk', flat=True)[:limit])


def deliver(notice_id: int) -> str:
    now = timezone.now()
    free = Q(state='pending') | Q(state='sending', next_try_at__lte=now)
    lease = now + timedelta(seconds=LEASE_S)
    if not Notice.objects.filter(free, pk=notice_id).update(state='sending', next_try_at=lease):
        return 'skipped'
    notice = Notice.objects.select_related('appointment__account').get(pk=notice_id)
    if notice.appointment.purged_at:
        return _end(notice, 'skipped', 'purged')
    # Appointments are off, maybe only in this service for a minute, or the owner stopped all writes to Zoho.
    if not flags.enabled() or (notice.audience == 'note' and not billing.zoho_writeback()):
        Notice.objects.filter(pk=notice.pk, state='sending').update(
            state='pending', error_code='off', next_try_at=now + timedelta(seconds=GATE_S))
        return 'waiting'
    if notice.error_code == 'off' and notice.audience != 'note' and _start(notice) <= now:
        return _end(notice, 'skipped', 'off')   # it waited so long that it is only confusing now
    if notice.audience != 'note' and notice.event != 'canceled' and _start(notice) <= now:
        return _give_up(notice, notice.attempts, 'too_late')
    try:
        code = DELIVERIES[notice.audience](notice)
    except Exception as exc:   # mail provider, Square or Zoho; the same email twice only repeats one calendar event
        return _again(notice, getattr(exc, 'code', '') or type(exc).__name__)
    return _end(notice, 'skipped' if code else 'sent', code)


def _end(notice: Notice, state: str, code: str = '') -> str:
    Notice.objects.filter(pk=notice.pk).update(state=state, error_code=str(code)[:60], next_try_at=None,
                                               sent_at=timezone.now() if state == 'sent' else None)
    return state


def _again(notice: Notice, code: str) -> str:
    """Only a notice that is still wanted: a change may have replaced it while it was being sent."""
    attempts, code = notice.attempts + 1, str(code)[:60]
    logger.warning('booking_notice_failed id=%s audience=%s code=%s attempt=%s', notice.pk, notice.audience, code,
                   attempts)
    if attempts > len(RETRY_S):
        return _give_up(notice, attempts, code)
    next_try, limit = timezone.now() + timedelta(seconds=RETRY_S[attempts - 1]), _start(notice) - TOO_LATE
    if notice.audience != 'note' and next_try > limit > notice.created_at - TOO_LATE:
        return _give_up(notice, attempts, code)
    Notice.objects.filter(pk=notice.pk, state='sending').update(state='pending', attempts=attempts, error_code=code,
                                                                next_try_at=next_try)
    return 'retry'


def _give_up(notice: Notice, attempts: int, code: str) -> str:
    if Notice.objects.filter(pk=notice.pk, state='sending').update(state='failed', attempts=attempts, error_code=code,
                                                                   next_try_at=None):
        alert_ops('booking_notice_failed', str(notice.pk), 'Appointments: a message could not be delivered',
                  f'{notice.appointment.ref}: the {notice.audience} message "{notice.event}" was not delivered ('
                  f'{code}, {attempts} tries). Tell them by phone. {notice.facts.get("record_url", "")}')
    return 'failed'


def _start(notice: Notice) -> datetime:
    return parse_datetime(notice.facts['start_at'])


def _client(notice: Notice) -> str:
    if not notice.facts.get('email'):
        return 'no_email'
    mail.to_client(notice).send()
    return ''


def _staff(notice: Notice) -> str:
    """'' when sent. Square knows the address of the person."""
    try:
        member = square_client('read', tries=2).get_team_member(notice.team_id)
    except SquareError as exc:
        raise ConnectionError(exc.code) from None
    if member is None or not member.active or not member.email:
        return 'no_email'
    mail.to_staff(notice, member.email).send()
    return ''


def _note(notice: Notice) -> str:
    account, port = notice.appointment.account, get_port()
    title = messages.note_title(notice)
    if any(str(row.get('Note_Title') or '') == title for row in port.list_notes(account.module, account.record_id)):
        return ''
    port.add_note(account.module, account.record_id, title, messages.note_text(notice))
    return ''


DELIVERIES = {'client': _client, 'staff': _staff, 'note': _note}

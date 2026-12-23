"""Celery tasks of the appointments. The tick heals what a lost answer, event or queue message left behind."""

import logging
from datetime import timedelta

from celery import shared_task
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from billing import flags as billing
from billing.square.client import circuit_is_open
from billing.square.types import SquareError
from crm.alerts import alert_ops

from . import engine, flags, notices, zoho_sync
from .models import ACTIVE, IN_FLIGHT, Appointment

logger = logging.getLogger(__name__)

TICK_KEY = 'booking:tick'
BATCH = 10
READ_EVERY = timedelta(hours=6)
KEEP = timedelta(days=180)


@shared_task(name='booking.tasks.deliver', soft_time_limit=80, time_limit=90)
def deliver(notice_id: int) -> str:
    return notices.deliver(notice_id)


@shared_task(name='booking.tasks.write_record', soft_time_limit=50, time_limit=60)
def write_record(account_id: int) -> str:
    return zoho_sync.write(account_id) if flags.enabled() else 'skipped'


@shared_task(name='booking.tasks.tick', soft_time_limit=100, time_limit=110)
def tick() -> str:
    if not flags.live():
        return 'skipped'
    if not cache.add(TICK_KEY, 1, 110):
        return 'busy'
    try:
        for notice_id in notices.due():
            deliver.delay(notice_id)
        zoho_sync.mark_passed()
        for account_id in zoho_sync.due():
            write_record.delay(account_id)
        _settle()
        _changes()
        _read_again()
    finally:
        cache.delete(TICK_KEY)
    return 'done'


def _each(rows, work) -> None:
    for row in rows[:BATCH]:
        if circuit_is_open():
            return
        try:
            work(row)
        except SquareError as exc:
            logger.warning('booking_tick_failed ref=%s code=%s', row.ref, exc.code)
        except Exception as exc:   # one bad row must not stop the others
            logger.exception('booking_tick_crashed ref=%s', row.ref)
            alert_ops('booking_tick', row.ref, 'Appointments: one could not be checked',
                      f'{row.ref}: {type(exc).__name__}')


def _mine():
    return Appointment.objects.filter(environment=billing.environment()).select_related('account')


def _settle() -> None:
    _each(_mine().filter(stage__in=IN_FLIGHT, next_try_at__lte=timezone.now()).order_by('pk'), engine.settle)


def _changes() -> None:
    """A move or a cancel whose answer was lost."""
    late = timezone.now() - engine.CHANGE_WAIT
    _each(_mine().exclude(change_op='').filter(change_at__lt=late).order_by('change_at'),
          lambda row: engine.sync(row.square_booking_id))


def _read_again() -> None:
    """A webhook that never came: every coming appointment is read four times a day."""
    now = timezone.now()
    rows = _mine().filter(Q(last_synced_at__isnull=True) | Q(last_synced_at__lt=now - READ_EVERY), stage='booked',
                          square_status__in=ACTIVE, start_at__gt=now - timedelta(days=2))
    _each(rows.order_by('last_synced_at'), lambda row: engine.sync(row.square_booking_id))


@shared_task(name='booking.tasks.purge', soft_time_limit=100, time_limit=110)
def purge() -> int:
    """Half a year after the appointment our copy of the client data goes; Square and Zoho have their own."""
    old = Appointment.objects.filter(start_at__lt=timezone.now() - KEEP, purged_at__isnull=True)
    count = 0
    for row in old.order_by('pk')[:500]:
        row.notices.all().delete()
        row.client_name = row.client_email = row.client_phone = row.link = row.client_note = row.staff_note = ''
        row.cancel_reason, row.body, row.change, row.purged_at = '', {}, {}, timezone.now()
        if row.kind == 'mobile':
            row.place = row.square_place = ''
        row.save()
        count += 1
    return count

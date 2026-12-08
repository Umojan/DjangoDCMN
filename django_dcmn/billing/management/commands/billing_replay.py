"""Run webhook events again, or read one invoice from Square again (DESIGN §4.2).

    manage.py billing_replay --event <event_id>
    manage.py billing_replay --dead [--since YYYY-MM-DD]
    manage.py billing_replay --since YYYY-MM-DD          every finished event since that day
    manage.py billing_replay --invoice INV-0B5C6A8E

An event is only a pointer: it makes Django read Square again, so a replay can not bring old data back.
"""

from datetime import datetime, time

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from billing import flags, sync
from billing.models import Invoice, SquareEvent
from billing.square.types import SquareError
from billing.tasks import apply_square_event

FINISHED = ('done', 'ignored', 'dead', 'retry')


class Command(BaseCommand):
    help = 'Replay Square webhook events, or sync one invoice again (DESIGN §4.2).'

    def add_arguments(self, parser):
        parser.add_argument('--event', metavar='EVENT_ID', help='one event, by its Square id')
        parser.add_argument('--dead', action='store_true', help='the events that gave up')
        parser.add_argument('--since', metavar='YYYY-MM-DD', help='events received on or after this day')
        parser.add_argument('--invoice', metavar='REF', help='one invoice, by our reference')

    def handle(self, *args, event=None, dead=False, since=None, invoice=None, **options):
        if sum(bool(choice) for choice in (event, dead or since, invoice)) != 1:
            raise CommandError('Give one of --event, --dead, --since or --invoice.')
        if flags.effective_mode() == 'off':
            raise CommandError('INVOICES_ENABLED is off: nothing would run. Nothing was changed.')
        if invoice:
            self._invoice(invoice)
            return
        events = SquareEvent.objects.filter(environment=flags.environment())
        if event:
            events = events.filter(event_id=event)
        else:
            events = events.filter(state__in=('dead',) if dead else FINISHED)
            if since:
                events = events.filter(received_at__gte=_day(since))
        now = timezone.now()
        ids = [row.pk for row in events.order_by('received_at') if row.lease_until is None or row.lease_until < now]
        with transaction.atomic():
            SquareEvent.objects.filter(pk__in=ids).update(
                state='new', attempts=0, next_at=None, lease_until=None, error_code='', finished_at=None)
            for event_id in ids:
                transaction.on_commit(lambda event_id=event_id: apply_square_event.delay(event_id))
        self.stdout.write(self.style.SUCCESS(f'replayed {len(ids)} event(s)'))

    def _invoice(self, ref: str):
        row = Invoice.objects.filter(environment=flags.environment(), ref=ref).first()
        if row is None or not row.square_invoice_id:
            raise CommandError(f'{ref} is not an invoice in Square.')
        try:
            synced = sync.sync_invoice(row.square_invoice_id, reason='replay')
        except SquareError as exc:
            raise CommandError(f'Square: {exc.code}') from None
        if synced is None:
            raise CommandError(f'{ref} was not found in Square.')
        self.stdout.write(self.style.SUCCESS(
            f'{synced.ref} {synced.stage} {synced.square_status or "-"} version {synced.square_version}'))


def _day(text: str) -> datetime:
    try:
        day = datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        raise CommandError('--since must be YYYY-MM-DD') from None
    return timezone.make_aware(datetime.combine(day, time.min))

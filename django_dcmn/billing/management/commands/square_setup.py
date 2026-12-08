"""The one webhook subscription of ours in Square (DESIGN §8.4). Never run by a deploy.

    manage.py square_setup                                    plan only
    manage.py square_setup --apply --confirm production       create it or bring it up to date
    manage.py square_setup --disable --confirm sandbox        set it to enabled=false

`--confirm` must be the word of SQUARE_ENVIRONMENT. Ours is found by its name; a foreign subscription is never
touched. The signature key is never printed, though Square returns it.
"""

import uuid

from django.core.management.base import BaseCommand, CommandError

from billing import checks, flags
from billing.messages import checks as messages
from billing.square import transport
from billing.square.client import SquareClient, client
from billing.square.types import SquareError, SquareTransient

NAME = 'DCMN invoices'


class Command(BaseCommand):
    help = 'Plan (default), create, update or disable our Square webhook subscription (DESIGN §8.4).'

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument('--apply', action='store_true', help='create or update the subscription')
        mode.add_argument('--disable', action='store_true', help='disable our subscription')
        parser.add_argument('--confirm', choices=('sandbox', 'production'), help='must equal SQUARE_ENVIRONMENT')

    def handle(self, *args, apply=False, disable=False, confirm=None, **options):
        environment = flags.environment()
        if (apply or disable) and (not environment or confirm != environment):
            raise CommandError(messages.SETUP_CONFIRM.format(environment=environment or 'sandbox or production'))
        square = client('ops')
        try:
            subscriptions = square.list_subscriptions()
            ours = [item for item in subscriptions if item.get('name') == NAME]
            if disable:
                self._disable(square, [item for item in ours if item.get('enabled')])
            else:
                self._set_up(square, ours, subscriptions, apply)
        except SquareTransient as exc:
            raise CommandError(messages.SETUP_UNKNOWN.format(code=exc.code)) from None
        except SquareError as exc:
            raise CommandError(messages.SETUP_FAILED.format(code=exc.code)) from None

    def _disable(self, square: SquareClient, ours: list[dict]):
        if not ours:
            self.stdout.write(messages.SETUP_NONE_ENABLED)
        for item in ours:
            square.update_subscription(item['id'], {'subscription': {'enabled': False}})
            self.stdout.write(messages.SETUP_DISABLED.format(id=_tail(item)))

    def _set_up(self, square: SquareClient, ours: list[dict], subscriptions: list[dict], apply: bool):
        if not checks.webhook_url_ok():
            raise CommandError(messages.URL_BAD.format(path=checks.webhook_path()))
        if len(ours) > 1:
            raise CommandError(messages.SETUP_SEVERAL)
        for item in checks.enabled_on_our_url(subscriptions):
            if item not in ours:
                raise CommandError(messages.SETUP_FOREIGN.format(id=_tail(item)))
        wanted = {'enabled': True, 'event_types': list(checks.EVENT_TYPES), 'notification_url': flags.webhook_url(),
                  'api_version': transport.SQUARE_VERSION}
        changed = [name for name, value in wanted.items() if not ours or _value(ours[0].get(name)) != _value(value)]
        if not ours:
            self.stdout.write(messages.SETUP_CREATE.format(
                url=flags.webhook_url(), count=len(checks.EVENT_TYPES), version=transport.SQUARE_VERSION))
        elif changed:
            self.stdout.write(messages.SETUP_UPDATE.format(id=_tail(ours[0]), fields=', '.join(changed)))
        else:
            self.stdout.write(messages.SETUP_NOTHING.format(id=_tail(ours[0])))
        if not apply:
            self.stdout.write(messages.SETUP_PLAN.format(environment=flags.environment()))
            return
        if not ours:
            item = square.create_subscription({'idempotency_key': str(uuid.uuid4()),
                                               'subscription': {'name': NAME, **wanted}})
        elif changed:
            item = square.update_subscription(ours[0]['id'], {
                'subscription': {name: wanted[name] for name in changed}})
        else:
            item = ours[0]
        self.stdout.write(self.style.SUCCESS(messages.SETUP_READY.format(id=_tail(item))))


def _tail(item: dict) -> str:
    return str(item.get('id') or '')[-6:]


def _value(value):
    return sorted(value) if isinstance(value, list) else value

"""Is Square ready (DESIGN §8.3)? Reads only; works in every mode, also while invoices are off.

    manage.py square_check [--json] [--webhook-test]
    manage.py square_check --locations                 id, name, status, currency and timezone of each office

Exit code 1 if any check is FAIL. Nothing printed is secret.
"""

import json
from dataclasses import asdict

from django.core.management.base import BaseCommand, CommandError

from billing import checks
from billing.square.client import client
from billing.square.types import SquareError


class Command(BaseCommand):
    help = 'Check the Square access, the webhook, the Zoho fields and the jobs (DESIGN §8.3).'

    def add_arguments(self, parser):
        parser.add_argument('--json', action='store_true', dest='as_json', help='one JSON list, for logs')
        parser.add_argument('--locations', action='store_true', help='list the Square locations and stop')
        parser.add_argument('--webhook-test', action='store_true',
                            help='ask Square to send a test event and wait 15 s for it')

    def handle(self, *args, as_json=False, locations=False, webhook_test=False, **options):
        if locations:
            self._locations(as_json)
            return
        found = checks.run_checks(webhook_test=webhook_test)
        if as_json:
            self.stdout.write(json.dumps([asdict(check) for check in found]))
        else:
            for check in found:
                self.stdout.write(f'{check.state} {check.name} {check.code}: {check.hint}')
        failed = sum(check.state == 'FAIL' for check in found)
        if failed:
            raise CommandError(f'{failed} of {len(found)} checks failed', returncode=1)

    def _locations(self, as_json: bool):
        try:
            found = client('ops').list_locations()
        except SquareError as exc:
            raise CommandError(f'Square: {exc.code}', returncode=1) from None
        rows = [{name: getattr(item, name) for name in ('id', 'name', 'status', 'currency', 'timezone')}
                for item in found]
        if as_json:
            self.stdout.write(json.dumps(rows))
        else:
            for row in rows:
                self.stdout.write(' · '.join(row.values()))

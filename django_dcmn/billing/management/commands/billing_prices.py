"""The price list as a file (DESIGN §8.5).

    manage.py billing_prices --load billing/data/price_seed.json            plan
    manage.py billing_prices --load billing/data/price_seed.json --apply    create and update the items
    manage.py billing_prices --export                                       CSV on stdout

A loaded item is never approved, and an approved one is never changed: prices are approved in the admin.
"""

import csv
import json
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from billing import audit
from billing.models import PriceItem

FIELDS = ('code', 'service_key', 'kind', 'name', 'unit_label', 'amount_cents', 'min_cents', 'max_cents',
          'discountable', 'suggest_for', 'active', 'source_note', 'valid_from', 'valid_to', 'sort')
EXPORT = (*FIELDS, 'approved', 'approved_on', 'approval_note', 'version')
MONEY = ('kind', 'amount_cents', 'min_cents', 'max_cents')   # what the audit keeps
KINDS = ('service', 'gov_fee', 'embassy_fee', 'shipping', 'other')


class Command(BaseCommand):
    help = 'Load the price list as unapproved items, or export it (DESIGN §8.5).'

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument('--load', metavar='FILE', help='a JSON list of price items')
        mode.add_argument('--export', action='store_true', help='all items as CSV')
        parser.add_argument('--apply', action='store_true', help='with --load: write (default: plan only)')

    def handle(self, *args, load=None, export=False, apply=False, **options):
        if export:
            self._export()
            return
        rows = _read(load)
        with transaction.atomic():
            counts = {'created': 0, 'changed': 0, 'same': 0, 'kept': 0}
            for row in rows:
                counts[self._load(row, apply)] += 1
        summary = ', '.join(f'{name} {count}' for name, count in counts.items())
        self.stdout.write(summary if apply else f'plan only, nothing was written: {summary}')

    def _load(self, row: dict, apply: bool) -> str:
        item = PriceItem.objects.select_for_update().filter(code=row['code']).first()
        if item is not None and item.approved:
            self.stdout.write(f'kept {item.code}: approved')
            return 'kept'
        created = item is None
        item = item or PriceItem(code=row['code'])
        before = {name: getattr(item, name) for name in FIELDS}
        for name, value in row.items():
            setattr(item, name, value)
        try:
            item.full_clean()   # dates become dates
        except ValidationError as exc:
            raise CommandError(f'{row["code"]}: {"; ".join(exc.messages)}. Nothing was written.') from None
        after = {name: getattr(item, name) for name in FIELDS}
        changed = [name for name in FIELDS if before[name] != after[name]]
        if not created and not changed:
            return 'same'
        self.stdout.write(f'new {item.code}' if created else f'change {item.code}: {", ".join(changed)}')
        if apply:
            if not created:
                item.version += 1
            item.save()
            money = [name for name in MONEY if created or name in changed]
            if money:
                audit.record('price_changed', caller='system', actor=audit.SYSTEM, data={
                    'code': item.code, 'version': item.version,
                    'before': {} if created else {name: before[name] for name in money},
                    'after': {name: after[name] for name in money}})
        return 'created' if created else 'changed'

    def _export(self):
        writer = csv.writer(self.stdout, lineterminator='\n')
        writer.writerow(EXPORT)
        for item in PriceItem.objects.order_by('sort', 'code'):
            writer.writerow(['' if (value := getattr(item, name)) is None else value for name in EXPORT])


def _read(path: str) -> list[dict]:
    try:
        rows = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise CommandError(f'{path} can not be read: {type(exc).__name__}') from None
    if not isinstance(rows, list) or not all(isinstance(row, dict) and row.get('code') for row in rows):
        raise CommandError('The file must be a list of items with a code.')
    codes = [row['code'] for row in rows]
    if len(set(codes)) != len(codes):
        raise CommandError('A code is in the file twice.')
    for row in rows:
        if row.get('approved'):
            raise CommandError(f'{row["code"]}: a file can not approve a price.')
        unknown = set(row) - {*FIELDS, 'approved'}
        if unknown:
            raise CommandError(f'{row["code"]}: unknown fields {", ".join(sorted(unknown))}')
        if row.get('kind', 'service') not in KINDS:
            raise CommandError(f'{row["code"]}: unknown kind')
        for name in ('amount_cents', 'min_cents', 'max_cents'):   # 12500.5 and true are not cents
            if row.get(name) is not None and (type(row[name]) is not int or row[name] <= 0):
                raise CommandError(f'{row["code"]}: {name} must be whole cents')
        if row.get('kind', 'service') == 'service' and row.get('amount_cents') is None:
            raise CommandError(f'{row["code"]}: a service needs an amount')
    return [{name: value for name, value in row.items() if name != 'approved'} for row in rows]

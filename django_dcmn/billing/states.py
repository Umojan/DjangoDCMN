"""Stages of an invoice: the only code that changes one (DESIGN §2.3)."""

from collections.abc import Collection
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import F, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from . import audit
from .models import IN_FLIGHT_STAGES, Invoice

IN_FLIGHT: frozenset[str] = frozenset(IN_FLIGHT_STAGES)
MOVES: dict[str, frozenset[str]] = {
    'building': frozenset({'queued', 'dry_run', 'discarded'}),
    'queued': frozenset({'sending', 'building'}),
    'sending': frozenset({'building', 'cleanup', 'published', 'unknown'}),
    'unknown': frozenset({'published', 'cleanup', 'building'}),
    'cleanup': frozenset({'building'}),
}
# Nothing of a try survives in the draft: new Square objects, a new scan and a new Review for the next one.
_FREE = {'lease_until': None, 'lease_token': '', 'next_attempt_at': None, 'attempts': 0}
_BACK_TO_DRAFT = {
    **_FREE, 'square_customer_id': '', 'square_order_id': '', 'square_invoice_id': '', 'square_version': None,
    'square_status': '', 'scan_id': None, 'fingerprint': '', 'gates': {}, 'window_ends_at': None,
    'precheck_at': None, 'closed_at': None,
}


CHOOSE_AGAIN = ('scan_changed', 'customer_changed')   # what the manager saw of the Square profiles is old


class StageConflict(Exception):
    """The invoice is not in one of the expected stages, or the move is not allowed."""


def move(invoice: Invoice, to: str, *, expected: Collection[str], **fields) -> Invoice:
    """One conditional UPDATE of the stage and `fields`; the invoice is read again. A move to queued adds one to the
    generation; a move to building clears the Square ids and adds one to the revision."""
    expected = set(expected)
    if not expected or any(to not in MOVES.get(stage, ()) for stage in expected):
        raise StageConflict(f'{sorted(expected)} -> {to} is not allowed')
    values: dict[str, Any] = {}
    if to == 'queued':
        values = {'generation': F('generation') + 1, 'return_code': ''}
    elif to == 'building':
        values = {**_BACK_TO_DRAFT, 'revision': F('revision') + 1}
    elif to == 'published':
        values = {**_FREE, 'published_at': Coalesce('published_at', Value(timezone.now()))}
    elif to in ('discarded', 'dry_run'):
        values = {'closed_at': timezone.now()}
    rows = Invoice.objects.filter(pk=invoice.pk, source='dcmn', stage__in=expected)
    values |= {'stage': to, 'updated_at': timezone.now()} | fields
    with transaction.atomic():
        try:
            with transaction.atomic():
                changed = rows.update(**values)
        except IntegrityError:
            if to != 'building':
                raise
            # billing_one_draft: the same person opened another draft meanwhile. Nothing of that one is in Square.
            _discard_other_drafts(invoice)
            changed = rows.update(**values)
    if not changed:
        raise StageConflict(f'{invoice.ref} is not in {sorted(expected)}')
    invoice.refresh_from_db()
    return invoice


def _discard_other_drafts(invoice: Invoice) -> None:
    others = Invoice.objects.filter(account=invoice.account_id, owner=invoice.owner_id, stage='building',
                                    source='dcmn').exclude(pk=invoice.pk)
    for other in others:
        move(other, 'discarded', expected={'building'})
        audit.record('discarded', caller='system', actor=audit.SYSTEM, invoice=other,
                     data={'code': 'returned_draft_wins'})


def choose_again(choice: dict) -> dict:
    """The stored customer choice without its customer: a profile with a new warning is never preselected."""
    return {**choice, 'customer_id': '', 'checked': False} if choice else {}


def return_to_draft(invoice: Invoice, code: str) -> Invoice:   # to building or cleanup
    """To cleanup while a Square DRAFT exists, else to building (from cleanup too: the caller has removed the DRAFT).
    Audits `returned` once, when the try fails."""
    invoice.refresh_from_db()
    stage = invoice.stage
    if stage not in IN_FLIGHT:
        raise StageConflict(f'{invoice.ref} is {stage}')
    if stage == 'cleanup':
        return move(invoice, 'building', expected={'cleanup'}, return_code=invoice.return_code or code)
    to, fields = 'building', {}
    if invoice.square_invoice_id:
        to, fields = 'cleanup', {**_FREE, 'next_attempt_at': timezone.now()}
    with transaction.atomic():
        if code in CHOOSE_AGAIN:
            fields['customer_choice'] = choose_again(invoice.customer_choice)
        move(invoice, to, expected={stage}, return_code=code, **fields)
        audit.record('returned', caller='system', actor=audit.SYSTEM, invoice=invoice,
                     data={'code': code, 'from': stage, 'to': to, 'generation': invoice.generation})
    return invoice


def promote(invoice: Invoice, *, reason: str) -> Invoice:   # any stage -> published
    """Square shows this invoice of ours as more than a DRAFT, so it is published whatever we thought."""
    from crm.alerts import alert_ops

    with transaction.atomic():
        locked = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if locked.source != 'dcmn':
            raise StageConflict(f'{locked.ref} was made by hand')
        stage = locked.stage
        if stage != 'published':
            Invoice.objects.filter(pk=locked.pk).update(
                **_FREE, stage='published', mode='live', closed_at=None, updated_at=timezone.now(),
                published_at=Coalesce('published_at', Value(timezone.now())))
            audit.record('promoted_by_sync', caller='system', actor=audit.SYSTEM, invoice=locked,
                         data={'reason': reason, 'from': stage})
            if stage != 'sending':
                transaction.on_commit(lambda: alert_ops(
                    'billing_promoted', locked.ref,
                    f'Square invoices: {locked.ref} was {stage}, Square shows it as sent',
                    f'{locked.ref} was {stage} in DCMN and is a real invoice in Square (reason: {reason}). '
                    'It is published now and counts on its record. Check it in the admin.'))
    invoice.refresh_from_db()
    return invoice

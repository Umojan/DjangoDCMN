"""Relations, decisions, fingerprint, attach and detach (DESIGN §2.7, §2.9)."""

import copy
import hashlib
import json
import uuid
from collections.abc import Collection
from datetime import date
from typing import Literal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import audit, locks
from .errors import ConfirmRefused
from .models import IN_FLIGHT_STAGES, Invoice, InvoiceDecision, OrderAccount
from .status import money_class
from .types import Actor

DECISIONS = {'same': 'this', 'not': 'other'}


def relation(invoice: Invoice, account: OrderAccount, family: Collection[int], decisions: dict[int, str]) -> str:
    """'this', 'loose' or 'other'. `family` holds account ids (record, parent quote, child orders), `decisions` the
    choices of this record by invoice id. An empty contact id or hash never matches."""
    home = invoice.account
    if home is not None and (home.pk == account.pk or (home.pk in family and home.kind != 'contact')):
        return 'this'
    if invoice.pk in decisions:
        return DECISIONS[decisions[invoice.pk]]
    if invoice.not_an_order:
        return 'other'
    if home is None:
        return 'loose'
    if home.kind in ('contact', 'quote') and _same_client(invoice, home, account):
        return 'loose'
    if account.kind in ('contact', 'quote'):
        return 'loose'
    return 'other'


def _same_client(invoice: Invoice, home: OrderAccount, account: OrderAccount) -> bool:
    contacts = {home.zoho_contact_id, invoice.zoho_contact_id, home.record_id if home.kind == 'contact' else ''}
    hashes = {home.email_hash, invoice.email_hash, invoice.phone_hash}
    return bool((account.zoho_contact_id and account.zoho_contact_id in contacts)
                or (account.email_hash and account.email_hash in hashes))


def needs_decision(invoice: Invoice, rel: str, today: date) -> bool:
    return rel == 'loose' and money_class(invoice, today=today) in ('open', 'paid')


def fingerprint(*, rows, undecided, inflight, customers, paid_hint: bool) -> str:
    """`rows`: (square invoice id, class) pairs; the others: ids. The order of any of them does not matter."""
    facts = {'rows': sorted([str(square_id), str(kind)] for square_id, kind in rows),
             'undecided': sorted(map(str, undecided)), 'inflight': sorted(map(str, inflight)),
             'customers': sorted(set(map(str, customers))), 'paid_hint': bool(paid_hint)}
    return hashlib.sha256(json.dumps(facts, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def blocking_in_flight(account: OrderAccount, *, family, contact_id: str, email_hash: str,
                       exclude: Invoice | None) -> list[Invoice]:
    """Live sends of this record's family, or of the same contact or email (the phone hash for a recipient without an
    email) that are not another order's."""
    family = {getattr(member, 'pk', member) for member in family} | {account.pk}
    same = Q(account__in=family)
    if contact_id:
        same |= Q(zoho_contact_id=contact_id)
    if email_hash:
        same |= Q(email_hash=email_hash) | Q(phone_hash=email_hash)
    found = Invoice.objects.filter(same, environment=account.environment, source='dcmn', mode='live',
                                   stage__in=IN_FLIGHT_STAGES).select_related('account').order_by('pk')
    if exclude is not None:
        found = found.exclude(pk=exclude.pk)
    # The home of the invoice is a quote or Contact of the recipient even when this record has no contact or email.
    client = copy.copy(account)
    client.zoho_contact_id = contact_id or account.zoho_contact_id
    client.email_hash = email_hash or account.email_hash
    decisions = decisions_of(account)
    return [invoice for invoice in found if relation(invoice, client, family, decisions) in ('this', 'loose')]


def decisions_of(account: OrderAccount) -> dict[int, str]:
    return dict(InvoiceDecision.objects.filter(account=account).values_list('invoice_id', 'decision'))


# --- Where an invoice counts ------------------------------------------------------------------------

def may_attach(invoice: Invoice, account: OrderAccount) -> bool:
    """Hand-made and on no record: anywhere. Ours: from a Contact to an order or quote, from a quote to an order."""
    if invoice.environment != account.environment or invoice.account_id == account.pk:
        return False
    if invoice.source == 'square_manual':
        return invoice.account_id is None
    if invoice.stage != 'published' or invoice.account is None:
        return False
    return account.kind in {'contact': ('order', 'quote'), 'quote': ('order',)}.get(invoice.account.kind, ())


def attach(invoice: Invoice, account: OrderAccount, *, actor: Actor) -> None:
    """ConfirmRefused('attach_refused') when the invoice counts elsewhere by now."""
    with transaction.atomic():
        row = _locked(invoice, account)
        if row.account_id != invoice.account_id or not may_attach(row, account):
            raise ConfirmRefused('attach_refused')
        old = row.account
        _put_on(row, account)
        row.not_an_order = False
        row.save(update_fields=['account', 'is_extra', 'not_an_order', 'updated_at'])
        _moved('attached', row, old, account, note_on=row, actor=actor)
    invoice.refresh_from_db()


def detach(invoice: Invoice, *, actor: Actor) -> None:
    """Ours goes back to the Contact or quote it came from, a hand-made one to no record. The record it leaves
    remembers "not for this order"."""
    old = invoice.account
    if old is None or (invoice.source == 'dcmn' and invoice.origin_account_id in (None, old.pk)):
        raise ConfirmRefused('detach_refused')
    target = invoice.origin_account if invoice.source == 'dcmn' else None
    with transaction.atomic():
        row = _locked(invoice, old, target)
        if row.account_id != old.pk or (row.source == 'dcmn' and row.stage != 'published'):
            raise ConfirmRefused('detach_refused')
        note_on = copy.copy(row)
        _put_on(row, target)
        row.save(update_fields=['account', 'is_extra', 'updated_at'])
        _store_decision(old, row, 'not', actor)
        _moved('detached', row, old, target, note_on=note_on, actor=actor)
    invoice.refresh_from_db()


def decide(account: OrderAccount, choices: dict[str, Literal['same', 'not']], *, actor: Actor) -> None:
    """Stores the choices (by invoice public id) of this record; "same" also attaches when that is possible."""
    if not choices:
        return
    try:
        choices = {str(uuid.UUID(str(public_id))): choice for public_id, choice in choices.items()}
    except ValueError:
        raise ConfirmRefused('need_decision') from None
    with transaction.atomic():
        found = {str(invoice.public_id): invoice for invoice in Invoice.objects.select_related('account').filter(
            public_id__in=choices, environment=account.environment)}
        moving = [found[public_id] for public_id, choice in choices.items()
                  if choice == 'same' and public_id in found]
        locks.hold(locks.keys_for([account, *(invoice.account for invoice in moving if invoice.account)]))
        for public_id in sorted(choices):
            invoice, choice = found.get(public_id), choices[public_id]
            if invoice is None or choice not in DECISIONS:
                raise ConfirmRefused('need_decision')
            _store_decision(account, invoice, choice, actor)
            audit.record('decided', caller=audit.caller_of(actor), actor=actor, invoice=invoice, account=account,
                         data={'decision': choice})
            if choice == 'same' and may_attach(invoice, account):
                attach(invoice, account, actor=actor)


def _locked(invoice: Invoice, *accounts: OrderAccount | None) -> Invoice:
    locks.hold(locks.keys_for(account for account in (*accounts, invoice.account) if account is not None))
    return Invoice.objects.select_for_update().get(pk=invoice.pk)


def _put_on(invoice: Invoice, account: OrderAccount | None) -> None:
    """An open invoice that meets an open one on its new record is an extra charge (billing_one_open_primary)."""
    invoice.account = account
    if account is not None and invoice.is_open and Invoice.objects.filter(
            account=account, is_open=True, is_extra=False, mode='live').exclude(pk=invoice.pk).exists():
        invoice.is_extra = True


def _store_decision(account: OrderAccount, invoice: Invoice, choice: str, actor: Actor) -> None:
    user_id = actor.get('staff_user_id')
    if user_id is not None and not get_user_model().objects.filter(pk=user_id).exists():
        user_id = None
    InvoiceDecision.objects.update_or_create(
        account=account, invoice=invoice, defaults={'decision': choice, 'by_id': user_id, 'at': timezone.now()})


def _moved(event: str, invoice: Invoice, old: OrderAccount | None, new: OrderAccount | None, *, note_on: Invoice,
           actor: Actor) -> None:
    from . import notes, zoho_sync

    audit.record(event, caller=audit.caller_of(actor), actor=actor, invoice=invoice, account=new or old,
                 data={'from': str(old) if old else '', 'to': str(new) if new else '', 'is_extra': invoice.is_extra})
    zoho_sync.mark_dirty([account for account in (old, new) if account is not None])   # and their parent quotes
    notes.note(note_on, event)   # an outbox row of this transaction

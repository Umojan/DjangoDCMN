"""Drafts of the panel (DESIGN §1.12)."""

import uuid
from collections.abc import Sequence
from dataclasses import asdict, replace

from django.core.exceptions import ValidationError
from django.core.validators import EmailValidator
from django.db import transaction

from quotes.antispam import pii_hash
from quotes.validation import clean_text, parse_phone, short_text

from . import audit, limits, pricing, states
from .errors import ConfirmRefused
from .models import IN_FLIGHT_STAGES, DiscountRule, Invoice, InvoiceLine, OrderAccount
from .pricing import LineInput, Quote
from .sources import SourceRecord
from .titles import TITLES, default_title
from .types import Actor, CustomerChoice, ExtraConfirm, PaymentInput, Recipient, RecipientInput, Role

EMAIL_MAX = 254
REASON_MIN, REASON_MAX = 3, 200
DELIVERIES = ('email', 'link')
_validate_email = EmailValidator()


# --- Who pays ---------------------------------------------------------------------------------------

def normalise(recipient: RecipientInput) -> Recipient:
    """Trimmed and lowercased email, E.164 phone (US default). A bad phone stays in `phone_raw` only and stops
    nothing; a bad email does."""
    email, phone_raw = clean_text(recipient.email).lower(), short_text(recipient.phone, 40)
    problems = []
    if email and not _is_email(email):
        problems.append('bad_email')
        email = ''
    phone = parse_phone(phone_raw)['phone_e164'] if phone_raw else ''
    if phone_raw and not phone:
        problems.append('bad_phone')
    if not email and not phone:
        problems.append('no_recipient')
    return Recipient(
        name=short_text(recipient.name, 300), email=email, phone_e164=phone, phone_raw=phone_raw,
        email_hash=pii_hash(email), phone_hash=pii_hash(phone), problems=tuple(problems))


def _is_email(value: str) -> bool:
    try:
        _validate_email(value)
    except ValidationError:
        return False
    return len(value) <= EMAIL_MAX


def _recipient_fields(recipient: Recipient) -> dict:
    """`recipient_phone` is E.164 when there is a phone hash, else what was typed (never sent)."""
    return {'recipient_name': recipient.name, 'recipient_email': recipient.email,
            'recipient_phone': recipient.phone_e164 or recipient.phone_raw[:20],
            'email_hash': recipient.email_hash, 'phone_hash': recipient.phone_hash}


def zoho_stamp(source: SourceRecord) -> str:
    """What the Zoho record says now, as hashes: a saved draft sees later that it was corrected."""
    who = normalise(RecipientInput('', source.email, source.phone))
    return f'{who.email_hash} {who.phone_hash}'


# --- One draft per record and login -----------------------------------------------------------------

def open_draft(account: OrderAccount, user, *, source: SourceRecord) -> Invoice:   # get or create
    """ConfirmRefused('in_flight') while an invoice of the same login is being sent on this record: a failed send
    comes back as that person's draft."""
    sending = Invoice.objects.filter(account=account, owner=user, source='dcmn', stage__in=IN_FLIGHT_STAGES).first()
    if sending is not None:
        raise ConfirmRefused('in_flight', {'ref': sending.ref})
    contact_id = source.contact_id or ''
    recipient = normalise(RecipientInput(source.name, source.email, source.phone))
    return Invoice.objects.get_or_create(
        account=account, owner=user, source='dcmn', stage='building',
        defaults={'environment': account.environment, 'origin_account': account, 'zoho_contact_id': contact_id,
                  'party_key': f'zc:{contact_id}' if contact_id else f'rec:{account.module}:{account.record_id}',
                  'title': default_title(account.module), 'zoho_seen': zoho_stamp(source),
                  **_recipient_fields(recipient)})[0]


def find_draft(public_id: str, *, account: OrderAccount, user) -> Invoice | None:
    try:
        key = uuid.UUID(str(public_id))
    except ValueError:
        return None
    return Invoice.objects.filter(public_id=key, account=account, owner=user, source='dcmn',
                                  stage='building').first()


def save(draft: Invoice, *, rev: int, recipient: RecipientInput, choice: CustomerChoice | None,
         lines: Sequence[LineInput], payment: PaymentInput, scan_id: str, extra: ExtraConfirm | None,
         delivery: str | None, role: Role, actor: Actor) -> Quote:   # ConfirmRefused('stale_draft')
    """Stores the form and prices it. Problems of the Quote are those of pricing.py and no_recipient, bad_email,
    bad_title, bad_plan, due_*, bad_discount, discount_reason, extra_reason, bad_delivery, no_email.
    A draft with a problem keeps a total of 0, so it can not be sent (limits.check_amounts)."""
    who = normalise(recipient)
    with transaction.atomic():
        row = Invoice.objects.select_for_update().get(pk=draft.pk)
        if row.stage != 'building' or row.source != 'dcmn' or row.revision != rev:
            raise ConfirmRefused('stale_draft')
        rule = None
        if payment.discount_code:
            rule = DiscountRule.objects.filter(code=payment.discount_code).first()
        quote = pricing.price(lines, discount=rule, discount_amount_cents=payment.discount_cents, plan=payment.plan,
                              role=role, live_check=limits.live_check())
        problems = [*quote.problems, *(code for code in who.problems if code != 'bad_phone'),
                    *_payment_problems(payment, rule)]
        is_extra, reason = False, ''
        if extra is not None and extra.ticked:
            is_extra, reason = True, short_text(extra.reason, REASON_MAX)
            if len(reason) < REASON_MIN:
                problems.append('extra_reason')
        if delivery is not None and delivery not in DELIVERIES:
            problems.append('bad_delivery')
        elif delivery is not None:
            row.delivery = delivery
        if row.delivery == 'email' and not who.email:
            row.delivery = ''
            if delivery == 'email':
                problems.append('no_email')

        for name, value in _recipient_fields(who).items():
            setattr(row, name, value)
        row.customer_choice = asdict(choice) if choice is not None else {}
        if row.location_id != payment.location_id:
            row.location_id, row.timezone = payment.location_id[:64], ''
        row.title = payment.title if payment.title in TITLES else ''
        row.payment_plan = payment.plan if payment.plan in ('full', 'deposit') else ''
        deposit = row.payment_plan == 'deposit'
        row.due_full = None if deposit else payment.due_full
        row.due_deposit = payment.due_deposit if deposit else None
        row.due_balance = payment.due_balance if deposit else None
        row.discount_rule, row.discount_note = rule, short_text(payment.discount_note, 200) if rule else ''
        row.is_extra, row.extra_reason = is_extra, reason
        row.extra_confirmed_by = dict(actor) if is_extra else {}
        row.extra_confirmed_against = []
        row.scan_id, row.fingerprint = _uuid(scan_id), ''
        quote = replace(quote, problems=tuple(problems))
        _store_amounts(row, quote)
        row.revision += 1
        row.save()
        row.lines.all().delete()
        InvoiceLine.objects.bulk_create([
            InvoiceLine(invoice=row, position=position, **asdict(line))
            for position, line in enumerate(quote.lines, start=1)])
    draft.refresh_from_db()
    return quote


def _payment_problems(payment: PaymentInput, rule: DiscountRule | None) -> list[str]:
    problems = []
    if payment.title not in TITLES:
        problems.append('bad_title')
    if payment.plan not in ('full', 'deposit'):
        problems.append('bad_plan')
    else:
        dates = {'due_full': payment.due_full, 'due_deposit': payment.due_deposit, 'due_balance': payment.due_balance}
        # Eastern today; confirm and precheck look again in the time zone of the location.
        problems += pricing.check_due_dates(payment.plan, dates, today=pricing.business_today())
    if payment.discount_code and rule is None:
        problems.append('bad_discount')
    if rule is not None and rule.kind == 'manual' and not short_text(payment.discount_note, 200):
        problems.append('discount_reason')
    return problems


def _store_amounts(row: Invoice, quote: Quote) -> None:
    if quote.problems:
        row.subtotal_cents = row.discount_cents = row.total_cents = 0
        row.deposit_cents = row.balance_cents_planned = 0
        return
    row.subtotal_cents, row.discount_cents, row.total_cents = (
        quote.subtotal_cents, quote.discount_cents, quote.total_cents)
    row.deposit_cents, row.balance_cents_planned = quote.deposit_cents, quote.balance_cents


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def set_delivery(draft: Invoice, *, rev: int, delivery: str) -> Invoice:
    """The choice of the Review screen, for the same revision."""
    if delivery not in DELIVERIES:
        raise ConfirmRefused('stale_draft')
    with transaction.atomic():
        row = Invoice.objects.select_for_update().get(pk=draft.pk)
        if row.stage != 'building' or row.source != 'dcmn' or row.revision != rev:
            raise ConfirmRefused('stale_draft')
        if delivery == 'email' and not row.recipient_email:
            raise ConfirmRefused('no_recipient')
        row.delivery = delivery
        row.save(update_fields=['delivery', 'updated_at'])
    draft.refresh_from_db()
    return draft


def start_over(draft: Invoice, *, actor: Actor) -> None:
    try:
        with transaction.atomic():
            states.move(draft, 'discarded', expected={'building'})
            audit.record('discarded', caller=audit.caller_of(actor), actor=actor, invoice=draft,
                         data={'code': 'start_over'})
    except states.StageConflict:
        raise ConfirmRefused('stale_draft') from None


def line_inputs(invoice: Invoice) -> list[LineInput]:
    return [LineInput(kind=line.kind, quantity=line.quantity, name=line.name, unit_cents=line.unit_cents,
                      note=line.note, price_item_id=line.price_item_id) for line in invoice.lines.all()]


def copy_lines(invoice: Invoice, user) -> Invoice:   # corrected invoice
    """The draft of `user` on the same record with the lines of `invoice`. Its total is 0 until the manager saves it
    once, so today's prices, limits and dates are checked again."""
    if invoice.source != 'dcmn' or invoice.account is None:
        raise ConfirmRefused('other_client')
    with transaction.atomic():
        draft = Invoice.objects.get_or_create(
            account=invoice.account, owner=user, source='dcmn', stage='building',
            defaults={'environment': invoice.environment, 'origin_account': invoice.account})[0]
        draft = Invoice.objects.select_for_update().get(pk=draft.pk)
        for name in ('party_key', 'zoho_contact_id', 'email_hash', 'phone_hash', 'recipient_name', 'recipient_email',
                     'recipient_phone', 'zoho_seen', 'location_id', 'timezone', 'title', 'payment_plan', 'discount_rule',
                     'discount_note'):
            setattr(draft, name, getattr(invoice, name))
        draft.due_full = draft.due_deposit = draft.due_balance = None
        for name, value in pricing.due_dates(draft.payment_plan, today=pricing.business_today()).items():
            setattr(draft, name, value)
        draft.delivery, draft.customer_choice, draft.scan_id, draft.fingerprint = '', {}, None, ''
        draft.is_extra, draft.extra_reason, draft.extra_confirmed_by = False, '', {}
        draft.extra_confirmed_against, draft.return_code = [], ''
        draft.subtotal_cents = draft.discount_cents = draft.total_cents = 0
        draft.deposit_cents = draft.balance_cents_planned = 0
        draft.revision += 1
        draft.save()
        draft.lines.all().delete()
        InvoiceLine.objects.bulk_create([
            InvoiceLine(invoice=draft, position=position, kind=line.kind, price_item_id=line.price_item_id,
                        price_version=line.price_version, name=line.name, note=line.note, quantity=line.quantity,
                        unit_cents=line.unit_cents, total_cents=line.quantity * line.unit_cents,
                        square_uid=f'l{position}')
            for position, line in enumerate(invoice.lines.all(), start=1)])
    return draft

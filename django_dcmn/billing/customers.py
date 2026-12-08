"""Square customer profiles (DESIGN §2.4 step 2, §2.8).

A wrong profile would send a bill to a stranger, so: search first, never follow a merged profile, change nothing
in Square but a missing email or phone, and bind a client to a profile only on proof.
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from crm.api_views import Refusal
from crm.facts import is_test_name
from quotes.antispam import pii_hash

from . import audit, drafts, flags, locks, sources, zoho_sync
from .errors import Returned, WaitAgain
from .models import Invoice, InvoiceStep, OrderAccount, SquareCustomerLink
from .square.client import SquareClient, body_hash, key
from .square.types import (BodyChanged, SquareAuth, SquareConflict, SquareCustomer, SquareError, SquarePermanent,
                           SquareTransient, SquareUnknown)
from .types import ProfileView, Recipient, RecipientInput

NEW = 'new'
NAME_MAX = 300
PHONE_MAX = 10                       # more profiles with one phone than this are not a match
RESERVATION_WAIT_S = 10
ZOHO_WAIT_S = 15
SEARCH_LAG_S = 60                    # a new profile is in the search after that at the latest
SENT_KEY = 'billing:customer_sent:{link_id}'
CLOCK_SKEW = timedelta(seconds=60)
KEY_MAX_AGE = timedelta(hours=20)
SCAN_MAX_AGE = timedelta(minutes=10)


def party_key(contact_id: str | None, module: str, record_id: str) -> str:
    return f'zc:{contact_id}' if contact_id else f'rec:{module}:{record_id}'


def _links():
    return SquareCustomerLink.objects.filter(environment=flags.environment())


def other_parties(customer_id: str, account: OrderAccount) -> list[str]:
    """Who else this profile is linked to. The record and its Contact (which may be set later) are one client."""
    found = set(_links().filter(square_customer_id=customer_id).values_list('party_key', flat=True))
    found -= {party_key(account.zoho_contact_id, account.module, account.record_id)}
    return sorted(found - _records_of(account)) if found else []


def _records_of(account: OrderAccount) -> set[str]:
    """The keys of the records of this client, which may have got their Contact later: this one, its quote or child
    orders (unless they are of another Contact) and the other records of its Contact."""
    contact = account.zoho_contact_id
    mine = [member for member in sources.family_of(account)
            if member.pk == account.pk or not contact or member.zoho_contact_id in ('', contact)]
    if contact:
        mine += OrderAccount.objects.filter(environment=account.environment, zoho_contact_id=contact)
    return {party_key(None, member.module, member.record_id) for member in mine}


def match_hash(recipient: Recipient) -> str:
    return recipient.email_hash or recipient.phone_hash


# --- Search -----------------------------------------------------------------------------------------

def known_ids(party: str, match_hash: str) -> list[str]:
    """Profiles we already know for this party, or made for this email or phone. The primary one first."""
    rows = _links().filter(state='active').exclude(square_customer_id='').order_by('-is_primary', 'pk')
    ids = [link.square_customer_id for link in rows.filter(party_key=party)] if party else []
    if match_hash:
        ids += [link.square_customer_id for link in rows.filter(match_hash=match_hash, origin='created')]
    return list(dict.fromkeys(ids))


def find_profiles(party: str, recipient: Recipient, *, contact_id: str | None,
                  client) -> tuple[list[SquareCustomer], bool]:
    """(profiles, too many share the phone): known links, reference id, exact email, exact phone."""
    found: list[SquareCustomer | None] = [client.get_customer(customer_id)
                                          for customer_id in known_ids(party, match_hash(recipient))]
    if contact_id:
        found += client.search_customers(reference_id=contact_id)
    if recipient.email:
        found += client.search_customers(email=recipient.email)
    by_phone = client.search_customers(phone=recipient.phone_e164) if recipient.phone_e164 else []
    overflow = len(by_phone) > PHONE_MAX
    if not overflow:
        found += by_phone
    return list({profile.id: profile for profile in found if profile is not None}.values()), overflow


def phone_of(profile: SquareCustomer) -> str:
    return drafts.normalise(RecipientInput('', '', profile.phone)).phone_e164


def email_of(profile: SquareCustomer) -> str:
    return profile.email.strip().lower()


def is_proof(profile: SquareCustomer, zoho: Recipient, contact_id: str | None) -> bool:
    """The profile surely is this client: the email or phone of the Zoho record, or the Contact id."""
    return bool((contact_id and profile.reference_id == contact_id)
                or (zoho.email and email_of(profile) == zoho.email)
                or (zoho.phone_e164 and phone_of(profile) == zoho.phone_e164
                    and not (zoho.email and email_of(profile))))   # an office phone with another email proves nothing


def ours(customer_ids) -> set[str]:
    """Those our app created. A profile made by a parallel send is not news for a reviewed invoice."""
    return set(_links().filter(origin='created', square_customer_id__in=list(customer_ids))
               .values_list('square_customer_id', flat=True))


def being_created(profiles: list[SquareCustomer], match_hash: str) -> set[str]:
    """Profiles of a CreateCustomer call whose answer is not known yet."""
    reservation = _links().filter(state='creating', match_hash=match_hash).first() if match_hash else None
    return {profile.id for profile in profiles if reservation and _made_by(profile, reservation)}


def _made_by(profile: SquareCustomer, reservation: SquareCustomerLink) -> bool:
    created = parse_datetime(profile.created_at) if profile.created_at else None
    return (created is not None and created >= reservation.created_at - CLOCK_SKEW
            and reservation.match_hash in (pii_hash(email_of(profile)), pii_hash(phone_of(profile)))
            and (not reservation.zoho_contact_id or profile.reference_id == reservation.zoho_contact_id))


# --- Test only --------------------------------------------------------------------------------------

def test_code(name: str, email: str) -> str:
    """Why this recipient can not be used in test only: 'test_name', 'test_email' or ''. Also for a link: a Square
    profile is made from it."""
    if not flags.test_only():
        return ''
    if not is_test_name(name):
        return 'test_name'
    return 'test_email' if email and email not in flags.test_emails() else ''


def usable(customer_id: str, name: str) -> bool:
    """In test only: a profile with a test name, or one we made."""
    return not flags.test_only() or is_test_name(name) or _links().filter(
        square_customer_id=customer_id, origin='created').exists()


def may_be_another(profile: ProfileView) -> bool:
    """The only profile that was found is not surely this client, so a new one can be asked for."""
    return ('email' not in profile.match or profile.also_other_contact
            or not usable(profile.customer_id, profile.name))


# --- The body (§2.8) --------------------------------------------------------------------------------

def customer_body(recipient: Recipient, *, reference_id: str, key: str) -> dict:
    given, _, family = recipient.name.partition(' ')
    body = {'idempotency_key': key, 'given_name': given[:NAME_MAX], 'family_name': family.strip()[:NAME_MAX],
            'email_address': recipient.email, 'phone_number': recipient.phone_e164, 'reference_id': reference_id}
    return {name: value for name, value in body.items() if value}


# --- Step 2 of the send job -------------------------------------------------------------------------

def recipient_of(invoice: Invoice) -> Recipient:
    """The frozen recipient; a phone that is not valid never leaves the app."""
    return drafts.normalise(RecipientInput(invoice.recipient_name, invoice.recipient_email, invoice.recipient_phone))


def resolve(invoice: Invoice, client: SquareClient,
            before_write: Callable[[], None] = lambda: None) -> SquareCustomer:   # Returned, WaitAgain
    """The profile this invoice is sent to; its id is saved on the invoice. `before_write` runs right before a write
    to Square and may raise."""
    choice = invoice.customer_choice or {}
    customer_id = choice.get('customer_id') or NEW
    zoho = _zoho_recipient(invoice)
    if customer_id == NEW:
        profile = _create(invoice, client, zoho, before_write)
    else:
        profile = _picked(invoice, client, customer_id)
        proof = is_proof(profile, zoho, invoice.zoho_contact_id)   # before we write: our own value proves nothing
        _bind(invoice, profile, proof=proof)
        if proof:
            profile = _complete(invoice, client, profile, zoho, choice, before_write)
    Invoice.objects.filter(pk=invoice.pk).update(square_customer_id=profile.id)
    invoice.square_customer_id = profile.id
    return profile


def _zoho_recipient(invoice: Invoice) -> Recipient:
    """What the Zoho record says now: only that may be added to a profile, and only that is proof."""
    try:
        source = sources.gate(invoice.account.module, invoice.account.record_id)
    except Refusal:   # the precheck of the next run says why
        raise WaitAgain(ZOHO_WAIT_S) from None
    return drafts.normalise(RecipientInput(source.name, source.email, source.phone))


def _picked(invoice: Invoice, client: SquareClient, customer_id: str) -> SquareCustomer:
    links = _links().filter(square_customer_id=customer_id)
    if links.exclude(merged_into='').exists():   # never followed silently
        raise Returned('customer_gone')
    profile = client.get_customer(customer_id)
    if profile is None:
        raise Returned('customer_gone')
    if not usable(customer_id, _name(profile)):
        raise Returned('test_only')
    _audit('customer_picked', invoice, customer_id)
    return profile


def _bind(invoice: Invoice, profile: SquareCustomer, *, proof: bool) -> None:
    """Links the picked profile on proof. Returned when it was linked to another client since the confirm: the manager
    has not seen that warning. One transaction under a lock of the profile, so two clients can not pass together."""
    with transaction.atomic():
        locks.hold([f'cus:{profile.id}'[:120]])
        # Before the links are read: a reservation that becomes active in between is seen there.
        if _made_for_another(profile, invoice.party_key):
            raise WaitAgain(RESERVATION_WAIT_S)
        if set(other_parties(profile.id, invoice.account)) - set((invoice.gates or {}).get('parties', [])):
            raise Returned('customer_changed')
        if proof:
            _link(invoice, profile.id, origin='matched')


def _made_for_another(profile: SquareCustomer, party: str) -> bool:
    """The profile may be the one that the CreateCustomer of another client made and whose answer is not known yet."""
    hashes = [value for value in (pii_hash(email_of(profile)), pii_hash(phone_of(profile))) if value]
    rows = _links().filter(state='creating', match_hash__in=hashes).exclude(party_key=party)
    return any(_made_by(profile, row) for row in rows)


def _name(profile: SquareCustomer) -> str:
    return ' '.join(part for part in (profile.given_name, profile.family_name) if part) or profile.company_name


def _complete(invoice: Invoice, client: SquareClient, profile: SquareCustomer, zoho: Recipient,
              choice: dict, before_write: Callable[[], None]) -> SquareCustomer:
    """Adds a missing email or phone that the Zoho record has. Nothing is ever overwritten."""
    recipient = recipient_of(invoice)
    change = {}
    if choice.get('add_email') and not profile.email and recipient.email and recipient.email == zoho.email:
        change['email_address'] = recipient.email
    if choice.get('add_phone') and not profile.phone and recipient.phone_e164 \
            and recipient.phone_e164 == zoho.phone_e164:
        change['phone_number'] = recipient.phone_e164
    if not change:
        return profile
    before_write()
    body = {'version': profile.version, **change}
    step = InvoiceStep.objects.get_or_create(
        invoice=invoice, name='customer_update', generation=invoice.generation,
        defaults={'idempotency_key': key(invoice, 'customer_update'), 'first_sent_at': timezone.now()})[0]
    InvoiceStep.objects.filter(pk=step.pk).update(state='sent', attempts=step.attempts + 1,
                                                  body_sha256=body_hash(body))
    try:
        profile = client.update_customer(profile.id, body)
    except SquareConflict as exc:
        _finish(step, 'failed', exc)
        raise Returned('customer_changed') from None
    except SquareError as exc:   # an answer that was lost: the next run reads the profile and adds nothing twice
        _finish(step, 'unknown' if isinstance(exc, SquareUnknown) else 'failed', exc)
        raise
    InvoiceStep.objects.filter(pk=step.pk).update(state='ok', square_id=profile.id, error_code='',
                                                  finished_at=timezone.now())
    _audit('customer_completed', invoice, profile.id, fields=sorted(change))
    return profile


def _finish(step: InvoiceStep, state: str, exc: SquareError) -> None:
    InvoiceStep.objects.filter(pk=step.pk).update(state=state, error_code=exc.code[:60], http_status=exc.http_status,
                                                  finished_at=timezone.now())


# --- A new profile ----------------------------------------------------------------------------------

def _create(invoice: Invoice, client: SquareClient, zoho: Recipient,
            before_write: Callable[[], None]) -> SquareCustomer:
    """One profile per email (or phone): two sends of one new client share the reservation. What another client with
    the same email or phone made is never taken: its manager has not seen the warning."""
    recipient = recipient_of(invoice)
    if not match_hash(recipient):
        raise Returned('square:NO_RECIPIENT')
    foreign = flags.test_only() and recipient.phone_e164 != zoho.phone_e164   # not the phone of the ZZ TEST record
    if foreign and not recipient.email:
        raise Returned('test_only')
    with transaction.atomic():
        locks.hold(locks.keys_for([], contact_id=invoice.zoho_contact_id, email_hash=recipient.email_hash,
                                  phone_hash=recipient.phone_hash))
        link = _made_since_the_scan(invoice, recipient) or _reservation(invoice, recipient)
    mine = link.party_key == invoice.party_key
    if link.state == 'active':
        profile = client.get_customer(link.square_customer_id) if mine else None
        if profile is None:
            raise Returned('customer_gone' if mine else 'customer_changed')
        return profile
    if not mine or link.reserved_by_id != invoice.pk:
        raise WaitAgain(RESERVATION_WAIT_S)
    if foreign:
        recipient = replace(recipient, phone_e164='')
    return _send_reservation(invoice, client, link, recipient, zoho, before_write)


def _made_since_the_scan(invoice: Invoice, recipient: Recipient) -> SquareCustomerLink | None:
    """A profile another send made meanwhile, that the manager could not see in the list; one of this client first.
    `created_at` of an active one is the time the profile was made (_activate)."""
    since = (invoice.confirmed_at or timezone.now()) - SCAN_MAX_AGE
    made = _links().filter(origin='created', state='active', match_hash=match_hash(recipient),
                           created_at__gte=since).exclude(
        square_customer_id__in=(invoice.gates or {}).get('profiles', [])).order_by('pk')
    return made.filter(party_key=invoice.party_key).first() or made.first()


def _reservation(invoice: Invoice, recipient: Recipient) -> SquareCustomerLink:
    existing = _links().filter(state='creating', match_hash=match_hash(recipient)).first()
    if existing is not None:
        return existing
    return SquareCustomerLink.objects.create(
        environment=invoice.environment, party_key=invoice.party_key, zoho_contact_id=invoice.zoho_contact_id,
        match_hash=match_hash(recipient), origin='created', state='creating', reserved_by=invoice,
        created_by=_ids(invoice.confirmed_by))


def _send_reservation(invoice: Invoice, client: SquareClient, link: SquareCustomerLink,
                      recipient: Recipient, zoho: Recipient, before_write: Callable[[], None]) -> SquareCustomer:
    body = customer_body(recipient, reference_id=link.zoho_contact_id, key=str(link.created_key))
    digest = body_hash(body)
    old = timezone.now() - link.created_at > KEY_MAX_AGE
    if old or (link.body_sha256 and link.body_sha256 != digest):   # an earlier try: the key must not be sent again
        found = settle(link, client)
        if found is None:
            if link.state == 'gone':
                return _create(invoice, client, zoho, before_write)
            raise WaitAgain(RESERVATION_WAIT_S)
        return found
    before_write()
    SquareCustomerLink.objects.filter(pk=link.pk).update(body_sha256=digest)
    cache.set(SENT_KEY.format(link_id=link.pk), 1, SEARCH_LAG_S)
    try:
        profile = client.create_customer(body)
    except (SquareAuth, SquareTransient):   # the same key and the same body again
        raise
    except SquarePermanent as exc:
        if exc.code == 'IDEMPOTENCY_KEY_REUSED':   # something was made with this key; settle() finds it
            SquareCustomerLink.objects.filter(pk=link.pk).update(body_sha256='-')
            raise BodyChanged('create_customer') from None
        SquareCustomerLink.objects.filter(pk=link.pk).update(state='gone')
        raise
    _activate(link, profile.id)
    _audit('customer_created', invoice, profile.id)
    return profile


def settle(link: SquareCustomerLink, client) -> SquareCustomer | None:
    """Reads decide a reservation whose answer was lost: active (the profile) or gone (None), or too early (None and
    still `creating`)."""
    if not link.body_sha256:   # nothing was sent
        _gone(link)
        return None
    found: list[SquareCustomer] = []
    if link.zoho_contact_id:
        found += client.search_customers(reference_id=link.zoho_contact_id)
    invoice = link.reserved_by
    if invoice is not None:
        recipient = recipient_of(invoice)
        if recipient.email:
            found += client.search_customers(email=recipient.email)
        elif recipient.phone_e164:
            found += client.search_customers(phone=recipient.phone_e164)
    known = set(_links().exclude(square_customer_id='').values_list('square_customer_id', flat=True))
    made = sorted((profile for profile in found if profile.id not in known and _made_by(profile, link)),
                  key=lambda profile: profile.created_at)
    if made:
        _activate(link, made[0].id)
        return made[0]
    if not cache.get(SENT_KEY.format(link_id=link.pk)):
        _gone(link)
    return None


def reserved_by(invoice: Invoice) -> list[SquareCustomerLink]:
    return list(_links().filter(state='creating', reserved_by=invoice).select_related('reserved_by'))


def _gone(link: SquareCustomerLink) -> None:
    SquareCustomerLink.objects.filter(pk=link.pk, state='creating').update(state='gone')
    link.state = 'gone'


def stale_reservations(limit: int) -> list[SquareCustomerLink]:
    """Reservations whose invoice is not being sent any more (tick)."""
    rows = _links().filter(state='creating', created_at__lt=timezone.now() - 2 * CLOCK_SKEW)
    rows = rows.exclude(reserved_by__stage__in=('queued', 'sending')).select_related('reserved_by')
    return list(rows.order_by('pk')[:limit])


# --- Links ------------------------------------------------------------------------------------------

def _activate(link: SquareCustomerLink, customer_id: str) -> None:
    if _links().filter(square_customer_id=customer_id, party_key=link.party_key).exists():   # linked meanwhile
        _gone(link)
        return
    # Not the time of the reservation: a send that waited for the profile must find it as made since its scan.
    link.square_customer_id, link.state, link.created_at = customer_id, 'active', timezone.now()
    link.is_primary = not _has_primary(link.party_key)
    stored = ['square_customer_id', 'state', 'is_primary', 'created_at']
    try:
        with transaction.atomic():
            link.save(update_fields=stored)
    except IntegrityError:   # another primary was saved meanwhile
        link.is_primary = False
        link.save(update_fields=stored)
    if link.is_primary:
        _contact_dirty(link.zoho_contact_id)


def _has_primary(party: str) -> bool:
    return _links().filter(party_key=party, is_primary=True, state='active').exists()


def _link(invoice: Invoice, customer_id: str, *, origin: str) -> None:
    """A permanent link of the party of this invoice; primary when it is the first one."""
    _save_link(invoice.party_key, invoice.zoho_contact_id, customer_id, origin=origin,
               match=invoice.email_hash or invoice.phone_hash, created_by=_ids(invoice.confirmed_by))


def _save_link(party: str, contact_id: str, customer_id: str, *, origin: str, match: str = '',
               created_by: dict | None = None) -> None:
    for primary in (not _has_primary(party), False):   # False: another primary was saved meanwhile
        try:
            with transaction.atomic():
                _link_row, made = SquareCustomerLink.objects.get_or_create(
                    environment=flags.environment(), square_customer_id=customer_id, party_key=party,
                    defaults={'zoho_contact_id': contact_id, 'origin': origin, 'is_primary': primary,
                              'match_hash': match, 'created_by': created_by or {}})
        except IntegrityError:
            continue
        if made and primary:
            _contact_dirty(contact_id)
        return


def _contact_dirty(contact_id: str) -> None:
    """The Contact shows the id of its primary profile (§5.6 rule 9)."""
    if contact_id:
        zoho_sync.mark_dirty([sources.contact_account(contact_id)])


def apply_merge(from_ids: list[str], to_id: str) -> None:
    """Two or more profiles became a new one. Idempotent, and the same for the created and the deleted events."""
    from_ids = [customer_id for customer_id in from_ids if customer_id and customer_id != to_id]
    if not from_ids or not to_id:
        return
    with transaction.atomic():
        old = list(_links().filter(square_customer_id__in=from_ids).select_for_update().order_by('pk'))
        _links().filter(pk__in=[link.pk for link in old]).update(state='gone', merged_into=to_id)
        for party in dict.fromkeys(link.party_key for link in old):
            mine = [link for link in old if link.party_key == party]
            row, _made = SquareCustomerLink.objects.get_or_create(
                environment=flags.environment(), square_customer_id=to_id, party_key=party,
                defaults={'zoho_contact_id': mine[0].zoho_contact_id, 'match_hash': mine[0].match_hash,
                          'origin': 'merged'})
            if row.state == 'active' and not row.is_primary and any(link.is_primary for link in mine) \
                    and not _has_primary(party):
                SquareCustomerLink.objects.filter(pk=row.pk).update(is_primary=True)
                _contact_dirty(row.zoho_contact_id)


def mark_deleted(customer_id: str) -> None:
    """A profile deleted by hand; a merged one keeps what the merge said."""
    links = _links().filter(square_customer_id=customer_id, merged_into='', state='active')
    contacts = list(links.filter(is_primary=True).values_list('zoho_contact_id', flat=True))
    links.update(state='gone')
    for contact_id in contacts:
        _contact_dirty(contact_id)


# --- Helpers ----------------------------------------------------------------------------------------

def _ids(actor: dict | None) -> dict:
    return {name: value for name, value in (actor or {}).items() if name in ('kind', 'staff_user_id')}


def _audit(kind: str, invoice: Invoice, customer_id: str, **data) -> None:
    audit.record(kind, caller='system', actor=audit.SYSTEM, invoice=invoice,
                 data={'customer_id': customer_id, 'generation': invoice.generation, **data})

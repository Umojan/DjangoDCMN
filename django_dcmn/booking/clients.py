"""The Square profile an appointment is made for. The rules of `billing.customers`: search first, never bind a
stranger, add only what is missing. A manager is asked only when the profiles are not surely this client."""

import json
import uuid
from datetime import timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from billing import customers, drafts
from billing import flags as billing
from billing.models import SquareCustomerLink
from billing.sources import SourceRecord
from billing.square.client import SquareClient
from billing.square.types import SquareConflict, SquareCustomer
from billing.types import Recipient, RecipientInput

from .errors import NeedClient, Refused

NEW = customers.NEW
REPLAYED = timedelta(minutes=2)   # an older profile in the answer of CreateCustomer is the answer to an old call


def party_of(source: SourceRecord) -> str:
    return customers.party_key(source.contact_id, source.module, source.record_id)


def in_zoho(source: SourceRecord) -> Recipient:
    return drafts.normalise(RecipientInput(source.name, source.email, source.phone))


def look(source: SourceRecord, recipient: Recipient, square: SquareClient
         ) -> tuple[list[SquareCustomer], list[SquareCustomer]]:
    """(surely this client, best first; perhaps this client)."""
    found, _many = customers.find_profiles(party_of(source), recipient, contact_id=source.contact_id, client=square)
    known = customers.known_ids(party_of(source), '')
    zoho = in_zoho(source)
    sure = [item for item in found if item.id in known or customers.is_proof(item, zoho, source.contact_id)]
    # One client often has several profiles: the linked one, then one that can be booked as it is, then the oldest.
    sure.sort(key=lambda item: (known.index(item.id) if item.id in known else len(known), not item.phone,
                                not item.email, item.created_at))
    return sure, [item for item in found if item not in sure]


def pick(source: SourceRecord, recipient: Recipient, chosen: str, square: SquareClient) -> SquareCustomer | None:
    """The profile to use, None for a new one. NeedClient: a person has to say."""
    sure, perhaps = look(source, recipient, square)
    if chosen == NEW:   # offered only when nobody is sure: now it is the one the first try has made
        return sure[0] if sure else None
    if chosen:
        picked = next((item for item in [*sure, *perhaps] if item.id == chosen), None)
        if picked is None:
            raise Refused('client_gone')
        return picked
    if sure:
        return sure[0]
    if perhaps:
        raise NeedClient(perhaps)
    return None


def resolve(source: SourceRecord, recipient: Recipient, chosen: str, square: SquareClient) -> SquareCustomer:
    """The profile, made or completed in Square."""
    profile = pick(source, recipient, chosen, square)
    if profile is None:
        return _create(source, recipient, square)
    if not profile.phone:   # Square books nobody without a phone
        if not recipient.phone_e164:
            raise Refused('need_phone')
        try:
            profile = square.update_customer(profile.id, {'version': profile.version,
                                                          'phone_number': recipient.phone_e164})
        except SquareConflict:
            raise Refused('client_changed') from None
    return profile


def _create(source: SourceRecord, recipient: Recipient, square: SquareClient) -> SquareCustomer:
    if not recipient.phone_e164:
        raise Refused('need_phone')
    match = customers.match_hash(recipient)
    if SquareCustomerLink.objects.filter(state='creating', match_hash=match).exists():   # an invoice makes it right now
        raise Refused('client_busy')
    # The key is made of the client, not of the page: a second try after a lost answer gets the same profile, also
    # while Square's search does not know it yet.
    body = customers.customer_body(recipient, reference_id=source.contact_id or '', key='')
    for attempt in range(2):
        seed = json.dumps([billing.environment(), party_of(source), f'{timezone.now():%Y-%m-%d}', body, attempt],
                          sort_keys=True)
        profile = square.create_customer({'idempotency_key': str(uuid.uuid5(uuid.NAMESPACE_OID, seed)), **body})
        made = parse_datetime(profile.created_at) if profile.created_at else None
        if made is None or timezone.now() - made < REPLAYED or square.get_customer(profile.id) is not None:
            break   # else: an old answer of Square, and that profile was deleted meanwhile
    customers.save_link(party_of(source), source.contact_id or '', profile.id, origin='created', match=match)
    return profile

"""The invoice part of the Gmail sidebar (DESIGN §7.1).

The sidebar only finds the client and gives links to the panel, where a person signs in. It writes a new Zoho contact,
on a confirm card, and a new order (`gmail_orders`); an existing contact is never changed.
"""

import logging
import re
from dataclasses import dataclass
from email.utils import getaddresses

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from rest_framework import serializers
from rest_framework.response import Response

from crm import email_orders, zoho
from crm.api_views import Refusal, _bad_request
from crm.facts import SOURCE_FIELD_MAPS, is_test_name, zoho_text
from crm.gmail_auth import GmailIdentityThrottle
from crm.gmail_views import (
    API_VERSION, CrmGmailPolicy, GmailAPIView, GmailContextView, GmailPolicy, lookup_key,
)
from quotes.antispam import client_ip

from booking import flags as booking_flags

from . import audit, flags, sources
from .messages import gmail as messages
from .panel.context import panel_url
from .zoho_port import CONTACTS_MODULE, FIRST_NAME_MAX, LAST_NAME_MAX, get_port

logger = logging.getLogger(__name__)

ORIGIN = 'gmail'
CONTACT_FIELDS = ['Full_Name', 'Email', 'Phone', 'Mobile']
LEADS_MODULE = 'Leads'   # website chats: a person, never an order
NO_REPLY = re.compile(r'(?i)(?:^|[-_.+])(?:no|do[-_.]?not)[-_.]?reply(?:$|[-_.+\d])'
                      r'|^(?:notifications?|notify|alerts|mailer-daemon|postmaster|bounces?)(?:$|[-_+\d])')
# Where our own people read mail. A staff address at a public provider makes only that address internal.
STAFF_SETTINGS = ('CRM_GMAIL_ALLOWED_EMAILS', 'EMAIL_OFFICE_RECEIVER', 'DEFAULT_FROM_EMAIL', 'EMAIL_CLIENT_FROM',
                  'APPLICATIONS_NOTIFY_EMAILS', 'REVIEWS_NOTIFY_EMAILS', 'QUOTES_NOTIFY_EMAILS', 'OPS_ALERT_EMAILS')
PUBLIC_DOMAINS = frozenset({
    'gmail.com', 'googlemail.com', 'yahoo.com', 'ymail.com', 'outlook.com', 'hotmail.com', 'live.com', 'msn.com',
    'icloud.com', 'me.com', 'mac.com', 'aol.com', 'proton.me', 'protonmail.com', 'gmx.com', 'mail.com', 'zoho.com',
    'comcast.net', 'verizon.net', 'att.net', 'mail.ru', 'yandex.ru',
})


# --- Who is the client --------------------------------------------------------------------------------

def pick_sender(from_: str, to: list[str], reply_to: str) -> str | None:
    """From, else the one outside Reply-To, else the one outside To address; never our own or a no-reply one."""
    sender = _emails([from_])
    if len(sender) != 1:
        return None
    for addresses in (sender, _emails([reply_to]), _emails(to)):
        clients = [address for address in addresses if is_client(address)]
        if len(clients) == 1:
            return clients[0]
    return None


def is_client(address: str) -> bool:
    emails, domains = _internal()
    local, _, domain = address.lower().rpartition('@')
    return address.lower() not in emails and domain not in domains and not NO_REPLY.search(local)


def _internal() -> tuple[frozenset[str], frozenset[str]]:
    """(our own addresses, our own domains)."""
    values = []
    for name in STAFF_SETTINGS:
        value = getattr(settings, name, None) or []
        values += [value] if isinstance(value, str) else value
    emails = frozenset(_emails(values))
    return emails, frozenset(email.rpartition('@')[2] for email in emails) - PUBLIC_DOMAINS


def _emails(headers: list[str]) -> list[str]:
    """The addresses of some headers, lowercased. A header that can not be read has none."""
    found = [address.strip().lower() for header in headers for _, address in getaddresses([str(header)])]
    return list(dict.fromkeys(address for address in found if _is_email(address)))


def _is_email(text: str) -> bool:
    try:
        validate_email(text)
    except ValidationError:
        return False
    return True


# --- What is shown ------------------------------------------------------------------------------------

class BillingGmailPolicy(GmailPolicy):
    """What the engine shows, plus every client that billing may invoice. With billing off: the engine alone."""

    def __init__(self):
        self.crm = CrmGmailPolicy()
        self.mode = flags.effective_mode() if flags.gmail_enabled() else 'off'
        # Invoices are on, only not from Gmail: the sidebar sends the manager to Zoho instead of saying "off".
        self.off_message = messages.GMAIL_OFF if self.mode == 'off' and flags.effective_mode() != 'off' else messages.OFF
        self.test_only = flags.test_only()
        self.books, self.books_test_only = booking_flags.live(), booking_flags.test_only()
        self.billed = frozenset(flags.sources_allowed()) if self.mode != 'off' else frozenset()

    def may_invoice(self, module: str, client_name: str) -> bool:
        return module in self.billed and self._is_billed_client(client_name)

    def _is_billed_client(self, client_name: str) -> bool:
        return bool(self.billed) and (not self.test_only or is_test_name(client_name))

    def modules(self) -> tuple[str, ...]:
        billed = (module for module in flags.MODULES if module in self.billed and module != CONTACTS_MODULE)
        return tuple(dict.fromkeys((*self.crm.modules(), *billed)))

    def leads(self) -> tuple[str, ...]:
        """Searched last, for a client with no contact and no order: a link to Zoho, nothing to bill or to do."""
        return (LEADS_MODULE,) if self.billed else ()

    def field_map(self, module: str) -> dict:
        if module == CONTACTS_MODULE or module in SOURCE_FIELD_MAPS:
            return self.crm.field_map(module)
        source_map = sources.SOURCE_MAPS[module]   # I-9 and Translation
        return {'client_name': source_map.name, 'email': source_map.email[0], 'contact_lookup': source_map.contact}

    def email_fields(self, module: str) -> tuple[str, ...]:
        """Billing's email fields too: a phone lead of Apostille has the address in `Email`, not `Client_Email`."""
        source_map = sources.SOURCE_MAPS.get(module)
        return tuple(dict.fromkeys((self.field_map(module)['email'], *(source_map.email if source_map else ()))))

    def visible(self, module: str, client_name: str) -> bool:
        if module in (CONTACTS_MODULE, *self.leads()):   # the client, also when nothing can be billed on it
            return self.crm.visible(module, client_name) or self._is_billed_client(client_name)
        return ((module in self.crm.modules() and self.crm.visible(module, client_name))
                or self.may_invoice(module, client_name))

    def stage_class(self, module: str, stage: str) -> str:
        crm_class = self.crm.stage_class(module, stage)
        if module not in self.billed:
            return crm_class
        if sources.HIDDEN_STAGE_PATTERN.search(stage):
            return 'hidden'
        return 'closed' if crm_class == 'hidden' else crm_class

    def record_flags(self, module: str, record_id: str, client_name: str) -> dict:
        actionable = (module in self.crm.modules() and self.crm.visible(module, client_name)
                      and self.crm.record_flags(module, record_id, client_name)['actionable'])
        return {'actionable': actionable, **self._invoice_url(module, record_id, client_name)}

    def contact_flags(self, contact_id: str, client_name: str) -> dict:
        return self._invoice_url(CONTACTS_MODULE, contact_id, client_name)

    def _invoice_url(self, module: str, record_id: str, client_name: str) -> dict:
        if not self.may_invoice(module, client_name):
            return {}
        links = {'invoice_url': panel_url(module, record_id, origin=ORIGIN)}
        if self.books and (not self.books_test_only or is_test_name(client_name)):
            links['appointment_url'] = panel_url(module, record_id, origin=ORIGIN, name='booking_panel')
        return links

    def cache_scope(self) -> tuple:
        return ('billing', *self.crm.cache_scope(), self.crm.modules(), self.mode, self.test_only,
                self.books, self.books_test_only, sorted(self.billed))


def invoices_state(policy: BillingGmailPolicy) -> dict:
    """The invoice line of the sidebar; `message` is '' when nothing is to be said."""
    if policy.mode == 'off':
        return {'enabled': False, 'message': policy.off_message, 'pause_reason': ''}
    paused, reason, _ = flags.paused()
    if paused:
        reason = reason or messages.NO_REASON
        return {'enabled': True, 'message': messages.PAUSED.format(reason=reason), 'pause_reason': reason}
    return {'enabled': True, 'message': messages.TEST_ONLY if policy.test_only else '', 'pause_reason': ''}


def contact_refusal(policy: BillingGmailPolicy, email: str = '') -> Refusal | None:
    """Why no Zoho contact can be created now, for this email if one is given."""
    if policy.mode == 'off':
        return Refusal(409, 'off', policy.off_message)
    if policy.mode != 'live':
        return Refusal(409, 'dry_run', messages.DRY_RUN)
    if CONTACTS_MODULE not in policy.billed:
        return Refusal(409, 'module_not_allowed', messages.CONTACTS_OFF)
    # Test only is a ZZ TEST name and a test address, as in the panel: no real client gets a test contact.
    if policy.test_only and email and email.casefold() not in flags.test_emails():
        return Refusal(409, 'test_email', messages.TEST_EMAIL)
    return None


# --- POST gmail/context/ ------------------------------------------------------------------------------

class BillingContextRequest(serializers.Serializer):
    api_version = serializers.ChoiceField(choices=[API_VERSION])
    to = serializers.ListField(child=serializers.CharField(max_length=400, allow_blank=True), max_length=50,
                               default=list)
    reply_to = serializers.CharField(max_length=400, allow_blank=True, default='')
    orders = serializers.BooleanField(default=False)
    query = serializers.CharField(max_length=400, allow_blank=True, default='')

    def get_fields(self):   # `from` is a word of Python
        return {**super().get_fields(), 'from': serializers.CharField(max_length=400, allow_blank=True)}


class BillingGmailContextView(GmailContextView):
    """First the contact of the sender only; `orders` adds the records; `query` searches by hand.

    A client without a contact gets the records at once: many of them have an email and no contact.
    """

    policy_class = BillingGmailPolicy
    partial_cache_ttl = 30

    def post(self, request, format=None):
        body = BillingContextRequest(data=request.data if isinstance(request.data, dict) else {})
        if not body.is_valid():
            return Response(_bad_request(body.errors), status=400)
        data = body.validated_data
        sender = pick_sender(data['from'], data['to'], data['reply_to'])
        link = sources.parse_zoho_url(data['query'])
        if link is None and data['query'] and not _is_email(data['query']):
            return Response({'ok': False, 'detail': 'bad_query', 'message': messages.BAD_QUERY}, status=400)
        if link:
            found = self.of_link(*link, orders=data['orders'])
        else:
            found = self.of_email((data['query'] or sender or '').casefold(), orders=data['orders'])
        if found is None:
            return self.unavailable()
        refusal = contact_refusal(self.policy, sender or '')
        searched = data['query'].strip().lower()        # the client searched by hand is not the sender of the email
        client = (searched if _is_email(searched) and is_client(searched) else '') if searched else sender or ''
        return Response({'ok': True, 'api_version': API_VERSION, 'sender': sender, **found,
                         'invoices': invoices_state(self.policy),
                         'create_contact': {'allowed': bool(sender) and refusal is None,
                                            'message': refusal.message if sender and refusal else ''},
                         'create_order': {'allowed': email_orders.enabled(), 'email': client,
                                          'services': email_orders.choices()}})

    def of_email(self, email: str, *, orders: bool) -> dict | None:
        """None: Zoho answered nothing at all."""
        if not email:
            return _found()
        contacts, partial = self.lookup((CONTACTS_MODULE,), email)
        no_contact = contacts.get(CONTACTS_MODULE) == []   # None: Zoho did not answer
        records, failed = self.lookup(self.policy.modules(), email) if orders or no_contact else ({}, False)
        if not contacts and not records:
            return None
        orders = orders or bool(records)   # nothing could be read: the sidebar keeps its button to try again
        if no_contact and records and not failed and not any(records.values()):
            records, failed = self.lookup(self.policy.leads(), email)
        rows = [record for found in records.values() for record in found]
        return _found(contacts.get(CONTACTS_MODULE) or self.linked_contacts(rows), rows, orders=orders,
                      partial=partial or failed)

    def linked_contacts(self, records: list[dict]) -> list[dict]:
        """The contacts the orders are linked to: a client may order with another address than the contact has."""
        linked = {record['contact_id']: record.get('contact_name', '') for record in records if record['contact_id']}
        return [self.contact_summary(contact_id, name) for contact_id, name in linked.items()
                if self.policy.visible(CONTACTS_MODULE, name)]

    def of_link(self, module: str, record_id: str, *, orders: bool) -> dict | None:
        """The contact, or the order with its contact, of a pasted Zoho link."""
        if module != CONTACTS_MODULE and module not in self.policy.modules():
            return _found()
        try:
            record = get_port().get(module, record_id, timeout=self.budget.timeout())
        except (zoho.ZohoTransient, zoho.ZohoPermanent) as exc:
            logger.warning('billing_gmail_link_failed module=%s code=%s', module, exc.code)
            return None
        if record is None:
            return _found()
        field_map = self.policy.field_map(module)
        summary = self.summary(record, record_id, module, field_map)
        if module == CONTACTS_MODULE:
            email = str(record.get(field_map['email']) or '').casefold()
            records, partial = (self.lookup(self.policy.modules(), email)
                                if summary and orders and email else ({}, False))
            return _found([summary], [item for rows in records.values() for item in rows], orders=orders,
                          partial=partial)
        related = record.get(field_map.get('contact_lookup', ''))
        contact = None
        if summary and summary['contact_id'] and isinstance(related, dict):
            name = str(zoho_text(related) or '')
            if self.policy.visible(CONTACTS_MODULE, name):
                contact = self.contact_summary(summary['contact_id'], name)
        return _found([contact], [summary], orders=True)


def _found(contacts=(), records=(), *, orders: bool = False, partial: bool = False) -> dict:
    """`orders`: the records of the client are in the answer."""
    return {'contacts': [contact for contact in contacts or () if contact],
            'records': [record for record in records if record], 'orders': orders, 'partial': partial}


# --- POST gmail/contact/ ------------------------------------------------------------------------------

class ContactThrottle(GmailIdentityThrottle):
    scope = 'billing_gmail_contact'
    rate = '5/min'


class ContactRequest(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    first_name = serializers.CharField(max_length=FIRST_NAME_MAX, allow_blank=True, default='')
    last_name = serializers.CharField(max_length=LAST_NAME_MAX)


class BillingGmailContactView(GmailAPIView):
    """Creates a Zoho contact the manager confirmed, or returns the one that has this email."""

    throttle_classes = [*GmailAPIView.throttle_classes, ContactThrottle]

    def post(self, request, format=None):
        body = ContactRequest(data=request.data if isinstance(request.data, dict) else {})
        if not body.is_valid():
            return Response(_bad_request(body.errors), status=400)
        data = body.validated_data
        policy, email = BillingGmailPolicy(), data['email'].lower()
        try:
            refusal = contact_refusal(policy, email)
            if refusal:
                raise refusal
            contact = find_or_create_contact(request, policy, email=email, first=data['first_name'],
                                             last=data['last_name'], test_only=policy.test_only)
        except Refusal as refusal:
            return Response(refusal.body(), status=refusal.http_status)
        return Response({
            'ok': True, 'created': contact.created, 'contact': {
                'id': contact.id, 'name': contact.name, 'record_url': zoho.record_url(CONTACTS_MODULE, contact.id)},
            **policy.contact_flags(contact.id, contact.name)})


@dataclass(frozen=True)
class Contact:
    id: str
    name: str
    email: str = ''
    phone: str = ''
    created: bool = False


def read_contact(row: dict) -> Contact:
    return Contact(id=str(row['id']), name=' '.join(str(row.get('Full_Name') or '').split()),
                   email=str(row.get('Email') or '').strip().lower(),
                   phone=str(row.get('Phone') or row.get('Mobile') or '').strip())


def find_or_create_contact(request, policy: BillingGmailPolicy, *, email: str, first: str, last: str,
                           test_only: bool, phone: str = '') -> Contact:
    """The Zoho contact with this email, or a new one. Not a single write when a contact has it."""
    if not is_client(email):
        raise Refusal(409, 'not_client', messages.NOT_CLIENT)
    first, last = ' '.join(first.split()), ' '.join(last.split())
    port = get_port()
    try:
        rows = port.search(CONTACTS_MODULE, f'(Email:equals:{zoho.criteria_value(email)})',
                           fields=CONTACT_FIELDS, timeout=sources.PANEL_TIMEOUT)
    except (zoho.ZohoTransient, zoho.ZohoPermanent):
        raise Refusal(503, 'zoho_down', messages.ZOHO_DOWN) from None
    # Zoho's equals can return similar addresses.
    matches = [row for row in rows if str(row.get('Email') or '').casefold() == email]
    if len(matches) > 1:
        raise Refusal(409, 'several_contacts', messages.SEVERAL_CONTACTS)
    if matches:
        return _existing(matches[0], test_only)
    name = f'{first} {last}'.strip()
    if test_only and not is_test_name(name):
        raise Refusal(409, 'test_only', messages.TEST_NAME)
    try:
        contact_id, created = port.create_contact(first_name=first, last_name=last, email=email, phone=phone)
        audit.record('contact_created', caller='gmail', ip=client_ip(request),
                     actor={'kind': 'gmail', 'gmail_actor_id': request.user.actor_id},
                     data={'contact_id': contact_id, 'created': created})
        cache.delete(lookup_key(policy, (CONTACTS_MODULE,), email))   # it says that there is none
        if created:
            return Contact(contact_id, name, email, phone, created=True)
        existing = port.get(CONTACTS_MODULE, contact_id, fields=CONTACT_FIELDS, timeout=sources.PANEL_TIMEOUT)
    except zoho.ZohoPermanent as exc:       # the same try would fail again
        logger.warning('billing_gmail_contact_refused code=%s field=%s', exc.code, exc.field)
        if exc.field in ('Phone', 'Email'):
            message = messages.BAD_PHONE if exc.field == 'Phone' else messages.BAD_EMAIL
            raise Refusal(400, f'bad_{exc.field.lower()}', message) from None
        raise Refusal(409, 'zoho_refused', messages.ZOHO_REFUSED.format(code=exc.code)) from None
    except zoho.ZohoTransient as exc:
        logger.warning('billing_gmail_contact_failed code=%s', exc.code)
        raise Refusal(503, 'zoho_down', messages.ZOHO_DOWN_CREATING) from None
    return _existing({**(existing or {}), 'id': contact_id}, test_only)


def _existing(row: dict, test_only: bool) -> Contact:
    contact = read_contact(row)
    if test_only and not is_test_name(contact.name):
        raise Refusal(409, 'test_only', messages.TEST_CONTACT)
    return contact

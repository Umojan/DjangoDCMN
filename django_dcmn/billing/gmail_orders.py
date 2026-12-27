"""POST gmail/order/: a new order in Zoho from the open email (`crm.email_orders`), with what can be done on it next."""

import logging
import re

from django.core.cache import cache
from rest_framework import serializers
from rest_framework.response import Response

from crm import email_orders, flags as crm_flags, zoho
from crm.api_views import INTERNAL_BODY, Refusal, _bad_request
from crm.gmail_auth import GmailIdentityThrottle
from crm.gmail_views import API_VERSION, GmailAPIView, lookup_key
from crm.registry import MODULE_LABELS
from quotes.antispam import client_ip
from quotes.validation import parse_phone

from . import sources
from .gmail import CONTACT_FIELDS, BillingGmailPolicy, Contact, find_or_create_contact, is_client, read_contact
from .messages import gmail as messages
from .zoho_port import CONTACTS_MODULE, FIRST_NAME_MAX, LAST_NAME_MAX, get_port

logger = logging.getLogger(__name__)
PHONE_DIGITS = range(7, 18)     # with an extension, but not two numbers
FIELD_MESSAGES = {'last_name': messages.LONG_NAME, 'first_name': messages.LONG_NAME, 'email': messages.BAD_EMAIL,
                  'phone': messages.BAD_PHONE, 'comment': messages.LONG_COMMENT.format(limit=email_orders.COMMENT_MAX)}


class OrderThrottle(GmailIdentityThrottle):
    scope = 'billing_gmail_order'
    rate = '12/min'


class OrderRequest(serializers.Serializer):
    api_version = serializers.ChoiceField(choices=[API_VERSION])
    message_id = serializers.RegexField(r'^[\x21-\x7e]{1,200}$')
    service = serializers.ChoiceField(choices=email_orders.SERVICES)
    contact_id = serializers.RegexField(r'^[0-9]{1,32}$', allow_blank=True, default='')
    first_name = serializers.CharField(max_length=FIRST_NAME_MAX, allow_blank=True, default='')
    last_name = serializers.CharField(max_length=LAST_NAME_MAX, allow_blank=True, default='')
    email = serializers.EmailField(max_length=100, allow_blank=True, default='')    # as long as Zoho takes
    phone = serializers.CharField(max_length=30, allow_blank=True, default='')
    comment = serializers.CharField(max_length=email_orders.COMMENT_MAX, allow_blank=True, default='')
    create_new = serializers.BooleanField(default=False)
    after = serializers.RegexField(r'^[0-9]{1,32}$', allow_blank=True, default='')
    check = serializers.BooleanField(default=False)


class BillingGmailOrderView(GmailAPIView):
    """Finds or creates the contact, then the order. Safe to repeat: the same email never makes a second card."""

    throttle_classes = [*GmailAPIView.throttle_classes, OrderThrottle]

    def post(self, request, format=None):
        body = OrderRequest(data=request.data if isinstance(request.data, dict) else {})
        if not body.is_valid():     # what the manager typed is said by its name
            message = next((text for name, text in FIELD_MESSAGES.items() if name in body.errors), None)
            return Response(_bad_request(body.errors) | ({'message': message} if message else {}), status=400)
        data, policy = body.validated_data, BillingGmailPolicy()
        email, phone = data['email'].lower(), _phone(data['phone'])
        try:
            if phone is None:
                raise Refusal(400, 'bad_phone', messages.BAD_PHONE)
            contact = self.contact(request, policy, data, email, phone)
            name = contact.name if data['contact_id'] else _full_name(data)     # as the manager typed it
            client = {'service': data['service'], 'name': name, 'email': email or contact.email,
                      'phone': phone or contact.phone, 'own': _own(contact, email, phone)}
            made = email_orders.create(
                message_id=data['message_id'], contact_id=contact.id, client=client, comment=data['comment'],
                create_new=data['create_new'], after=data['after'], check=data['check'], ip=client_ip(request),
                actor={'kind': 'gmail_user', 'email': request.user.email, 'gmail_actor_id': request.user.actor_id},
                caller_key_id=str(request.auth or ''))
        except Refusal as refusal:
            return Response(refusal.body(), status=refusal.http_status)
        except Exception:       # the engine has already saved its EngineRequest as failed
            logger.exception('billing_gmail_order_failed')
            return Response(dict(INTERNAL_BODY), status=500)
        cache.delete_many([lookup_key(policy, modules, client['email'])      # they say that there is no such order
                           for modules in ((CONTACTS_MODULE,), policy.modules(), policy.leads())])
        return Response({'ok': True, 'state': made['state'], 'message': made['message'], 'after': made.get('after', ''),
                         'orders': [_order(policy, card, name) for card in made['cards']]})

    def contact(self, request, policy: BillingGmailPolicy, data: dict, email: str, phone: str) -> Contact:
        if email and not is_client(email):
            raise Refusal(409, 'not_client', messages.NOT_CLIENT)
        if data['contact_id']:
            return self.chosen_contact(data['contact_id'])
        if not email or not data['last_name'].strip():
            raise Refusal(400, 'needs_client', messages.NEEDS_CLIENT)
        email_orders.check(_full_name(data))
        return find_or_create_contact(request, policy, email=email, first=data['first_name'], last=data['last_name'],
                                      phone=phone, test_only=crm_flags.engine_test_only())

    def chosen_contact(self, contact_id: str) -> Contact:
        try:
            row = get_port().get(CONTACTS_MODULE, contact_id, fields=CONTACT_FIELDS, timeout=sources.PANEL_TIMEOUT)
        except (zoho.ZohoTransient, zoho.ZohoPermanent):
            raise Refusal(503, 'zoho_down', messages.ZOHO_DOWN) from None
        if row is None:
            raise Refusal(409, 'contact_gone', messages.CONTACT_GONE)
        contact = read_contact({**row, 'id': contact_id})
        email_orders.check(contact.name)
        return contact


def _full_name(data: dict) -> str:
    return ' '.join(f'{data["first_name"]} {data["last_name"]}'.split())


def _own(contact: Contact, email: str, phone: str) -> dict:
    """What the contact has besides the email and the phone of this order: other cards may be under them."""
    own = {}
    if email and contact.email and contact.email != email:
        own['email'] = contact.email
    if phone and contact.phone and (_phone(contact.phone) or contact.phone) != phone:
        own['phone'] = contact.phone
    return own


def _phone(raw: str) -> str | None:
    """As the web quotes store it; '' when there is none, None when it is no phone number."""
    raw = ' '.join(raw.split())
    if raw and len(re.sub(r'\D', '', raw)) not in PHONE_DIGITS:
        return None
    return parse_phone(raw)['phone_e164'] or raw


def _order(policy: BillingGmailPolicy, card: dict, client_name: str) -> dict:
    """An order as the context answer has it."""
    return {'id': card['id'], 'module': card['module'], 'module_label': MODULE_LABELS.get(card['module'], ''),
            'name': card['name'], 'stage': card['stage'], 'record_url': card['url'],
            **policy.record_flags(card['module'], card['id'], client_name)}

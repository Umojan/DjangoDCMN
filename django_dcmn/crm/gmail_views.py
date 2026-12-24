"""Read-only Zoho context for the Gmail sidebar."""

import logging
import re
import time
from typing import Literal, Protocol

from django.core.cache import cache
from django.http import Http404
from django.utils.dateparse import parse_datetime
from rest_framework import serializers
from rest_framework.response import Response

from quotes.antispam import pii_hash
from quotes.models import GAQL_MODULE

from . import flags, limits, messages, zoho
from .api_views import EngineAPIView, _bad_request
from .facts import SOURCE_FIELD_MAPS, is_test_name, source_url, zoho_text
from .gmail_auth import GmailIdentityThrottle, GoogleIdentityAuthentication
from .registry import CLOSED_STAGE_PATTERN, MODULE_LABELS, REGISTRY

logger = logging.getLogger(__name__)
API_VERSION = 'gm.v1'
LOOKUP_CACHE_TTL = 120
LOOKUP_BUDGET_S = 12
SEARCH_LIMIT = 200
RESULT_LIMIT = 10
RECORD_ID = re.compile(r'[0-9]{1,32}')
CONTACT_FIELD_MAP = {'email': 'Email', 'client_name': 'Full_Name'}
NAME_FIELDS = {'Deals': 'Deal_Name', 'Leads': 'Full_Name'}
STAGE_FIELDS = {
    **{spec.module: spec.stage_field for spec in REGISTRY.values()},
    GAQL_MODULE: 'Quote_Status',
    'Leads': 'Lead_Status',
}


class ContextRequest(serializers.Serializer):
    api_version = serializers.ChoiceField(choices=[API_VERSION])
    email = serializers.EmailField(max_length=254)


class GmailPolicy(Protocol):
    """What the sidebar may search and show, and what it offers on it. One object per request."""

    def modules(self) -> tuple[str, ...]:
        """The order modules to search, after Contacts."""

    def field_map(self, module: str) -> dict:
        """client_name, email and, if there is one, contact_lookup."""

    def email_fields(self, module: str) -> tuple[str, ...]:
        """Every field that may hold the client's address, field_map's `email` first."""
        return (self.field_map(module)['email'],)

    def visible(self, module: str, client_name: str) -> bool: ...

    def stage_class(self, module: str, stage: str) -> Literal['open', 'closed', 'hidden']: ...

    def record_flags(self, module: str, record_id: str, client_name: str) -> dict:
        """What can be done on an order: added to its summary."""

    def contact_flags(self, contact_id: str, client_name: str) -> dict: ...

    def cache_scope(self) -> tuple:
        """Everything the answers above depend on."""


class CrmGmailPolicy(GmailPolicy):
    """The service engine: its source modules, only ZZ TEST clients in test-only, no closed records."""

    def __init__(self):
        self.test_only = flags.engine_test_only()
        self.enabled = flags.engine_mode() != 'off'

    def modules(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(module for module in flags.sources_allowed() if module in SOURCE_FIELD_MAPS))

    def field_map(self, module: str) -> dict:
        return CONTACT_FIELD_MAP if module == 'Contacts' else SOURCE_FIELD_MAPS[module]

    def visible(self, module: str, client_name: str) -> bool:
        return not self.test_only or is_test_name(client_name)

    def stage_class(self, module: str, stage: str) -> Literal['open', 'closed', 'hidden']:
        closed = CLOSED_STAGE_PATTERN.search(stage) or stage.casefold().startswith(('closed', 'spam'))
        return 'hidden' if closed else 'open'

    def record_flags(self, module: str, record_id: str, client_name: str) -> dict:
        return {'actionable': self.enabled}

    def contact_flags(self, contact_id: str, client_name: str) -> dict:
        return {}

    def cache_scope(self) -> tuple:
        return flags.org_id(), self.test_only, self.enabled


class GmailAPIView(EngineAPIView):
    """A view of the Gmail add-on: a verified Google identity, 404 while the integration is off, no caching."""

    http_method_names = ['post']
    authentication_classes = [GoogleIdentityAuthentication]
    throttle_classes = [*EngineAPIView.throttle_classes, GmailIdentityThrottle]
    allowed_callers = {'POST': frozenset({'gmail'})}

    def initial(self, request, *args, **kwargs):
        if not flags.gmail_enabled():
            raise Http404
        super().initial(request, *args, **kwargs)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response


class GmailContextView(GmailAPIView):
    policy_class = CrmGmailPolicy
    partial_cache_ttl = 0   # an answer with a failed module is not cached

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.policy = self.policy_class()
        self.budget = limits.Budget(time.monotonic() + LOOKUP_BUDGET_S)

    def post(self, request, format=None):
        body = ContextRequest(data=request.data if isinstance(request.data, dict) else {})
        if not body.is_valid():
            return Response(_bad_request(body.errors), status=400)
        email = body.validated_data['email'].casefold()
        found, partial = self.lookup(('Contacts', *self.policy.modules()), email)
        if not found:
            return self.unavailable()
        contacts = found.pop('Contacts', [])
        return Response({'ok': True, 'api_version': API_VERSION, 'contacts': contacts,
                         'records': [record for records in found.values() for record in records],
                         'partial': partial})

    def unavailable(self) -> Response:
        return Response({'ok': False, 'detail': 'zoho_unavailable', 'message': messages.ZOHO_UNAVAILABLE}, status=503)

    def lookup(self, modules: tuple[str, ...], email: str) -> tuple[dict[str, list[dict]], bool]:
        """({module: summaries} of the modules that could be read, some module failed or was cut)."""
        key = lookup_key(self.policy, modules, email)
        cached = cache.get(key)
        if cached is not None:
            return cached
        found = {}
        partial = False
        for module in modules:
            try:
                rows = self.find_rows(module, email)
            except (zoho.ZohoTransient, zoho.ZohoPermanent) as exc:
                logger.warning('crm_gmail_context_incomplete module=%s code=%s', module, exc.code)
                partial = True
                continue
            partial = partial or len(rows) >= SEARCH_LIMIT
            found[module] = self.summaries(rows, module, email)
        ttl = self.partial_cache_ttl if partial else LOOKUP_CACHE_TTL
        if found and ttl:
            cache.set(key, (found, partial), ttl)
        return found, partial

    def find_rows(self, module: str, email: str) -> list[dict]:
        field_map = self.policy.field_map(module)
        email_fields = self.policy.email_fields(module)
        fields = [*email_fields, field_map['client_name'], 'Created_Time']
        if module != 'Contacts':
            fields += [NAME_FIELDS.get(module, 'Name'), field_map.get('contact_lookup'), STAGE_FIELDS.get(module)]
        if module == GAQL_MODULE:
            fields.append('GET_A_QUOTE_LEADS')
        fields = list(dict.fromkeys(field for field in fields if field))
        terms = [f'({name}:equals:{zoho.criteria_value(email)})' for name in email_fields]
        criteria = terms[0] if len(terms) == 1 else f'({"or".join(terms)})'
        return zoho.search(module, criteria, fields=fields, per_page=SEARCH_LIMIT, timeout=self.budget.timeout())

    def summaries(self, rows: list[dict], module: str, email: str) -> list[dict]:
        """Newest first, closed ones last, at most RESULT_LIMIT."""
        field_map = self.policy.field_map(module)
        email_fields = self.policy.email_fields(module)
        found = {}
        for row in sorted(rows, key=_recency, reverse=True):
            row_id = _record_id(row.get('id'))
            # Zoho Search's equals can return similar email addresses. Require an exact match in one of the fields.
            if not row_id or row_id in found or not any(
                    isinstance(row.get(name), str) and row[name].casefold() == email for name in email_fields):
                continue
            summary = self.summary(row, row_id, module, field_map)
            if summary is not None:
                found[row_id] = summary
        return sorted(found.values(), key=lambda summary: summary.get('closed', False))[:RESULT_LIMIT]

    def summary(self, row: dict, row_id: str, module: str, field_map: dict) -> dict | None:
        """None: not to be shown."""
        client = _text(zoho_text(row.get(field_map['client_name'])))
        if not self.policy.visible(module, client):
            return None
        if module == 'Contacts':
            return self.contact_summary(row_id, client)
        return self.order_summary(row, row_id, client, module, field_map)

    def contact_summary(self, contact_id: str, name: str) -> dict:
        return {'id': contact_id, 'name': name or 'Contact', 'record_url': zoho.record_url('Contacts', contact_id),
                **self.policy.contact_flags(contact_id, name)}

    def order_summary(self, row: dict, row_id: str, client: str, module: str, field_map: dict) -> dict | None:
        stage = _text(row.get(STAGE_FIELDS.get(module, '')))
        if not stage and module == GAQL_MODULE:
            stage = _text(row.get('GET_A_QUOTE_LEADS'))
        stage_class = self.policy.stage_class(module, stage)
        if stage_class == 'hidden':
            return None
        offered = self.policy.record_flags(module, row_id, client)
        if stage_class == 'closed':   # shown only for what can still be done with it, never for a new service
            offered = {**offered, 'actionable': False}
            if not any(offered.values()):
                return None
            offered['closed'] = True
        related = row.get(field_map.get('contact_lookup', ''))
        label = MODULE_LABELS.get(module, 'Get a Quote' if module == GAQL_MODULE else module.replace('_', ' '))
        return {'id': row_id, 'module': module, 'module_label': label,
                'name': _text(row.get(NAME_FIELDS.get(module, 'Name'))) or client or label,
                'stage': stage, 'record_url': source_url(module, row_id),
                'contact_id': _record_id(related.get('id') if isinstance(related, dict) else related),
                'contact_name': _text(zoho_text(related)) if isinstance(related, dict) else '',
                **offered}


def lookup_key(policy: GmailPolicy, modules: tuple[str, ...], email: str) -> str:
    return f'crm:gmail:context:{pii_hash(repr((policy.cache_scope(), modules, email)))}'


def _text(value) -> str:
    return ' '.join(value.split())[:160] if isinstance(value, str) else ''


def _record_id(value) -> str | None:
    value = str(value or '')
    return value if RECORD_ID.fullmatch(value) else None


def _recency(row: dict) -> tuple[float, int]:
    try:
        created = parse_datetime(row.get('Created_Time') or '')
    except (TypeError, ValueError):
        created = None
    return (created.timestamp() if created and created.tzinfo else 0.0, int(_record_id(row.get('id')) or 0))

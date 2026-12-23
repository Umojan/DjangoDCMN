"""Engine HTTP API under /api/crm/v1/ (DESIGN §8.1–8.3), called by the Zoho buttons through the Connection
`dcmn_api` (header `X-DCMN-Key`).

Every body carries `message`, the sentence the Deluge function shows the manager (§7.14). The engine itself
audits each related-services call in `EngineRequest`; this module audits what it refuses before the engine
(a bad body, a caller outside its scope) and every minted panel link. Logs carry codes and ids only.
"""

import codecs
import logging
import math
import re
import time

from django.core.cache import cache
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied, SuspiciousOperation
from django.http import Http404, JsonResponse, UnreadablePostError
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import (
    APIException, AuthenticationFailed, MethodNotAllowed, NotAuthenticated, ParseError, PermissionDenied,
    Throttled, UnsupportedMediaType,
)
from rest_framework.parsers import JSONParser
from rest_framework.permissions import SAFE_METHODS
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.utils import json as drf_json
from rest_framework.views import APIView, set_rollback

from quotes import plan
from quotes.antispam import client_ip
from quotes.models import QuoteSubmission
from quotes.render import ET

from . import engine, flags, limits, messages, sources, zoho
from .alerts import alert_ops, check_beat, fast_sends
from .auth import ActionKeyAuthentication, CallerKeyThrottle, CallerScope
from .gmail_auth import GmailIdentity, GmailIdentityThrottle, GoogleIdentityAuthentication
from .models import EngineRequest
from .panel.tokens import ACTION as PANEL_ACTION, TOKEN_MAX_AGE_S, make_panel_url
from .redact import redact_result
from .registry import NO_TARGET
from .sources import SourceNotAllowed, SourceNotFound, SourceRef
from .writeback import current_links

logger = logging.getLogger(__name__)

API_VERSION = 'rs.v1'
API_TRIGGERS = ('zoho_button', 'create_all')
API_MODES = ('create', 'preview', 'suggest')
# A Zoho button's source read, a cold-token refresh included, inside one deadline: Zoho kills a Button function
# after 10 s (functions/limits-quotas), so the read never takes more than this.
SOURCE_READ_BUDGET_S = 6.0
PANEL_LINKS_KEY = 'crm:panel:links:{hour}'
DONE_LINK_STATES = ('created', 'adopted')
RUNNING_JOB_STATES = ('accepted', 'running')

SCOPE_MESSAGE = 'This DCMN key may not do this. Nothing was created.'
THROTTLED_MESSAGE = 'Too many DCMN requests in the last minute. Nothing was created. Wait a moment and try again.'
BAD_REQUEST_MESSAGE = 'DCMN could not read this request. Nothing was created. Tell Vlad.'
INTERNAL_MESSAGE = 'DCMN hit an error. Nothing was duplicated. Try again in a minute; if it repeats, tell Vlad.'
JOB_NOT_FOUND_MESSAGE = 'This DCMN job was not found. Refresh the record and try again.'
BAD_ACTION_MESSAGE = 'The DCMN panel only adds services. Use Add service… again.'
PANEL_OPENING_MESSAGE = 'Opening the DCMN panel…'
OPTIONS_IGNORED_WARNING = 'options_ignored: options are accepted from the DCMN panels only'
# Any exception that is not DRF's own: the Deluge function shows `message` only from a JSON body, so never
# Django's HTML 500 page. Copy it (`dict(INTERNAL_BODY)`) before use.
INTERNAL_BODY = {'ok': False, 'detail': 'internal', 'message': INTERNAL_MESSAGE}
# Django's SuspiciousOperation (over DATA_UPLOAD_MAX_NUMBER_FIELDS query fields, …): the caller's fault, a 400 as
# Django itself would answer, never the 500 of a crash. Copy it before use.
SUSPICIOUS_BODY = {'ok': False, 'detail': 'bad_request', 'message': BAD_REQUEST_MESSAGE}

# APIException → (detail, message) of the JSON body.
EXCEPTION_BODIES = (
    ((NotAuthenticated, AuthenticationFailed), 'unauthorized', messages.DISABLED),
    ((PermissionDenied, DjangoPermissionDenied), 'scope', SCOPE_MESSAGE),
    ((Throttled,), 'throttled', THROTTLED_MESSAGE),
    ((ParseError, UnsupportedMediaType), 'bad_request', BAD_REQUEST_MESSAGE),
    ((MethodNotAllowed,), 'method_not_allowed', BAD_REQUEST_MESSAGE),
)


# A NUL (Postgres jsonb refuses `\u0000`) or an unpaired surrogate (no UTF-8 form: the audit row and the JSON
# answer that echoes it both fail to encode).
UNSTORABLE_TEXT = re.compile('[\x00\ud800-\udfff]')


class SafeJSONParser(JSONParser):
    """JSONParser for the small bodies the Zoho buttons send. Auth reads the body before the key is checked
    (`crm.auth._count_ignored_tokens`), so whatever anyone sends ends here as a ParseError (400 with a key, 401
    without), never a crash or a 500 further on:
    - no more than MAX_BYTES is read, a keyless body included (DRF hands the parser the raw request stream, so
      Django's DATA_UPLOAD_MAX_MEMORY_SIZE never applies);
    - only a charset in TEXT_ENCODINGS is read (Deluge sends none, so UTF-8): a codec that is not a text
      encoding (`zlib`, `bz2`, `rot13`) is never decompressed, and a slow one (`punycode` decodes in quadratic
      time, about a second for 64 KiB) never runs; the body is not even read;
    - nesting past MAX_DEPTH is refused: `json` itself raises RecursionError, not the ValueError DRF converts, at
      thousands of levels, and DRF's `str()` of a field value hits Python's stack guard a little below that;
    - a string or key holding UNSTORABLE_TEXT, or a number that overflows to infinity, is refused."""

    MAX_BYTES = 64 * 1024   # a button body is under 1 KB
    MAX_DEPTH = 32          # a button body nests 2 deep
    # `codecs.lookup(charset).name` of the charsets a JSON body may come in; any other is refused unread.
    TEXT_ENCODINGS = frozenset({'utf-8', 'utf-8-sig', 'utf-16', 'utf-16-le', 'utf-16-be', 'utf-32', 'utf-32-le',
                                'utf-32-be', 'ascii', 'iso8859-1', 'cp1252'})

    def parse(self, stream, media_type=None, parser_context=None):
        encoding = (parser_context or {}).get('encoding') or 'utf-8'
        try:
            accepted = codecs.lookup(encoding).name in self.TEXT_ENCODINGS
        except LookupError:
            accepted = False
        if not accepted:
            raise ParseError('JSON parse error - charset not accepted')
        raw = b''
        try:
            while len(raw) <= self.MAX_BYTES:   # a stream may return less than asked before its end
                chunk = stream.read(self.MAX_BYTES + 1 - len(raw))
                if not chunk:
                    break
                raw += chunk
        except UnreadablePostError:   # the client went away mid-body
            raise ParseError('JSON parse error - body cut short') from None
        if len(raw) > self.MAX_BYTES:
            raise ParseError(f'JSON parse error - body over {self.MAX_BYTES} bytes')
        try:
            text = raw.decode(encoding)
            data = drf_json.loads(text, parse_constant=drf_json.strict_constant if self.strict else None)
        except RecursionError:
            raise ParseError('JSON parse error - nested too deeply') from None
        except (LookupError, ValueError) as exc:   # UnicodeDecodeError and JSONDecodeError are ValueErrors
            raise ParseError(f'JSON parse error - {type(exc).__name__}') from None
        check_parsed_body(data, self.MAX_DEPTH)
        return data


def check_parsed_body(data, max_depth: int) -> None:
    """ParseError at the first container deeper than `max_depth`, or the first unstorable string, key or number;
    walked without recursion."""
    stack = [(data, 1)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, (dict, list)):
            if depth > max_depth:
                raise ParseError('JSON parse error - nested too deeply')
            if isinstance(node, dict):
                stack.extend((key, depth) for key in node)
                node = node.values()
            stack.extend((item, depth + 1) for item in node)
        elif isinstance(node, str):
            if UNSTORABLE_TEXT.search(node):
                raise ParseError('JSON parse error - a NUL or an unpaired surrogate')
        elif isinstance(node, float) and not math.isfinite(node):
            raise ParseError('JSON parse error - number out of range')


class Refusal(Exception):
    """A gate said no before the engine ran: answered as `{"ok": false, "detail": code, "message": …}`."""

    def __init__(self, http_status: int, code: str, message: str):
        super().__init__(code)
        self.http_status = http_status
        self.code = code
        self.message = message

    def body(self) -> dict:
        return {'ok': False, 'detail': self.code, 'message': self.message}


# --- Shared with the panel ------------------------------------------------------------------------

def gate_source(module: str, record_id: str, *, timeout: zoho.Timeout | None = None) -> SourceRef:
    """The §7.8 step 3 gates for a read of one source (engine off, module, circuit, test-only); one Zoho GET.

    Without `timeout` (a Zoho button) a cold-token refresh and the GET share SOURCE_READ_BUDGET_S.
    """
    if flags.engine_mode() == 'off':
        raise Refusal(503, 'disabled', messages.DISABLED)
    try:
        sources.check_allowed(module)
    except SourceNotAllowed:
        raise Refusal(403, 'source_not_allowed', messages.SOURCE_NOT_ALLOWED) from None
    if zoho.circuit_is_open():
        raise Refusal(503, 'zoho_unavailable', messages.ZOHO_UNAVAILABLE)
    try:
        if timeout is None:
            budget = limits.Budget(time.monotonic() + SOURCE_READ_BUDGET_S)
            if not cache.get(zoho.TOKEN_CACHE_KEY):
                zoho.refresh_token(budget.timeout())
            timeout = budget.timeout()
        src = sources.resolve(module, record_id, timeout=timeout)
    except SourceNotFound:
        raise Refusal(404, 'source_not_found', messages.SOURCE_NOT_FOUND) from None
    except (zoho.ZohoTransient, zoho.ZohoPermanent):
        raise Refusal(503, 'zoho_unavailable', messages.ZOHO_UNAVAILABLE) from None
    if flags.engine_test_only() and not sources.is_test(src):
        raise Refusal(403, 'test_only', messages.TEST_ONLY)
    return src


def record_call(*, caller: str, mode: str, http_status: int, code: str, body: dict, caller_key_id: str = '',
                ip: str | None = None, trigger: str = '', source: SourceRef | None = None, module: str = '',
                record_id: str = '', actor: dict | None = None, services: list | None = None,
                started: float | None = None, state: str | None = None) -> EngineRequest:
    """Audit a finished call that `engine.handle` did not see: a refusal, a minted link, a dismissal, a crash."""
    return EngineRequest.objects.create(
        caller=caller[:12], trigger=trigger[:40], mode=mode[:8], actor=actor or {}, caller_key_id=caller_key_id[:8],
        ip=ip, source_key=source.key if source else '', source_module=(source.module if source else module)[:64],
        source_record_id=(source.record_id if source else record_id)[:32], services_requested=services or [],
        state=state or ('done' if http_status < 400 else 'refused'), result=redact_result(body),
        http_status=http_status,
        error_code=code[:40], finished_at=timezone.now(),
        duration_ms=int((time.monotonic() - started) * 1000) if started is not None else None,
    )


def done_by(link) -> str:
    """`JD · button · 26 Nov 10:45` for a created or linked service; '' otherwise."""
    if link is None or link.state not in DONE_LINK_STATES:
        return ''
    actor = link.actor or {}
    who = actor.get('initials') or ('DCMN' if link.caller in ('system', 'rules') else '')
    when = (link.done_at or link.updated_at or timezone.now()).astimezone(ET)
    return ' · '.join(part for part in (who, messages.trigger_word(link.trigger), f'{when.day} {when:%b %H:%M}')
                      if part)


def source_lines(src: SourceRef) -> list[dict]:
    """Requested services first (in order), then any other service already linked to this source."""
    links = current_links(src.key)
    leads = plan.carriers(src.quote.lines.all(), links) if src.kind == 'quote' and src.quote is not None else {}
    lines = []
    for key in dict.fromkeys([*src.requested, *links]):
        link = links.get(key)
        lead, lead_link = leads.get(key, (key, link))
        carried = lead != key and (link is None or link.state in ('suggested', plan.MOVED))
        state = link.state if link else ('no_target' if key in NO_TARGET else 'requested')
        lines.append({
            'service': key, 'label': messages.label(key), 'requested': key in src.requested, 'state': state,
            'target_url': _open_url(lead_link if carried else link), 'done_by': done_by(link), 'carried_by': messages.label(lead) if carried else '',
            'lead_state': lead_link.state if lead_link else '',
            'candidates': list(link.candidates or []) if link and link.state == 'needs_decision' else [],
            'link_id': link.pk if link else None,
        })
    return lines


def _open_url(link) -> str | None:
    """The card of a link; that of a lead moved out of this source is where it was moved to."""
    if link is None:
        return None
    moved = (link.overrides or {}).get('moved_url') if link.state == plan.MOVED else ''
    return moved or link.target_url or None


def lines_message(lines: list[dict]) -> str:
    active = [line for line in lines if line['state'] not in ('no_target', *plan.GONE_STATES)]
    done = [line for line in active if (line['lead_state'] if line['carried_by'] else line['state']) in DONE_LINK_STATES]
    return f'{len(done)} of {len(active)} services are in Zoho.' if active else messages.NOTHING_TO_DO


def _ref_label(source_key: str) -> str:
    if source_key.startswith('qr:') and source_key[3:].isdigit():
        return QuoteSubmission.objects.filter(pk=int(source_key[3:])).values_list('reference', flat=True).first() or ''
    return ''


def job_answer(job: EngineRequest) -> dict:
    """The polled state of a job; queued services show their link's current outcome (read-only)."""
    stored = dict(job.result or {})
    results = list(stored.get('results') or [])
    state, message = job.state, stored.get('message') or messages.IN_PROGRESS
    if job.state in RUNNING_JOB_STATES and job.source_key and results:
        links = current_links(job.source_key)
        results = [engine.link_result(links[r['service']]) if r.get('status') == 'queued' and r.get('service')
                   in links else r for r in results]
        state = engine.overall_state(results)
        message = messages.message_for(results, mode=job.mode, ref=job.ref, ref_label=_ref_label(job.source_key))
    return {'ok': (job.http_status or 200) < 400, 'job_id': str(job.public_id), 'ref': job.ref, 'state': state,
            'message': message, 'open_url': engine.open_url(results) if state != 'running' else None,
            'results': results}


# --- Request bodies -------------------------------------------------------------------------------

class _SourceField(serializers.Serializer):
    module = serializers.CharField(max_length=64)
    id = serializers.RegexField(r'^\d{1,32}$')


class _ActorField(serializers.Serializer):
    zoho_user_id = serializers.CharField(max_length=32, required=False, allow_blank=True)
    email = serializers.CharField(max_length=254, required=False, allow_blank=True)


class RelatedServicesRequest(serializers.Serializer):
    """Exactly what `crm/deluge/dcmn_create_service.dg` sends (DESIGN §8.2)."""

    api_version = serializers.ChoiceField(choices=[API_VERSION])
    source = _SourceField()
    services = serializers.ListField(child=serializers.CharField(max_length=24), min_length=1, max_length=20)
    mode = serializers.ChoiceField(choices=API_MODES, default='create')
    trigger = serializers.ChoiceField(choices=API_TRIGGERS, required=False)
    actor = _ActorField(required=False)
    client_request_id = serializers.CharField(max_length=140, required=False, allow_blank=True)
    options = serializers.DictField(required=False)

    def validate(self, data):
        data.setdefault('trigger', 'create_all' if data['services'] == ['*'] else 'zoho_button')
        return data


class PanelLinkRequest(serializers.Serializer):
    """Exactly what `crm/deluge/dcmn_open_panel.dg` sends (DESIGN §8.3)."""

    source = _SourceField()
    actor = _ActorField(required=False)
    action = serializers.CharField(max_length=40)


# --- Views ----------------------------------------------------------------------------------------

class EngineAPIView(APIView):
    """Key auth, caller scope, `crm_key` throttle; every error body is `{ok, detail, message}`, a crash included
    (JSON 500, never Django's HTML page, DEBUG or not)."""

    authentication_classes = [ActionKeyAuthentication]
    permission_classes = [CallerScope]
    throttle_classes = [CallerKeyThrottle]
    parser_classes = [SafeJSONParser]
    renderer_classes = [JSONRenderer]   # never the browsable HTML, whatever Accept Zoho's invokeurl sends
    allowed_callers: dict[str, frozenset[str]] = {}
    _audited = False                    # this call already has its EngineRequest (an audit, or engine.handle)
    _audit_fields: dict = {}            # what a crash audit knows of the call so far; a view assigns its own dict

    def dispatch(self, request, *args, **kwargs):
        try:
            with fast_sends():   # an alert never pushes the reply past Zoho's 10 s function limit
                response = super().dispatch(request, *args, **kwargs)
                if isinstance(response, Response):
                    response.render()   # an unencodable body fails here, inside this try, not in Django's handler
                return response
        except SuspiciousOperation as exc:   # outside DRF's own try, as below
            self.log_suspicious(exc, request.method)
            set_rollback()
            return JsonResponse(dict(SUSPICIOUS_BODY), status=status.HTTP_400_BAD_REQUEST)
        except Exception:   # outside DRF's own try: request set-up, finalize_response, rendering
            logger.exception('crm_api_unhandled view=%s method=%s stage=dispatch', type(self).__name__,
                             request.method)
            set_rollback()
            return JsonResponse(dict(INTERNAL_BODY), status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def initial(self, request, *args, **kwargs):
        try:
            check_beat()   # one of the three places that notice a stopped beat (DESIGN §12.1)
        except Exception:
            logger.exception('crm_api_beat_check_failed')
        super().initial(request, *args, **kwargs)

    def permission_denied(self, request, message=None, code=None):
        if request.successful_authenticator is not None:   # a known key outside its scope
            body = {'ok': False, 'detail': 'scope', 'message': SCOPE_MESSAGE}
            self.audit(request, http_status=403, code='scope', body=body)
            logger.warning('crm_scope_refused caller=%s method=%s view=%s', request.user, request.method,
                           type(self).__name__)
        super().permission_denied(request, message=message, code=code)

    def handle_exception(self, exc):
        if isinstance(exc, SuspiciousOperation):   # DRF would re-raise it, and Django would answer an HTML 400
            return self.suspicious(exc)
        if not isinstance(exc, (APIException, Http404, DjangoPermissionDenied)):   # DRF would re-raise these
            return self.internal_error(exc)
        response = super().handle_exception(exc)
        detail, message = 'error', INTERNAL_MESSAGE
        for classes, code, text in EXCEPTION_BODIES:
            if isinstance(exc, classes):
                detail, message = code, text
                break
        else:
            if response.status_code == 404:   # DRF's NotFound or Django's Http404
                detail, message = 'not_found', JOB_NOT_FOUND_MESSAGE
        response.data = {'ok': False, 'detail': detail, 'message': message}
        return response

    def internal_error(self, exc: Exception) -> Response:
        """A crash in auth, a gate or a handler: logged with its traceback, audited once (a keyed POST), answered
        as JSON."""
        logger.error('crm_api_unhandled view=%s method=%s', type(self).__name__, self.request.method, exc_info=exc)
        return self.failure_response(dict(INTERNAL_BODY), status.HTTP_500_INTERNAL_SERVER_ERROR, 'internal',
                                     state='failed')

    def suspicious(self, exc: SuspiciousOperation) -> Response:
        """Too many query fields and the like: logged without a traceback, answered as a JSON 400. Auth reads the
        query string before it checks the key, so such a call is normally keyless and never written."""
        self.log_suspicious(exc, self.request.method)
        return self.failure_response(dict(SUSPICIOUS_BODY), status.HTTP_400_BAD_REQUEST, 'bad_request')

    def log_suspicious(self, exc: SuspiciousOperation, method: str) -> None:
        logger.warning('crm_api_suspicious view=%s method=%s kind=%s', type(self).__name__, method,
                       type(exc).__name__)

    def failure_response(self, body: dict, http_status: int, code: str, state: str | None = None) -> Response:
        """The answer to an exception DRF does not handle itself, audited once (a keyed POST)."""
        set_rollback()
        # Audited only once a key matched: a failure before that (auth itself, or no/wrong key) is never written,
        # so a keyless caller cannot add rows, and `request.user` is not re-run (`_authenticator` is set by DRF's
        # `_authenticate` on a finished auth only). GETs are never audited (polls).
        keyed = vars(self.request).get('_authenticator') is not None
        if keyed and self.request.method not in SAFE_METHODS and not self._audited:
            try:
                self.audit(self.request, http_status=http_status, code=code, body=body, state=state,
                           **self._audit_fields)
            except Exception:   # the database itself may be what failed: the answer still goes out
                logger.exception('crm_api_audit_failed view=%s', type(self).__name__)
        response = Response(body, status=http_status)
        response.exception = True
        return response

    def caller(self, request) -> str:
        return getattr(request.user, 'caller', '')

    def actor(self, request, data: dict) -> dict:
        actor = data.get('actor') or {}
        return {'kind': f'{self.caller(request)}_user', 'zoho_user_id': actor.get('zoho_user_id', ''),
                'email': actor.get('email', '')}

    def audit(self, request, *, http_status: int, code: str, body: dict, mode: str = '', **fields) -> EngineRequest:
        """An EngineRequest for a call the engine did not see (invariant 10)."""
        row = record_call(caller=self.caller(request), caller_key_id=str(request.auth or ''), ip=client_ip(request),
                          mode=mode or request.method.lower(), http_status=http_status, code=code, body=body,
                          **fields)
        self._audited = True
        return row


def _bad_request(errors) -> dict:
    return {'ok': False, 'detail': 'bad_request', 'errors': errors, 'message': BAD_REQUEST_MESSAGE}


class RelatedServicesView(EngineAPIView):
    """POST create/preview/suggest (the engine); GET status ?module=&id= (lines of one source)."""

    http_method_names = ['get', 'post']
    allowed_callers = {'POST': frozenset({'zoho'}), 'GET': frozenset({'zoho', 'gmail'})}

    def post(self, request, format=None):
        body = RelatedServicesRequest(data=request.data if isinstance(request.data, dict) else {})
        if not body.is_valid():
            answer = _bad_request(body.errors)
            self.audit(request, http_status=400, code='bad_request', body=answer, mode='create')
            return Response(answer, status=status.HTTP_400_BAD_REQUEST)
        data = body.validated_data
        warnings = []
        if data.get('options'):
            warnings.append(OPTIONS_IGNORED_WARNING)
            logger.warning('crm_options_ignored caller=%s', self.caller(request))
        try:
            result = engine.handle(
                (data['source']['module'], data['source']['id']), data['services'], mode=data['mode'],
                trigger=data['trigger'], caller=self.caller(request), actor=self.actor(request, data),
                client_request_id=data.get('client_request_id') or None, ip=client_ip(request),
                caller_key_id=str(request.auth or ''),
            )
        except Exception:   # the engine has already saved its EngineRequest as failed
            logger.exception('crm_related_services_failed')
            return Response(dict(INTERNAL_BODY), status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        self._audited = True   # engine.handle saved this call's EngineRequest
        answer = result.body
        if warnings:
            answer = {**answer, 'warnings': [*answer.get('warnings', []), *warnings]}
            try:
                EngineRequest.objects.filter(pk=result.request.pk).update(result=redact_result(answer))
            except Exception:   # the services are already in Zoho: the manager still gets the answer
                logger.exception('crm_warnings_store_failed request=%s', result.request.pk)
        return Response(answer, status=result.http_status)

    def get(self, request, format=None):
        source = _SourceField(data={'module': request.query_params.get('module', ''),
                                    'id': request.query_params.get('id', '')})
        if not source.is_valid():
            return Response(_bad_request(source.errors), status=status.HTTP_400_BAD_REQUEST)
        try:
            src = gate_source(source.validated_data['module'], source.validated_data['id'])
        except Refusal as refusal:
            return Response(refusal.body(), status=refusal.http_status)
        lines = source_lines(src)
        return Response({'ok': True, 'source': {'kind': src.kind, 'key': src.key, 'ref_label': src.ref_label},
                         'lines': lines, 'message': lines_message(lines)})


class JobView(EngineAPIView):
    """GET jobs/<uuid:job_id>/: the state of one engine call (polled every 2 s for up to 60 s)."""

    http_method_names = ['get']
    allowed_callers = {'GET': frozenset({'zoho'})}

    def get(self, request, job_id, format=None):
        job = EngineRequest.objects.filter(public_id=job_id).first()
        if job is None:
            return Response({'ok': False, 'detail': 'not_found', 'message': JOB_NOT_FOUND_MESSAGE},
                            status=status.HTTP_404_NOT_FOUND)
        return Response(job_answer(job))


class PanelLinkView(EngineAPIView):
    """POST panel-links/: a single-use 900 s link to the "Add service…" panel (action `add_service` only)."""

    http_method_names = ['post']
    authentication_classes = [ActionKeyAuthentication, GoogleIdentityAuthentication]
    throttle_classes = [*EngineAPIView.throttle_classes, GmailIdentityThrottle]
    allowed_callers = {'POST': frozenset({'zoho', 'gmail'})}

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if self.caller(request) == 'gmail' and not isinstance(request.user, GmailIdentity):
            self.permission_denied(request)

    def actor(self, request, data: dict) -> dict:
        if isinstance(request.user, GmailIdentity):
            return {'kind': 'gmail_user', 'email': request.user.email, 'gmail_actor_id': request.user.actor_id}
        return super().actor(request, data)

    def post(self, request, format=None):
        started = time.monotonic()
        body = PanelLinkRequest(data=request.data if isinstance(request.data, dict) else {})
        audit = {'mode': 'panel', 'trigger': 'panel_link', 'started': started}
        self._audit_fields = audit   # a crash below is audited as a panel link (updated in place)
        if not body.is_valid():
            answer = _bad_request(body.errors)
            self.audit(request, http_status=400, code='bad_request', body=answer, **audit)
            return Response(answer, status=status.HTTP_400_BAD_REQUEST)
        data = body.validated_data
        module, record_id = data['source']['module'], data['source']['id']
        actor = self.actor(request, data)
        audit.update(module=module, record_id=record_id, actor=actor)
        if data['action'] != PANEL_ACTION:
            answer = {'ok': False, 'detail': 'bad_action', 'message': BAD_ACTION_MESSAGE}
            self.audit(request, http_status=400, code='bad_action', body=answer, **audit)
            return Response(answer, status=status.HTTP_400_BAD_REQUEST)
        try:
            src = gate_source(module, record_id)
        except Refusal as refusal:
            self.audit(request, http_status=refusal.http_status, code=refusal.code, body=refusal.body(), **audit)
            return Response(refusal.body(), status=refusal.http_status)
        url = make_panel_url({'module': module, 'id': record_id}, actor)
        answer = {'ok': True, 'url': url, 'expires_in': TOKEN_MAX_AGE_S, 'message': PANEL_OPENING_MESSAGE}
        # The stored copy never holds the token: it would open the panel for 15 minutes.
        self.audit(request, http_status=200, code='', body={**answer, 'url': '<minted>'}, source=src, **audit)
        try:
            _count_panel_link()
        except Exception:   # the link is minted and audited: a cache outage only loses the spike count
            logger.exception('panel_link_count_failed')
        return Response(answer)


def _count_panel_link() -> None:
    """`panel_link_spike` when more than CRM_PANEL_LINK_ALERT_HOUR links are minted in one clock hour."""
    hour = int(time.time() // 3600)
    key = PANEL_LINKS_KEY.format(hour=hour)
    if cache.add(key, 1, 3600 + 60):
        count = 1
    else:
        try:
            count = cache.incr(key)
        except ValueError:
            cache.add(key, 1, 3600 + 60)
            count = 1
    limit = flags.panel_link_alert_hour()
    if count > limit:
        logger.warning('panel_link_spike count=%s limit=%s', count, limit)
        alert_ops('panel_link_spike', str(hour), 'Many DCMN panel links minted',
                  f'{count} panel links were minted this hour (alert threshold {limit}). Links are still minted. '
                  'Check EngineRequest rows with trigger=panel_link by caller_key_id; rotate the key '
                  '(ZOHO-SETUP Z6) if the clicks are not the managers\'.')

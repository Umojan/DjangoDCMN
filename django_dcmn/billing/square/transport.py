"""HTTP to Square: the only billing module that imports `requests` (DESIGN §3.1).

Logs and exceptions carry the op, the path (ids only), the HTTP status and Square's code and field names: never
headers, bodies, query values, `detail` texts or the token (§3.5). Exceptions are raised `from None`, because
the texts of `requests` may hold a header.
"""

import logging
import re
import time
from typing import Protocol

import requests
from django.conf import settings
from urllib3.exceptions import NewConnectionError

from .. import flags
from .types import (SquareAuth, SquareConflict, SquareError, SquarePermanent, SquareTransient, SquareUnknown,
                    WriteBlocked)

logger = logging.getLogger(__name__)

Timeout = tuple[float, float]

SQUARE_VERSION = '2026-11-18'   # a new version is a PR with tests
HOSTS = {'sandbox': 'https://connect.squareupsandbox.com', 'production': 'https://connect.squareup.com'}
READ_TIMEOUT: Timeout = (3, 10)
WRITE_TIMEOUT: Timeout = (3, 20)
LINK_TIMEOUT: Timeout = (2, 4)
MAX_BODY = 2 * 1024 * 1024

CONFLICT_CODES = frozenset({'CONFLICT', 'VERSION_MISMATCH'})
TRANSIENT_CODES = frozenset({'RATE_LIMITED', 'INTERNAL_SERVER_ERROR', 'SERVICE_UNAVAILABLE', 'GATEWAY_TIMEOUT',
                             'REQUEST_TIMEOUT', 'TEMPORARY_ERROR'})
_CODE_RE = re.compile(r'[A-Z0-9_]{1,60}')
_FIELD_RE = re.compile(r'[A-Za-z0-9_.\[\]]{1,120}')
_TOKEN_RE = re.compile(r'[\x21-\x7e]+')


class Transport(Protocol):
    def request(self, op: str, method: str, path: str, *, json: dict | None = None, params: dict | None = None,
                timeout: tuple[float, float]) -> dict: ...


def configured() -> bool:
    """Square can be asked at all. `live` also needs the locations and the PII salt (flags.effective_mode)."""
    environment = flags.environment()
    if environment == 'fake':
        return getattr(settings, 'SQUARE_FAKE_ALLOWED', False) is True
    return bool(environment and flags.square_token())


def get_transport() -> Transport:
    environment = flags.environment()
    if environment == 'fake':
        if getattr(settings, 'SQUARE_FAKE_ALLOWED', False) is not True:
            raise WriteBlocked('fake_not_allowed')
        from . import fake

        return fake.current()
    if not configured():
        raise WriteBlocked('not_configured')
    return HttpTransport(environment)


class HttpTransport:
    def __init__(self, environment: str):
        self.environment = environment
        self.square_version = ''   # of the last response
        self.sleep = time.sleep

    def request(self, op: str, method: str, path: str, *, json: dict | None = None, params: dict | None = None,
                timeout: Timeout) -> dict:
        token = flags.square_token()
        if not _TOKEN_RE.fullmatch(token):   # it can not be a header, so it is not a token
            raise SquareAuth('BAD_TOKEN', op=op)
        headers = {'Authorization': f'Bearer {token}', 'Square-Version': SQUARE_VERSION,
                   'Content-Type': 'application/json', 'Accept': 'application/json',
                   'User-Agent': 'dcmn-billing/1'}
        status, codes, started = '-', '', time.monotonic()
        try:
            try:
                response = requests.request(method, HOSTS[self.environment] + path, headers=headers, params=params,
                                            json=json, timeout=timeout, allow_redirects=False)
            except requests.RequestException as exc:
                raise _no_answer(op, exc) from None
            status = response.status_code
            self.square_version = str(response.headers.get('Square-Version') or '')
            body = _body(response)
            if 200 <= status < 300 and body is not None and not body.get('errors'):
                return body
            raise error_from(op, status, body, retry_after=_seconds(response.headers.get('Retry-After')))
        except SquareError as exc:
            codes = exc.code
            raise
        finally:
            logger.info('square_call op=%s method=%s path=%s status=%s ms=%d codes=%s env=%s', op, method, path,
                        status, (time.monotonic() - started) * 1000, codes, self.environment)


def _no_answer(op: str, exc: requests.RequestException) -> SquareTransient:
    """Only an error that is surely before the request was sent is a plain transient one."""
    reason = getattr(exc.args[0], 'reason', None) if exc.args else None
    if isinstance(exc, requests.ConnectTimeout) or isinstance(reason, NewConnectionError):
        return SquareTransient('CONNECT', op=op)
    return SquareUnknown('TIMEOUT' if isinstance(exc, requests.Timeout) else 'NETWORK', op=op)


def _body(response) -> dict | None:
    if len(response.content) > MAX_BODY:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _seconds(value) -> float | None:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def error_from(op: str, status: int, body: dict | None, *, retry_after: float | None = None) -> SquareError:
    """The exception of an answer that is not a success (also of a 2xx that can not be read or holds errors)."""
    errors = (body or {}).get('errors')
    first = errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}
    code = _safe(_CODE_RE, first.get('code'))
    details = {'op': op, 'http_status': status, 'category': _safe(_CODE_RE, first.get('category')),
               'field': _safe(_FIELD_RE, first.get('field')), 'retry_after': retry_after}
    if 200 <= status < 300:   # Square may have done the work
        return SquareUnknown(code or 'bad_body', **details)
    kind = SquarePermanent
    if status == 401:
        kind = SquareAuth
    elif code == 'IDEMPOTENCY_KEY_REUSED':
        kind = SquarePermanent
    elif status == 409 or code in CONFLICT_CODES:
        kind = SquareConflict
    elif status in (408, 429) or status >= 500 or code in TRANSIENT_CODES:
        kind = SquareTransient
    return kind(code or f'HTTP_{status}', **details)


def _safe(pattern: re.Pattern, value) -> str:
    text = str(value or '')
    return text if pattern.fullmatch(text) else ''

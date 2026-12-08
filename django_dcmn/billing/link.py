"""The stable public link of an invoice (DESIGN §4.4). A Square link expires, so this one asks Square for a new one."""

import logging
import re
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET
from rest_framework.throttling import SimpleRateThrottle

from quotes.antispam import client_ip
from quotes.emails import OFFICE_PHONE

from . import flags
from .models import Invoice
from .square.client import client
from .square.transport import LINK_TIMEOUT
from .square.types import SquareError
from .sync import public_host
from .zoho_port import demo_mode

logger = logging.getLogger(__name__)

URL_KEY = 'billing:link:{invoice_id}:{token}'
URL_S = 5 * 60
LOCK_KEY = 'billing:link:lock:{invoice_id}'
LOCK_S = 10
CLOSED_DAYS = 30
TOKEN = re.compile(r'[A-Za-z0-9_-]{1,32}')   # models.new_link_token; PostgreSQL refuses other text (NUL)
TEMPLATE = 'billing/panel/link_closed.html'
DEMO_PATH = '/billing/panel/demo/'


class LinkThrottle(SimpleRateThrottle):
    scope = 'billing_link'

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': client_ip(request) or 'unknown'}


def stable_url(invoice: Invoice) -> str:
    """No HTTP call is made here."""
    base = str(getattr(settings, 'BASE_URL', '') or '').rstrip('/')
    return base + reverse('billing_link', args=[invoice.link_token])


@require_GET
def invoice_redirect(request, token: str) -> HttpResponse:
    if not LinkThrottle().allow_request(request, None):
        return _plain(request, 429)
    if not TOKEN.fullmatch(token):
        return _plain(request, 404)
    invoice = Invoice.objects.filter(link_token=token, environment=flags.environment(), mode='live').exclude(
        square_invoice_id='').first()
    if invoice is None or invoice.square_status in ('', 'DRAFT', 'DELETED') or _closed(invoice):
        return _plain(request, 404)
    url = DEMO_PATH if demo_mode() else _url(invoice)
    return _headers(HttpResponseRedirect(url)) if url else _plain(request, 404)


def _closed(invoice: Invoice) -> bool:
    return invoice.closed_at is not None and timezone.now() - invoice.closed_at > timedelta(days=CLOSED_DAYS)


def _url(invoice: Invoice) -> str:
    """Fresh from Square, or the last one when Square (or the app) is off. Only a page of Square."""
    stored = invoice.public_url if public_host(invoice.public_url) else ''
    if flags.effective_mode() == 'off':
        return stored
    key = URL_KEY.format(invoice_id=invoice.pk, token=invoice.link_token)
    cached = cache.get(key)
    if cached:
        return cached
    lock = LOCK_KEY.format(invoice_id=invoice.pk)
    if not cache.add(lock, 1, LOCK_S):
        return stored
    try:
        raw = client('read', tries=1, timeout=LINK_TIMEOUT).get_invoice(invoice.square_invoice_id)
    except SquareError as exc:
        logger.warning('billing_link_stale ref=%s code=%s', invoice.ref, exc.code)
        return stored
    finally:
        cache.delete(lock)
    if raw is None or not public_host(raw.public_url):
        if raw is not None and raw.public_url:
            logger.warning('billing_link_foreign_host ref=%s', invoice.ref)
        return stored
    cache.set(key, raw.public_url, URL_S)
    Invoice.objects.filter(pk=invoice.pk).update(public_url=raw.public_url[:500], public_url_at=timezone.now())
    return raw.public_url


def _plain(request, status: int) -> HttpResponse:
    context = {'phone': OFFICE_PHONE, 'email': getattr(settings, 'QUOTE_REPLY_TO', 'support@dcmobilenotary.com')}
    return _headers(render(request, TEMPLATE, context, status=status))


def _headers(response: HttpResponse) -> HttpResponse:
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'no-referrer'
    response['X-Robots-Tag'] = 'noindex'
    return response

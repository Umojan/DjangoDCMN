"""POST /api/square/webhook/ (DESIGN §4.1)."""

import logging

from django.db import transaction
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import events, flags

logger = logging.getLogger(__name__)

MAX_BODY = 256 * 1024


class BodyTooLarge(Exception):
    pass


def read_raw(request, cap: int) -> bytes:
    """The raw body. Without a Content-Length (a chunked proxy) Django would give an empty one."""
    length = request.META.get('CONTENT_LENGTH') or ''
    if length.isdigit():
        if int(length) > cap:
            raise BodyTooLarge
        return request.body
    stream = request.META.get('wsgi.input')
    body = stream.read(cap + 1) if stream is not None else b''
    if len(body) > cap:
        raise BodyTooLarge
    return body


@csrf_exempt
@require_POST
def square_webhook(request) -> HttpResponse:
    """Check, store, queue, answer: the work is done by a task."""
    try:
        body = read_raw(request, MAX_BODY)
    except BodyTooLarge:
        return HttpResponse(status=413)
    event, status = events.store(request.headers, body)
    if event is not None and flags.enabled():
        event_id = event.pk
        # robust: a broker that is down is not Square's problem; the tick finds the row.
        transaction.on_commit(lambda: _queue(event_id), robust=True)
    return HttpResponse(status=status)


def _queue(event_id: int) -> None:
    from .tasks.events import apply_square_event   # the task imports modules of the engine

    try:
        apply_square_event.delay(event_id)
    except Exception:   # outside a transaction on_commit runs at once and `robust` logs it too
        logger.exception('billing_event_not_queued event=%s', event_id)

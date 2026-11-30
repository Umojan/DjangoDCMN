"""The last guard under gunicorn: an exception that escapes Django's own handler becomes a JSON answer.

Django turns an exception inside `get_response` into a response itself, but `WSGIHandler.__call__` builds the
request before that, and building it can raise: `Content-Type: …; charset=zlib` with a query string (LookupError:
the query string is decoded with that codec), `charset=undefined` (UnicodeError), or `charset=utf-8` with more than
DATA_UPLOAD_MAX_NUMBER_FIELDS query fields (TooManyFieldsSent). Without this guard gunicorn answers its own HTML
500, which a Zoho button cannot read (the Deluge function shows `message` only from a JSON body).

Only a failure while the request is built from what the caller sent is the caller's fault (a 400, no traceback):
GuardedWSGIRequest marks it. Anything else that escapes (a URLconf that fails to import, a broken error handler)
is a server bug: a JSON 500, logged with its traceback.
"""

import json
import logging

from django.core.exceptions import SuspiciousOperation
from django.core.handlers.wsgi import WSGIRequest

logger = logging.getLogger('django_dcmn.wsgi')

# The same words as crm.api_views BAD_REQUEST_MESSAGE / INTERNAL_MESSAGE (a test keeps them equal); not imported,
# so the WSGI entry point does not load the CRM app.
BAD_REQUEST_BODY = {'ok': False, 'detail': 'bad_request',
                    'message': 'DCMN could not read this request. Nothing was created. Tell Vlad.'}
INTERNAL_BODY = {'ok': False, 'detail': 'internal',
                 'message': 'DCMN hit an error. Nothing was duplicated. Try again in a minute; if it repeats, '
                            'tell Vlad.'}


class RequestNotReadable(Exception):
    """Building the request from what the caller sent raised (a codec charset, too many query fields, …)."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


class GuardedWSGIRequest(WSGIRequest):
    """Django's WSGIRequest; an error raised while it reads the caller's headers and query string is a
    RequestNotReadable, so the guard can tell it from a server bug of the same type."""

    def __init__(self, environ):
        try:
            super().__init__(environ)
        except KeyError:
            raise   # a WSGI key the server left out (REQUEST_METHOD, wsgi.input): the server's bug, a 500
        except (SuspiciousOperation, LookupError, ValueError) as exc:
            raise RequestNotReadable(type(exc).__name__) from exc


def guarded_call(app, environ, start_response):
    """`app(environ, start_response)`; an exception raised before `start_response` was called is answered as
    JSON (400 for RequestNotReadable, 500 otherwise). Once it was called the headers are the app's, so the
    exception goes on to the server as before."""
    started = False

    def recording_start_response(status, headers, exc_info=None):
        nonlocal started
        started = True
        return start_response(status, headers, exc_info)

    try:
        return app(environ, recording_start_response)
    except Exception as exc:
        if started:
            raise
        if isinstance(exc, RequestNotReadable):
            logger.warning('wsgi_bad_request method=%s kind=%s', environ.get('REQUEST_METHOD', ''), exc.kind)
            status, body = '400 Bad Request', BAD_REQUEST_BODY
        else:
            logger.exception('wsgi_unhandled method=%s', environ.get('REQUEST_METHOD', ''))
            status, body = '500 Internal Server Error', INTERNAL_BODY
        content = json.dumps(body).encode()
        start_response(status, [('Content-Type', 'application/json'), ('Content-Length', str(len(content)))])
        return [content]

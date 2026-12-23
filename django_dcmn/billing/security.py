"""Login age and the login limit (DESIGN §1.12)."""

import hashlib
import logging
import time

from django.contrib import admin
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.core.cache import caches
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.connection import ConnectionProxy
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.csrf import csrf_failure as forbidden

from quotes.antispam import client_ip

logger = logging.getLogger(__name__)

cache = ConnectionProxy(caches, 'login')   # the same Redis with short timeouts: a login must not hang with it
AUTH_AT = 'billing_auth_at'
FRESH_S = 12 * 3600
MAX_FAILURES = 10                    # one user name from one address
MAX_FAILURES_WIDE = 50               # one user name from everywhere; one address with every name
FAILURES_WINDOW_S = 600
CLOCK_SKEW_S = 60   # the web service may run on more than one machine


def csrf_failure(request, reason=''):
    """CSRF_FAILURE_VIEW. A login makes every other open login form stale (a double click on Create Invoice opens two):
    whoever is signed in by then goes on to the page instead of a 403."""
    page = request.GET.get('next', '')
    if (request.path == reverse('admin:login') and request.user.is_authenticated and request.user.is_staff
            and url_has_allowed_host_and_scheme(page, {request.get_host()}, require_https=request.is_secure())):
        return HttpResponseRedirect(page)
    return forbidden(request, reason)


def login_is_fresh(request) -> bool:
    """The person signed in within 12 hours (send, detach, cancel)."""
    if not request.user.is_authenticated:
        return False
    stamp = request.session.get(AUTH_AT)
    return isinstance(stamp, int) and -CLOCK_SKEW_S <= time.time() - stamp <= FRESH_S


def stamp_login(sender, request, user, **kwargs) -> None:
    session = getattr(request, 'session', None)
    if session is not None:
        session[AUTH_AT] = int(time.time())


# --- Login limit --------------------------------------------------------------------------------------

class LoginLimitBackend:
    """The first of AUTHENTICATION_BACKENDS: refuses every password check over the limit, also HTTP Basic, which DRF
    accepts on the public API views. It loads no users: without `get_user` Django never stores it in a session."""

    def authenticate(self, request, username=None, password=None, **credentials):
        if _over_limit(request, username):
            raise PermissionDenied
        return None


class LimitedLoginForm(AdminAuthenticationForm):
    """Says why a login over the limit is refused."""

    def clean(self):
        if _over_limit(self.request, self.cleaned_data.get('username')):
            raise ValidationError('Too many failed logins. Try again in 10 minutes.', code='too_many')
        return super().clean()


def count_failure(sender, credentials, request=None, **kwargs) -> None:
    """What was refused is not counted: one address could else lock a login for everybody."""
    if not _over_limit(request, credentials.get('username')):
        for key, _limit in _limits(request, credentials.get('username')):
            _add(key)


def _limits(request, username) -> list[tuple[str, int]]:
    """The low limit needs both the name and the address, so that nobody can lock out a named person."""
    name = str(username or '').strip().lower()
    ip = (client_ip(request) if request is not None else None) or ''
    found = [('both', f'{name} {ip}', MAX_FAILURES), ('user', name, MAX_FAILURES_WIDE), ('ip', ip, MAX_FAILURES_WIDE)]
    return [(f'billing:login:{kind}:{hashlib.sha256(value.encode()).hexdigest()}', limit)
            for kind, value, limit in found if value.strip()]


def _over_limit(request, username) -> bool:
    """Without a cache, or with one that does not answer, the login still works."""
    try:
        return any(cache.get(key, 0) >= limit for key, limit in _limits(request, username))
    except Exception:
        logger.exception('billing_login_limit_unavailable')
        return False


def _add(key: str) -> None:
    try:
        if not cache.add(key, 1, FAILURES_WINDOW_S):
            cache.incr(key)
    except Exception:   # also an entry that expired between add and incr
        logger.warning('billing_login_failure_not_counted')


def install() -> None:
    """Called by apps.ready(): login form, the count of failures, user_logged_in stamp."""
    user_logged_in.connect(stamp_login, dispatch_uid='billing_auth_at')
    user_login_failed.connect(count_failure, dispatch_uid='billing_login_failed')
    admin.site.login_form = LimitedLoginForm
    admin.site.login_template = 'billing/panel/login.html'
    admin.site.site_header = 'DC Mobile Notary'

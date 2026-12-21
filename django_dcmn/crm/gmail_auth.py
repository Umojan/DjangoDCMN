"""Google identity for the Gmail add-on. Profiles and ID tokens never go into URLs or logs."""

import logging
from dataclasses import dataclass

import requests
from django.core.cache import cache
from google.auth import exceptions
from google.auth.transport.requests import Request
from google.oauth2 import id_token
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.throttling import SimpleRateThrottle

from quotes.antispam import pii_hash
from quotes.flags import pii_hash_salt

from . import flags
from .auth import CallerUser

logger = logging.getLogger(__name__)
GOOGLE_CERTS_URL = 'https://www.googleapis.com/oauth2/v1/certs'
CERT_CACHE_TTL = 300
CLOCK_SKEW_S = 10   # a fresh Apps Script token may be a few seconds ahead of this server's clock
ISSUERS = frozenset({'accounts.google.com', 'https://accounts.google.com'})


@dataclass(frozen=True)
class _CertResponse:
    status: int
    data: bytes


def _request_certificates(url, method='GET'):
    """Cache Google's public signing certificates for five minutes. Never cache an ID token."""
    if url != GOOGLE_CERTS_URL or method != 'GET':
        raise exceptions.TransportError('Unexpected Google signing certificate request')
    key = 'crm:gmail:google-oauth-certs'
    data = cache.get(key)
    if data is not None:
        return _CertResponse(200, data)
    with requests.Session() as session:
        response = Request(session)(GOOGLE_CERTS_URL, method='GET', timeout=(1, 2), allow_redirects=False)
        if response.status == 200:
            cache.set(key, response.data, CERT_CACHE_TTL)
        return _CertResponse(response.status, response.data)


class GmailIdentity(CallerUser):
    def __init__(self, subject: str, email: str):
        super().__init__('gmail')
        self.email = email
        self.actor_id = pii_hash('gmail:' + subject)[:32]


class GoogleIdentityAuthentication(BaseAuthentication):
    """Verify a Google Apps Script ID token and allow only explicitly configured staff."""

    def authenticate(self, request):
        authorization = get_authorization_header(request).split()
        if not authorization or authorization[0].lower() != b'bearer':
            return None
        client_id = flags.gmail_oauth_client_id()
        allowed_emails = flags.gmail_allowed_emails()
        if (not flags.gmail_enabled() or not client_id or not allowed_emails or not pii_hash_salt()
                or len(authorization) != 2 or len(authorization[1]) > 4096
                or authorization[1].count(b'.') != 2):
            raise AuthenticationFailed('unauthorized')
        try:
            claims = id_token.verify_oauth2_token(authorization[1], _request_certificates, audience=client_id,
                                                  clock_skew_in_seconds=CLOCK_SKEW_S)
        except (KeyError, TypeError, ValueError, exceptions.GoogleAuthError):
            # Google errors can embed parts of the token. Report only the verification outcome.
            logger.warning('crm_gmail_auth_refused reason=invalid_google_identity')
            raise AuthenticationFailed('unauthorized') from None
        email = claims.get('email')
        subject = claims.get('sub')
        if (claims.get('iss') not in ISSUERS or claims.get('aud') != client_id
                or claims.get('email_verified') is not True
                or not isinstance(email, str) or not isinstance(subject, str) or not subject):
            raise AuthenticationFailed('unauthorized')
        email = email.casefold()
        if email not in allowed_emails:
            raise PermissionDenied('scope')
        user = GmailIdentity(subject, email)
        return user, user.actor_id[:8]

    def authenticate_header(self, request):
        return 'Bearer'


class GmailIdentityThrottle(SimpleRateThrottle):
    scope = 'crm_gmail'

    def get_cache_key(self, request, view):
        if isinstance(request.user, GmailIdentity):
            return self.cache_format % {'scope': self.scope, 'ident': request.user.actor_id}
        return None

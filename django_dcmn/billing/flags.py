"""Billing flags (DESIGN §0, §8.1), parsed from the text of settings.py at call time.

A value that is not one of the allowed words falls to the safe one and alerts once a day, so no setting can
stop Django or Celery.
"""

import hashlib
import json
import logging
from typing import Literal

from django.core.cache import cache

from crm.flags import ops_alert_emails, read
from quotes.flags import PII_HASH_SALT_MIN, pii_hash_salt

from .models import BillingControl

logger = logging.getLogger(__name__)

EffectiveMode = Literal['off', 'dry_run', 'live']
Environment = Literal['fake', 'sandbox', 'production', '']

ON_WORDS = frozenset({'1', 'true', 'yes', 'on'})
OFF_WORDS = frozenset({'0', 'false', 'no', 'off'})
MODULES = (
    'Deals', 'Apostille_Services', 'Embassy_Legalization', 'Translation_Services', 'FINGERPRINT_SERVICES',
    'Notary_Services', 'I_9_Verification', 'Triple_Seal_Apostilles', 'Get_A_Quote_Leads', 'Contacts',
)
WORKER_HASH_KEY = 'billing:flag_hash'
WORKER_HASH_TTL_S = 5 * 60
ALERT_EVERY_S = 24 * 3600


# --- Parsing --------------------------------------------------------------------------------------

def _text(name: str) -> str:
    return str(read(name, '') or '').strip()


def _csv(name: str) -> list[str]:
    return [part.strip() for part in _text(name).split(',') if part.strip()]


def _word(name: str, *, default: bool, safe: bool) -> bool:
    """`default` for an empty value, `safe` for a word that is neither on nor off."""
    value = read(name, '')
    word = '' if value is None else str(value).strip().lower()   # False from override_settings is the word "false"
    if not word:
        return default
    if word in ON_WORDS:
        return True
    if word not in OFF_WORDS:
        _alert_bad_value(name)
        return safe
    return False


def _alert_daily(kind: str, key: str, subject: str, body: str) -> None:
    try:
        from crm.alerts import alert_ops

        if cache.add(f'billing:alert:{kind}:{key}', 1, ALERT_EVERY_S):
            logger.warning('%s key=%s', kind, key)
            alert_ops(kind, key, subject, body)
    except Exception:   # a flag read never fails because of an alert
        logger.exception('billing_flag_alert_failed kind=%s', kind)


def _alert_bad_value(name: str) -> None:
    _alert_daily('billing_bad_flag', name, f'Square invoices: {name} has a bad value',
                 f'{name} is not one of the allowed values, so the safe value is used. Fix it on both Railway services.')


# --- Switches ---------------------------------------------------------------------------------------

def enabled() -> bool:
    return _word('INVOICES_ENABLED', default=False, safe=False)


def mode() -> Literal['dry_run', 'live']:
    value = _text('INVOICES_MODE').lower()
    if value not in ('', 'dry_run', 'live'):
        _alert_bad_value('INVOICES_MODE')
    return 'live' if value == 'live' else 'dry_run'


def _evaluate() -> tuple[EffectiveMode, str]:
    """The table of §0, first match wins."""
    if not enabled():
        return 'off', 'disabled'
    if mode() != 'live':
        return 'dry_run', 'mode'
    env = environment()
    if env != 'fake':
        if not (env and square_token() and location_ids() and len(pii_hash_salt()) >= PII_HASH_SALT_MIN):
            return 'dry_run', 'not_configured'
        if env == 'sandbox' and not test_only():
            return 'dry_run', 'bad_config'
    elif read('SQUARE_FAKE_ALLOWED', False) is not True:
        return 'off', 'fake_not_allowed'
    return 'live', 'live'


def effective_mode() -> EffectiveMode:
    result, reason = _evaluate()
    if reason == 'not_configured':
        _alert_daily('billing_not_configured', 'mode', 'Square invoices: live was asked for but is not configured',
                     'SQUARE_ENVIRONMENT, SQUARE_ACCESS_TOKEN, SQUARE_LOCATION_IDS or PII_HASH_SALT is missing or wrong, '
                     'so invoices run as dry_run. Run manage.py square_check.')
    elif reason == 'bad_config':
        _alert_daily('billing_bad_config', 'mode', 'Square invoices: sandbox without test only',
                     'SQUARE_ENVIRONMENT is sandbox and INVOICES_TEST_ONLY is off, so invoices run as dry_run.')
    return result


def mode_reason() -> str:
    """Why: disabled · mode · not_configured · bad_config · fake_not_allowed · live."""
    return _evaluate()[1]


def control() -> BillingControl:
    """The one row of switches and limits, read at every use."""
    return BillingControl.objects.get_or_create(pk=1)[0]


def paused() -> tuple[bool, str, str]:
    """(paused, reason, login of who paused it)."""
    row = control()
    return row.paused, row.reason, row.changed_by.get_username() if row.changed_by else ''


def test_only() -> bool:
    return _word('INVOICES_TEST_ONLY', default=True, safe=True)


def test_emails() -> frozenset[str]:
    return frozenset(email.lower() for email in _csv('INVOICES_TEST_EMAILS'))


def environment() -> Environment:
    """'' for a wrong word, which counts as not configured."""
    value = _text('SQUARE_ENVIRONMENT').lower() or 'sandbox'
    if value not in ('fake', 'sandbox', 'production'):
        _alert_bad_value('SQUARE_ENVIRONMENT')
        return ''
    return value  # type: ignore[return-value]


def square_token() -> str:
    """For billing/square/transport.py only."""
    return _text('SQUARE_ACCESS_TOKEN')


def location_ids() -> list[str]:
    """The first one is the default office."""
    return list(dict.fromkeys(_csv('SQUARE_LOCATION_IDS')))


def webhook_key() -> bytes:
    return _text('SQUARE_WEBHOOK_SIGNATURE_KEY').encode()


def webhook_url() -> str:
    return _text('SQUARE_WEBHOOK_URL')


def sources_allowed() -> list[str]:
    """Zoho modules that may be billed; all ten when empty, none of the unknown names."""
    names = _csv('INVOICES_SOURCES_ALLOWED')
    if not names:
        return list(MODULES)
    known = [name for name in MODULES if name in names]
    if set(names) - set(known):
        _alert_bad_value('INVOICES_SOURCES_ALLOWED')
    return known


def gmail_enabled() -> bool:
    return _word('INVOICES_GMAIL_ENABLED', default=False, safe=False)


def zoho_writeback() -> bool:
    return _word('INVOICES_ZOHO_WRITEBACK', default=True, safe=False)


def emit_signals() -> bool:
    return _word('INVOICES_EMIT_SIGNALS', default=False, safe=False)


def notify_emails() -> list[str]:
    return _csv('INVOICES_NOTIFY_EMAILS') or ops_alert_emails()


# --- Gates and the two-service check (§8.1) ---------------------------------------------------------

def gates(is_test: bool) -> dict:
    """Stamped on the invoice at confirm and compared by the worker."""
    return {'mode': effective_mode(), 'environment': environment(), 'test_only': test_only(), 'is_test': bool(is_test)}


def flag_hash() -> str:
    """sha256 of the non-secret flags and of "secret present yes or no".

    Not INVOICES_GMAIL_ENABLED: only the web service reads it, and a value set on one service must not stop
    every live send with config_split.
    """
    values = [enabled(), mode(), environment(), test_only(), sorted(test_emails()), sources_allowed(),
              zoho_writeback(), emit_signals(), notify_emails(), location_ids(), webhook_url(),
              bool(square_token()), bool(webhook_key()), len(pii_hash_salt()) >= PII_HASH_SALT_MIN]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def publish_worker_hash() -> None:
    """Called by the worker at each tick."""
    cache.set(WORKER_HASH_KEY, flag_hash(), WORKER_HASH_TTL_S)


def worker_hash_matches() -> bool:
    """The worker runs with the same flags; a hash older than 5 minutes is gone and does not match."""
    return environment() == 'fake' or cache.get(WORKER_HASH_KEY) == flag_hash()

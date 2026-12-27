"""A new order in Zoho from the customer email a manager has open in Gmail (asked for on 2026-12-28).

Many new clients only write an email: no web form and no call brings them to Zoho. The manager picks the service and
the engine makes the card as it makes every other one: the same names, the column where the web leads start, no Zoho
workflow and no email to the client.

One email makes one card per service: a second click opens the first card. When the client already has an open card
there, the manager sees it first and decides.
"""

import hashlib
import logging
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from quotes import plan

from . import engine, flags, messages, registry, sources, zoho
from .alerts import alert_ops
from .api_views import Refusal
from .facts import EMAIL
from .models import ServiceLink
from .writeback import Notes

logger = logging.getLogger(__name__)

# What the manager picks, in the order of the list. A new FBI client is worked as an apostille lead.
SERVICES = (plan.APOSTILLE, plan.FBI, 'embassy', 'translation', 'mobile-notary', 'office-notary', 'ron',
            'fingerprinting', 'i9', 'triple-seal')
LABELS = {plan.FBI: 'FBI (goes to Apostille)'}
COMMENT_MAX = engine.EMAIL_COMMENT_MAX
LOCK_TTL_S = 60
MOVES_MAX = 5           # how many moves of one card are followed
UNFINISHED = ('pending', 'creating', 'retry')
GONE = ('target_deleted', plan.MOVED)
BUSY_FOR = timedelta(minutes=2)     # after that a try waits for a later retry, and other orders do not wait for it

OFF = 'New orders from Gmail are switched off. Create the order in Zoho.'
CREATED = 'The {label} order is created in {module}.'
EXISTS = 'This email already has its {label} order.'
DECIDE = 'This client already has an open order in {module}. No new one was created. Is it the same request?'
DELETED = 'The {label} order made from this email was deleted in Zoho.'
MOVED = 'The {label} order made from this email was moved to {module}.'
RUNNING = 'Zoho is slow right now. The order is still being created. Check again in half a minute.'
BUSY = 'Another order of this client is being created right now. Check again in half a minute.'
ZOHO_DOWN = 'Zoho is not answering. Try again in a minute: the same order is never made twice.'
CHANGED = ('The Zoho field {field} was changed, so this order was not made. Vlad has been alerted. Create the order by '
           'hand for now. Ref {ref}.')
PAUSED = 'Too many records were created in the last hour, so this order was not made. Vlad has been alerted.'
BAD_PHONE = 'Zoho does not take this phone number. Correct it, or leave it empty.'
WAITING_TITLE = 'DCMN · new request by email · {key}'      # not a Note about a card: a move takes it along
WAITING = ('A new request of this client came by email and somebody pressed Create Zoho Order ({label}). No second '
           'card was made, because this one is open.')


def enabled() -> bool:
    return flags.engine_mode() == 'live'


def choices() -> list[dict]:
    return [{'key': key, 'label': LABELS.get(key) or messages.label(key)} for key in SERVICES]


def check(client_name: str) -> None:
    """Raise the Refusal of the engine before anything is written, also before a new contact."""
    if not enabled():
        raise Refusal(409, 'off', OFF)
    if flags.engine_test_only() and not sources.is_test_name(client_name):
        raise Refusal(409, 'test_only', messages.TEST_ONLY)
    if zoho.circuit_is_open():
        raise Refusal(503, 'zoho_unavailable', ZOHO_DOWN)


def source_key(message_id: str, contact_id: str, service: str) -> str:
    """The message, the client (one forwarded email may bring two) and what was picked: FBI and Apostille are two orders
    of one pipeline."""
    return f'gm:{hashlib.sha256(f"{message_id}|{contact_id}|{service}".encode()).hexdigest()[:32]}'


def create(*, message_id: str, contact_id: str, client: dict, comment: str, create_new: bool, after: str, check: bool,
           actor: dict, ip: str | None, caller_key_id: str) -> dict:
    """{state, message, cards, after} with the state created | exists | decide | running | busy; raises Refusal.

    `client` is {service, name, email, phone, own}, see `facts.from_email`. `create_new`: the manager saw the client's
    open cards and wants one more. `after`: the card this email already made, when one more is wanted all the same; a
    second click with the same `after` makes nothing, because the newest card is another one by then. `check`: the same
    click again, after the answer `running`.
    """
    wanted, name = client['service'], client['name']
    key = plan.APOSTILLE if wanted == plan.FBI else wanted
    spec, label = registry.get(key), _label(wanted)
    src = sources.for_email(source_key(message_id, contact_id, wanted), contact_id, client)
    lock = f'crm:email_order:{contact_id}:{spec.module}'       # two emails of one client may be open at the same time
    if not cache.add(lock, src.key, LOCK_TTL_S):
        return _wait('running', RUNNING) if cache.get(lock) == src.key else _wait('busy', BUSY)
    try:
        links = ServiceLink.objects.filter(source_key=src.key, service_key=key)
        latest = links.order_by('-seq').first()
        seen = links.filter(target_record_id=after).first() if create_new and after else None
        again = seen is not None and seen.pk == latest.pk
        last = latest
        if latest is not None and latest.state == 'dismissed' and not create_new:
            # "One more" was asked for and then left, so the news about the card before it still holds.
            last = links.exclude(state='dismissed').order_by('-seq').first() or latest
        if last is not None and last.state == plan.MOVED and not again:
            return _moved(last, label, name)
        if last is not latest and last.state == 'target_deleted':
            return _deleted(last.target_record_id, label)
        if seen is not None and seen.state in GONE:
            create_new = False      # the manager said yes to one more, but has not seen the client's open cards
        made = latest is not None and latest.state in engine.DONE_LINK_STATES
        if not create_new and not made and _is_busy(contact_id, spec.module, src.key):
            return _wait('busy', BUSY)
        result = engine.handle(
            src, [key], mode='create', trigger='gmail', caller='gmail', actor=actor, ip=ip, caller_key_id=caller_key_id,
            options={'create_new': create_new, 'create_again': again,
                     'overrides': {'client': client, 'comment_append': comment}})
    finally:
        cache.delete(lock)
    return _answer(result, spec, label, name, finished=check and not again)


def _label(service: str) -> str:
    return 'FBI' if service == plan.FBI else messages.label(service)


def _wait(state: str, message: str) -> dict:
    return {'state': state, 'message': message, 'cards': []}


def _is_busy(contact_id: str, module: str, own_key: str) -> bool:
    """Another order of this client is on its way to the same pipeline, so nobody can see its card in Zoho yet."""
    return ServiceLink.objects.filter(source_kind=EMAIL, source_record_id=contact_id, target_module=module,
                                      state__in=UNFINISHED, updated_at__gte=timezone.now() - BUSY_FOR
                                      ).exclude(source_key=own_key).exists()


def _moved(link: ServiceLink, label: str, name: str) -> dict:
    """Where "Move this lead" took the card of this email; one more is made only on a second yes."""
    now = link
    for _ in range(MOVES_MAX):
        later = ServiceLink.objects.filter(
            overrides__move__module=now.target_module, overrides__move__id=now.target_record_id,
            state__in=(*engine.DONE_LINK_STATES, plan.MOVED)).exclude(pk=now.pk).order_by('-pk').first()
        if later is None:
            break
        now = later
    if now is link:
        cards, module = [], (link.overrides or {}).get('moved_label') or 'another pipeline'
    else:
        module = registry.MODULE_LABELS.get(now.target_module, now.target_module)
        cards = [{'module': now.target_module, 'id': now.target_record_id, 'url': now.target_url, 'name': name,
                  'stage': ''}]
    return {'state': 'decide', 'message': MOVED.format(label=label, module=module), 'cards': cards,
            'after': link.target_record_id}


def _deleted(record_id: str, label: str) -> dict:
    return {'state': 'decide', 'message': DELETED.format(label=label), 'cards': [], 'after': record_id}


def _answer(result: engine.EngineResult, spec: registry.ServiceSpec, label: str, name: str, *, finished: bool) -> dict:
    """`finished`: the manager was told that this order is being made, so a card that is there now is the news."""
    found = next(iter(result.body['results']), None)
    if found is None:
        raise _refusal(result)
    status = found['status']
    card = {'module': spec.module, 'id': found.get('id'), 'url': found.get('url'), 'name': name, 'stage': ''}
    if status in ('created', 'adopted') or (status == 'exists' and finished):
        # adopted: our own card, made by a try whose answer was lost
        return {'state': 'created', 'message': CREATED.format(label=label, module=spec.module_label),
                'cards': [{**card, 'stage': spec.intake_stage()}]}
    if status == 'exists':
        return {'state': 'exists', 'message': EXISTS.format(label=label), 'cards': [card], 'after': card['id']}
    if status == 'target_deleted':
        return _deleted(card['id'], label)
    if status == 'needs_decision':
        # The manager decides on this card now or leaves it: nothing waits for a decision later (the daily digest).
        _put_away(found['link_id'])
        places = dict.fromkeys(registry.MODULE_LABELS.get(item['module'], item['module'])
                               for item in found['candidates'])
        return {'state': 'decide', 'message': DECIDE.format(module=' and '.join(places)), 'cards': found['candidates']}
    if status in ('queued', 'in_progress'):
        return _wait('running', RUNNING)
    if found.get('error_code') == 'INVALID_DATA' and found.get('error_field') == spec.client.phone:
        raise Refusal(400, 'bad_phone', BAD_PHONE)
    if found.get('error_code') == 'schema_drift':
        message = CHANGED.format(field=found.get('error_field') or '?', ref=result.request.ref)
        raise Refusal(409, 'schema_drift', message)
    raise Refusal(409, status, result.body['message'])      # Zoho's code, and who to tell


def _refusal(result: engine.EngineResult) -> Refusal:
    """A gate of the engine. Its own sentences say that nothing was created, but the contact may be new."""
    code = result.body.get('detail') or 'refused'
    message = {'rate_limited': PAUSED}.get(code) or (
        ZOHO_DOWN if result.http_status == 503 and code != 'disabled' else result.body['message'])
    # A 403 would read as "this Google account has no access".
    return Refusal(409 if result.http_status == 403 else result.http_status, code, message)


def _put_away(link_id: int) -> None:
    ServiceLink.objects.filter(pk=link_id, state='needs_decision').update(state='dismissed', updated_at=timezone.now())


# --- The worker -------------------------------------------------------------------------------------------

def tell_on_card(link_id: int) -> str | None:
    """The worker finished an order nobody looks at any more: the client had an open card, so none was made. The Note on
    that card is what the managers see. Returns the new state, None for a link that is not from an email."""
    link = ServiceLink.objects.filter(pk=link_id, source_kind=EMAIL, state='needs_decision').first()
    if link is None:
        return None
    card = next(iter(link.candidates or []), None)
    overrides = link.overrides or {}
    text = WAITING.format(label=_label((overrides.get('client') or {}).get('service') or link.service_key))
    if overrides.get('comment_append'):
        text = f'{text}\n{overrides["comment_append"]}'
    try:
        if card is not None:
            Notes().ensure(card['module'], card['id'], WAITING_TITLE.format(key=link.external_key), text)
    except (zoho.ZohoTransient, zoho.ZohoPermanent) as exc:
        logger.warning('email_order_note_failed link=%s code=%s', link.pk, exc.code)
        alert_ops('email_order_waiting', link.external_key, 'An order from Gmail was not made',
                  f'{link.external_key}: the client already has an open card ({card["url"]}), so no second one was '
                  f'made, and the Note about it could not be written ({exc.code}). Tell the managers about this card.')
    _put_away(link.pk)
    return 'dismissed'

"""Move a lead that landed in the wrong pipeline (the Add service… panel, "Move this lead").

A Zoho record cannot change its module, so a move is: a new record in the right pipeline, everything of the old one
copied to it, and only then the old one deleted (Zoho keeps it in the Recycle Bin for 60 days). One lead stays one
card.

1. `start` checks the lead (`refusal`), looks for a record this client already has in the target (the manager then
   picks: into that record, or a new one) and calls `crm.engine.handle` with `options['move']`. The engine makes the
   ServiceLink and the record as for any other create; `prepare` and `payload` fill it from the old card, so edits
   the managers made there are kept.
2. `finish` (task `crm.tasks.finish_move`) copies the Notes and the files, re-attaches tasks, calls and meetings,
   writes what has no field of its own into a Note and points Django at the new record. Then it reads the old card
   once more: only a card that did not change since it was copied is deleted, else it is copied again. Each step
   looks at what is already there, so it can stop anywhere and run again; the reconciler does that. What cannot be
   copied keeps the old card (`stuck`), with an ops alert.

`link.overrides['move']` is the request ({module, id, label, by, self, opened, into, comment, order_id});
`link.writeback['move']` its progress ({state: running|done|stuck|cancelled, since, copied, code, alerted}). A card
takes part in one move at a time. A moved lead's own link gets the state `moved`.

`absorb` uses the same steps for a paid FBI web order whose client called first: the call's apostille lead goes into
the order's deal. This module is the one place of crm/ that writes `PhoneCallLead` (its record id, nothing else).
"""

import hashlib
import html
import json
import logging
import re
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from billing.models import OrderAccount
from orders.constants import STAGE_DEFS
from orders.models import PhoneCallLead, Track, ZohoSyncJob
from quotes import plan
from quotes.models import GAQL_MODULE, QuotePhoneMatch, QuoteSubmission
from quotes.render import ET

from . import adoption, engine, flags, registry, schema, sources, tid, zoho
from .alerts import alert_ops
from .facts import Facts, from_zoho_record
from .limits import Budget
from .models import ServiceLink
from .registry import AUTOMATED_MARK, CLOSED_STAGE_PATTERN, KEY_FIELD, MODULE_LABELS, REGISTRY, ServiceSpec
from .sources import FORM_KEY, SourceRef
from .writeback import update_writeback

logger = logging.getLogger(__name__)

# What a lead can be moved to, in the panel's order, with the panel's words.
TARGETS: dict[str, str] = {
    'apostille': 'Apostille', 'embassy': 'Embassy Legalization', 'translation': 'Translation',
    'fingerprinting': 'Fingerprinting', 'notary': 'Notary', 'i9': 'I-9 Verification', 'triple-seal': 'Triple Seal',
    'fbi': 'FBI Background Check (confirmed orders only)',
}
STAGE_FIELDS = {spec.module: spec.stage_field for spec in REGISTRY.values()} | {GAQL_MODULE: 'GET_A_QUOTE_LEADS'}
NAME_FIELDS = {spec.module: spec.name_field for spec in REGISTRY.values()}
LABELS = MODULE_LABELS | {GAQL_MODULE: 'Get A Quote'}
PHONE_CALL_RECEIVED = adoption.PHONE_CALL_RECEIVED
FBI_ORDER_STAGE = 'Order Received'          # the FBI pipeline has no lead stage of its own for a confirmed client
PAID_FORM_ORDERS = ('fbi', 'marriage')      # created in Zoho only once the client has paid on the website
DONE_STATES = ('created', 'adopted')
BUSY_STATES = ('pending', 'creating', 'retry')

CLOSED_MOVES = ('done', 'stuck', 'cancelled')

MAX_FILE_BYTES = 40 * 1024 * 1024
GIVE_UP_AFTER = timedelta(hours=3)          # of Zoho errors; then the old card stays and ops are told
LOCK_S = 900                               # renewed after every copied item
MAX_PASSES = 4                             # copies of a card that people keep editing, per run
NOTE_MAX = 30000
ACTIVITIES = {'Tasks': 'Tasks', 'Tasks_History': 'Tasks', 'Calls': 'Calls', 'Calls_History': 'Calls',
              'Events': 'Events', 'Events_History': 'Events'}       # related list → module of its records
NOTE_PREFIX = 'DCMN · '
# The engine's own Notes about the old card's creation. Any other Note is copied, that of an earlier move too.
ENGINE_NOTE = re.compile(r'^DCMN · (?:dcmn|qr|rel|form):')
# Never taken over from the old card and never listed as "not copied": ids, links, system fields.
SKIPPED_FIELDS = frozenset({
    'id', KEY_FIELD, 'Tracking_ID', 'Quote_Request', 'Quote_Reference', 'Created_From', 'Owner', 'Created_By',
    'Modified_By', 'Created_Time', 'Modified_Time', 'Last_Activity_Time', 'Record_Image', 'Tag', 'Layout', 'Pipeline',
    'Locked__s', 'Unsubscribed_Mode', 'Unsubscribed_Time', 'Currency', 'Exchange_Rate', 'Record_Status__s',
    'Probability', 'Expected_Revenue',
})
OPT_OUT = 'Email_Opt_Out'
COPIED_TYPES = frozenset({'text', 'textarea', 'picklist', 'multiselectpicklist', 'email', 'phone', 'website',
                          'boolean', 'integer', 'bigint', 'double', 'currency', 'decimal', 'percent', 'date',
                          'datetime'})
LISTED_TYPES = COPIED_TYPES | {'lookup', 'autonumber'}
OTHER_LISTS = {'CheckLists': 'Checklist', 'messages__s': 'Message'}      # related lists the API cannot copy

NOT_A_LEAD = 'Only a lead can be moved. Open the card in its own pipeline and try again.'
QUOTE_CARD = 'This is the web quote itself. Pick which of its leads to move.'
PAID_ORDER = 'This is a paid website order, so it stays where it is. Use Add service… to add another service to it.'
HAS_APPOINTMENT = ('This card has a coming appointment in Square, so it cannot be moved. Add the service instead, or cancel '
                   'the appointment first.')
HAS_INVOICE = 'This card has a Square invoice, so it cannot be moved. Tell Vlad if the invoice is on the wrong card.'
CLOSED = 'This card is closed (stage "{stage}"). Nothing was moved.'
SAME_PIPELINE = 'This lead is already in {label}. Nothing was moved.'
BUSY = 'This lead is already being moved. Refresh the page in a few seconds.'
GONE = 'This card was not found in Zoho. It may have been moved already. Refresh the page.'
UNKNOWN_TARGET = 'Pick the pipeline to move the lead to.'
PICK = 'This client already has a card in {label}. Move the lead into it, or make a new card there.'
OLD_GONE = 'old_card_gone'
NOT_LISTED = 'That card is not one of this client’s cards in {label}. Nothing was moved.'


class Refused(Exception):
    """The lead is not moved; `message` tells the manager why."""

    def __init__(self, code: str, message: str, http_status: int = 409):
        super().__init__(code)
        self.code, self.message, self.http_status = code, message, http_status


class NotCopied(Exception):
    """Something of the old card cannot be copied: the old card stays."""

    def __init__(self, code: str, detail: str):
        super().__init__(f'{code}: {detail}')
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class Lead:
    module: str
    record_id: str
    label: str            # `Fingerprint Services`
    url: str

    @property
    def value(self) -> str:
        return f'{self.module}:{self.record_id}'


# --- Which leads the panel offers -------------------------------------------------------------------

def movable(src: SourceRef) -> list[Lead]:
    """The leads the panel can move: the opened record itself, or the leads made from a web quote."""
    if src.kind == 'quote':
        links = ServiceLink.objects.filter(source_key=src.key, state__in=DONE_STATES,
                                           target_module__in=LABELS).exclude(target_record_id='').order_by('pk')
        found = {(link.target_module, link.target_record_id): link for link in links}
        modules = [module for module, _ in found]
        return [Lead(module, record_id, LABELS[module] if modules.count(module) == 1 else
                     f'{LABELS[module]} · {registry.get(link.service_key).label} · …{record_id[-5:]}', link.target_url)
                for (module, record_id), link in found.items()]
    if _refusal(src.module, src.record or {}) is not None:
        return []
    return [Lead(src.module, src.record_id, LABELS.get(src.module, src.module), src.url)]


def _refusal(module: str, record: dict) -> Refused | None:
    """Why this record may not be moved (from the record and Django; no HTTP)."""
    if module not in STAGE_FIELDS:
        return Refused('not_a_lead', NOT_A_LEAD)
    stage = str(record.get(STAGE_FIELDS[module]) or '')
    if module == GAQL_MODULE and stage != PHONE_CALL_RECEIVED:
        return Refused('quote_card', QUOTE_CARD)
    order = FORM_KEY.match(str(record.get(KEY_FIELD) or ''))
    if order and order[1] in PAID_FORM_ORDERS:
        return Refused('paid_order', PAID_ORDER)
    if _is_invoiced(module, record):
        return Refused('has_invoice', HAS_INVOICE)
    if _is_booked(module, record):
        return Refused('has_appointment', HAS_APPOINTMENT)
    if CLOSED_STAGE_PATTERN.search(stage):
        return Refused('closed', CLOSED.format(stage=stage))
    return None


def _is_invoiced(module: str, record: dict) -> bool:
    if record.get('Square_Invoice_Status'):
        return True
    return (OrderAccount.objects.filter(module=module, record_id=str(record.get('id') or ''))
            .filter(Q(invoices__isnull=False) | ~Q(status='')).exists())


def _is_booked(module: str, record: dict) -> bool:
    """The appointment is tied to this card; its time and status would stay in the Recycle Bin."""
    from booking.models import Appointment   # booking imports billing, and billing imports crm

    return any(row.active and row.start_at > timezone.now() for row in Appointment.objects.filter(
        account__module=module, account__record_id=str(record.get('id') or '')))


# --- Start ------------------------------------------------------------------------------------------

def start(module: str, record_id: str, target: str, *, caller: str, actor: dict, choice: str = '',
          ip: str | None = None, opened: tuple[str, str] | None = None, comment: str = '', owner_id: str = ''
          ) -> engine.EngineResult | dict:
    """Move the lead `module/record_id` to `target`. `choice` is `new`, or the id of the client's record there to
    move it into; without it a client who already has a record there gets the question back (a dict body). `opened`
    is the record the panel shows (the lead itself, or its web quote)."""
    if target not in TARGETS:
        raise Refused('unknown_target', UNKNOWN_TARGET, 400)
    src = sources.resolve(module, record_id)
    record = src.record or {}
    refusal = _refusal(module, record)
    if refusal is not None:
        raise refusal
    own = _own_link(module, record_id)
    if own is not None and own.source_kind == 'quote' and own.quote is not None:
        src = sources.for_quote(own.quote)
    key = registry.expand([target], src.requested)[0]
    spec = registry.get(key)
    if spec.module == module:
        raise Refused('same_pipeline', SAME_PIPELINE.format(label=spec.module_label))
    current = ServiceLink.objects.filter(source_key=src.key, service_key=key).order_by('-seq').first()
    if in_open_move(module, record_id) or (current is not None and current.state in BUSY_STATES):
        raise Refused('busy', BUSY)

    into = choice if choice != 'new' else ''
    if choice != 'new':
        cards = _cards_there(src, spec, key, current, own_facts(module, record, src), record_id)
        if into:
            if into not in {card['id'] for card in cards}:
                raise Refused('not_listed', NOT_LISTED.format(label=spec.module_label))
            if in_open_move(spec.module, into):
                raise Refused('busy', BUSY)
        elif cards:
            return {'ok': True, 'state': 'needs_decision', 'message': PICK.format(label=spec.module_label),
                    'results': [{'service': key, 'status': 'needs_decision', 'module': spec.module,
                                 'candidates': cards}]}

    move = {'module': module, 'id': record_id, 'label': LABELS[module], 'by': (actor or {}).get('initials') or '',
            'self': src.kind != 'quote', 'at': timezone.now().isoformat(),
            'opened': ':'.join(opened or (module, record_id))}
    if into:
        move['into'] = into
    if comment.strip():
        move['comment'] = comment.strip()
    overrides = {'stage': _target_stage(spec, str(record.get(STAGE_FIELDS[module]) or ''))}
    if owner_id:
        overrides['owner_id'] = owner_id
    options: dict = {'move': move, 'create_new': True, 'overrides': overrides}
    made = current is not None and current.state in (*DONE_STATES, plan.MOVED, 'target_deleted')
    if made and not (current.state in DONE_STATES and into == current.target_record_id):
        options['create_again'] = True      # its earlier record was moved or deleted, or is another card
    claimed = _claim((module, record_id), *([(spec.module, into)] if into else []))
    try:
        result = engine.handle(src, [key], mode='create', trigger='move', caller=caller, actor=actor,
                               options=options, ip=ip)
    finally:
        cache.delete_many(claimed)
    # An earlier try to move this lead that made no card: this one replaces it.
    ServiceLink.objects.filter(overrides__move__module=module, overrides__move__id=record_id,
                               state__in=('failed', 'degraded', 'needs_decision')).exclude(
        pk__in=[r.get('link_id') for r in result.body.get('results') or []]).update(
        state='dismissed', updated_at=timezone.now())
    return result


def _claim(*cards: tuple[str, str]) -> list[str]:
    """Hold the cards for the moment until the move is saved, so two clicks cannot both pass the checks."""
    claimed: list[str] = []
    for module, record_id in cards:
        key = f'crm:move:start:{module}:{record_id}'
        if not cache.add(key, 1, 30):
            cache.delete_many(claimed)
            raise Refused('busy', BUSY)
        claimed.append(key)
    if any(in_open_move(module, record_id) for module, record_id in cards):
        cache.delete_many(claimed)
        raise Refused('busy', BUSY)
    return claimed


def _own_link(module: str, record_id: str) -> ServiceLink | None:
    """The link that made or adopted this record: its quote's first."""
    links = ServiceLink.objects.select_related('quote').filter(
        target_module=module, target_record_id=record_id, state__in=DONE_STATES).order_by('pk')
    return next((link for link in links if link.source_kind == 'quote' and link.quote_id), None) or links.first()


def in_open_move(module: str, record_id: str, *, exclude: int | None = None, leaving: bool = False) -> bool:
    """The card is the old or the new card (`leaving`: the old one) of a move that is not finished."""
    cards = Q(overrides__move__module=module, overrides__move__id=record_id)
    if not leaving:
        cards |= Q(target_module=module, target_record_id=record_id, overrides__move__isnull=False)
    links = ServiceLink.objects.filter(cards, state__in=(*BUSY_STATES, *DONE_STATES)).exclude(pk=exclude)
    return any(is_open(link) for link in links)


def _cards_there(src: SourceRef, spec: ServiceSpec, key: str, current: ServiceLink | None, facts: Facts,
                 record_id: str) -> list[dict]:
    """The records this client already has in the target module: the quote's own, then the open ones, also a paid
    order and a card of another quote (the engine leaves those out when it looks for a duplicate)."""
    cards = []
    if current is not None and current.state in DONE_STATES and current.target_record_id:
        found = zoho.get(spec.module, current.target_record_id)
        if found is not None:
            cards.append({'module': spec.module, 'id': current.target_record_id,
                          'name': found.get(spec.name_field) or '', 'stage': found.get(spec.stage_field) or '',
                          'created': found.get('Created_Time') or '', 'url': spec.url(current.target_record_id),
                          'match': 'same_quote'})
    stub = ServiceLink(source_kind=src.kind, source_key=src.key, service_key=key, seq=1, state='pending',
                       external_key=engine.external_key(src.key, key, 1))
    seen = {card['id'] for card in cards} | {record_id}
    return cards + [card for card in adoption.candidates_for(stub, spec, facts, src, Budget(), every=True)
                    if str(card['id']) not in seen]


def _target_stage(spec: ServiceSpec, old_stage: str) -> str:
    """The same stage when the target has it and it is an open one; else where new leads of the target start."""
    if spec.module == 'Deals':
        return FBI_ORDER_STAGE
    options = ((schema.get_fields(spec.module) or {}).get(spec.stage_field) or {}).get('pick_list_values') or []
    if old_stage and old_stage in options and AUTOMATED_MARK not in old_stage \
            and not CLOSED_STAGE_PATTERN.search(old_stage):
        return old_stage
    return spec.intake_stage()


# --- The new record (called by the engine) ------------------------------------------------------------

def own_facts(module: str, record: dict, src: SourceRef) -> Facts:
    """The old card's own facts, named after its quote, order or call."""
    ref = str(record.get('Quote_Reference') or '')
    if src.kind != 'zoho':
        ref = src.ref_label
    elif not ref and record.get(STAGE_FIELDS[module]) == PHONE_CALL_RECEIVED:
        ref = 'phone call'
    return from_zoho_record(module, record, key=src.key, ref_label=ref)


def prepare(link: ServiceLink, facts: Facts, src: SourceRef) -> tuple[Facts, dict]:
    """(facts, old card) of the record a move creates: what the managers see on the old card wins over the quote."""
    move = link.overrides['move']
    record = src.record if move.get('self') and src.record else zoho.get(move['module'], move['id'])
    if record is None:
        raise sources.SourceNotFound(f'{move["module"]}/{move["id"]}')
    own = own_facts(move['module'], record, src)
    client = {**facts.client, **{name: value for name, value in own.client.items() if value}}
    if own.client.get('phone_raw'):
        client['phone_e164'] = None      # as typed on the card
    typed = {**facts.typed, **own.typed}
    translation = record.get('Translation_Required')
    if isinstance(translation, str) and translation.casefold().startswith('no'):
        typed['translation_addon'] = False      # a manager's answer, later than the quote
    elif typed.get('lang_from') or typed.get('lang_to'):
        typed['translation_addon'] = True
    source = {**facts.source, 'ref_label': own.source['ref_label']}
    return replace(facts, client=client, typed=typed, source=source,
                   attribution_id=facts.attribution_id or own.attribution_id), record


def payload(link: ServiceLink, spec: ServiceSpec, built: dict, record: dict) -> dict:
    """The create payload with the old card's own values: every field both modules have (the card wins over the
    quote: a manager may have changed it), its comments as they are and its owner. The client's name, email, phone and
    address in `built` are already those of the card (`own_facts`), whose fields may have other names."""
    move = link.overrides['move']
    refusal = _refusal(move['module'], record)
    if refusal is not None:              # closed or invoiced while the move waited for Zoho
        raise zoho.ZohoPermanent(refusal.message, code=refusal.code)
    result = dict(built)
    if move.get('self'):                 # these would point at the card that is about to be deleted
        for name in ('Quote_Request', 'Created_From'):
            result.pop(name, None)
        quote_request = record.get('Quote_Request')
        if spec.quote_request and isinstance(quote_request, dict) and quote_request.get('id'):
            result['Quote_Request'] = {'id': str(quote_request['id'])}
        if record.get('Quote_Reference'):
            result['Quote_Reference'] = record['Quote_Reference']
    target = {name.lower(): (name, meta) for name, meta in (schema.get_fields(spec.module) or {}).items()}
    client = {spec.client.name, *spec.client.emails, spec.client.phone, spec.client.address}
    for name, meta in (schema.get_fields(move['module']) or {}).items():
        twin, twin_meta = target.get(name.lower(), (None, None))
        value = record.get(name)
        if twin is None or not _is_copied(name, meta, value, move['module']) \
                or twin_meta.get('data_type') != meta.get('data_type') or twin_meta.get('read_only') \
                or twin in (spec.stage_field, spec.name_field, *spec.constants) \
                or (twin in result and (twin in client or not _accepts(twin_meta, value))):
            continue
        result[twin] = value
    comments = str(record.get(_comments_field(move['module'])) or '').strip() or result.get(spec.client.comments) or ''
    if move.get('comment'):
        comments = f'{comments}\n\n{move["comment"]}'.strip()
    if comments and spec.client.comments:
        result[spec.client.comments] = comments
    owner = record.get('Owner')
    if isinstance(owner, dict) and owner.get('id'):
        result['Owner'] = {'id': str(owner['id'])}
    return result


def _accepts(meta: dict, value) -> bool:
    allowed = meta.get('pick_list_values') or []
    if meta.get('data_type') == 'picklist':
        return value in allowed
    if meta.get('data_type') == 'multiselectpicklist':
        return isinstance(value, (list, tuple)) and all(v in allowed for v in value)
    return True


def take_tracking(link: ServiceLink, record: dict) -> None:
    """Right before the create: the new card takes over the tracking page of the old one, because the client may have
    its address (`mint_silent` then sends this id). A create that fails gives it back (`tid.void_orphan_track`)."""
    old_tid = str(record.get('Tracking_ID') or '')
    if old_tid and not link.tracking_id and tid.service_of(link) and Track.objects.filter(tid=old_tid).exists():
        _take_tid(link, old_tid)


def _take_tid(link: ServiceLink, old_tid: str) -> None:
    link.overrides = {**link.overrides, 'move': {**link.overrides['move'], 'tid': old_tid}}
    link.tracking_id = old_tid
    link.save(update_fields=['overrides', 'tracking_id', 'updated_at'])


def fill(link: ServiceLink, spec: ServiceSpec, built: dict, old: dict, card: dict, budget: Budget) -> dict:
    """Move into a card the client already has: only its blank fields are filled (returned). What the card says stays,
    and the rest of the old one goes into the Note (`_move_note`)."""
    fields = {name: value for name, value in payload(link, spec, built, old).items()
              if (card.get(name) in (None, '', []) or (name == OPT_OUT and value))
              and name not in (spec.stage_field, spec.name_field, 'Owner')}
    guarded = schema.guard(spec.module, fields, blocking=[])
    if guarded.payload:
        zoho.update(spec.module, str(card['id']), guarded.payload, trigger=flags.trigger_for(spec.module),
                    timeout=budget.timeout())
    return guarded.payload


def _comments_field(module: str) -> str:
    return sources.SOURCE_FIELD_MAPS.get(module, {}).get('comments', '')


def _is_copied(name: str, meta: dict, value, module: str) -> bool:
    if name in SKIPPED_FIELDS or name.startswith(('$', 'Square_')) or value in (None, '', [], {}):
        return False
    return meta.get('data_type') in COPIED_TYPES and name not in (STAGE_FIELDS.get(module), _comments_field(module))


# --- Finish -------------------------------------------------------------------------------------------

def request_of(link: ServiceLink) -> dict | None:
    """The move this link was made or reused for, if any."""
    move = (link.overrides or {}).get('move')
    return move if isinstance(move, dict) and move.get('id') else None


def progress(link: ServiceLink) -> dict:
    """The progress of the link's current move ({} before it started; the engine clears it for a new request)."""
    return (link.writeback or {}).get('move') or {} if request_of(link) else {}


def is_open(link: ServiceLink) -> bool:
    """A move is under way: the lead has, or may have, two cards for the moment."""
    return request_of(link) is not None and progress(link).get('state') not in CLOSED_MOVES


class Cancelled(Exception):
    """The managers have taken the call's lead into work: it is not absorbed into the order."""


class LostLock(Exception):
    """Another run took the move over."""


class _Lock:
    """One run per move; `beat` renews it after every copied item and shows the reconciler that the run is alive."""

    def __init__(self, link: ServiceLink):
        self.link, self.key, self.owner = link, f'crm:move:{link.pk}', uuid.uuid4().hex

    def acquire(self) -> bool:
        return cache.add(self.key, self.owner, LOCK_S)

    def beat(self) -> None:
        if cache.get(self.key) != self.owner:
            raise LostLock(self.key)
        cache.set(self.key, self.owner, LOCK_S)
        _set_progress(self.link, 'running')

    def release(self) -> None:
        if cache.get(self.key) == self.owner:
            cache.delete(self.key)


def finish(link_id: int) -> str:
    """Copy what is left, delete the old card, settle the links. Returns done|busy|waiting|stuck|cancelled|skipped.

    A transient Zoho error propagates (the task and the reconciler retry); after `GIVE_UP_AFTER` it is `stuck`.
    """
    link = ServiceLink.objects.select_related('quote', 'request').filter(pk=link_id).first()
    if link is None or not is_open(link) or flags.engine_mode() != 'live':
        return 'skipped'
    if link.state not in DONE_STATES or not link.target_record_id:
        return 'waiting'
    lock = _Lock(link)
    if not lock.acquire():
        return 'busy'
    try:
        link.refresh_from_db()
        if not is_open(link):
            return 'skipped'
        _finish(link, lock.beat)
    except LostLock:
        return 'busy'
    except Cancelled:
        _set_progress(link, 'cancelled')
        tell_both(request_of(link)['id'], request_of(link)['order_id'], link.target_record_id)
        return 'cancelled'
    except NotCopied as exc:
        _stuck(link, exc.code, exc.detail)
        return 'stuck'
    except zoho.ZohoPermanent as exc:
        _stuck(link, exc.code or 'ZOHO', 'Zoho refused a step')
        return 'stuck'
    except Exception as exc:        # Zoho is down, or a bug: neither may keep the two cards apart for ever
        code = (getattr(exc, 'code', '') or 'TRANSIENT') if isinstance(exc, zoho.ZohoTransient) else 'internal'
        since = _time(progress(link).get('since'))
        if since and timezone.now() - since > GIVE_UP_AFTER:
            logger.exception('move_given_up link=%s', link.pk)
            _stuck(link, code, 'it kept failing for hours')
            return 'stuck'
        _set_progress(link, 'running', code=code)
        raise
    finally:
        lock.release()
    return 'done'


def _set_progress(link: ServiceLink, state: str, **changes) -> None:
    now = timezone.now().isoformat()
    update_writeback(link, lambda stored: {**stored, 'move': {
        'since': now, **(stored.get('move') or {}), 'state': state, 'beat': now, **changes}})


def _time(value) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _stuck(link: ServiceLink, code: str, detail: str) -> None:
    _set_progress(link, 'stuck', code=code, detail=detail, alerted=False)
    logger.warning('move_stuck link=%s module=%s id=%s code=%s', link.pk, request_of(link)['module'],
                   request_of(link)['id'], code)
    alert_stuck(link)
    _settled(link)


def alert_stuck(link: ServiceLink) -> None:
    """The ops alert of a stuck move; the reconciler repeats it until an email has gone out."""
    move, stored = request_of(link), progress(link)
    old = f'{move["label"]} {move["id"]}'
    new = f'{LABELS.get(link.target_module, link.target_module)} {link.target_record_id}'
    if stored.get('code') == OLD_GONE:
        subject = 'Lead move: the old card was deleted too early'
        body = (f'{old} was being moved to {new}, and somebody deleted it before its notes and files were copied. '
                'Restore it from the Zoho Recycle Bin and copy what is missing to the new card.')
    else:
        subject = 'Lead move: the old card is still there'
        body = (f'{old} was moved to {new}, but the old card was kept: {stored.get("detail")} ({stored.get("code")}). '
                'Both cards exist now. Copy what is missing by hand, then delete the old card.')
    _set_progress(link, 'stuck', alerted=alert_ops('move_stuck', f'{link.pk}:{move["id"]}', subject, body))


def unsettled(since: datetime, idle_before: datetime) -> tuple[list[int], list[ServiceLink]]:
    """(moves to run again, stuck moves whose alert did not go out), of the moves that were idle for a while. Their
    own `beat` says so: a write-back that keeps failing touches `updated_at` of the same links every two minutes."""
    links = ServiceLink.objects.filter(state__in=DONE_STATES, overrides__move__isnull=False, updated_at__gte=since
                                       ).order_by('updated_at')
    unfinished, silent = [], []
    for link in links.iterator():
        seen = _time(progress(link).get('beat') or (request_of(link) or {}).get('at'))
        if seen is not None and seen >= idle_before:
            continue
        if is_open(link):
            unfinished.append(link.pk)
        elif progress(link).get('state') == 'stuck' and not progress(link).get('alerted'):
            silent.append(link)
    return unfinished, silent


def _settled(link: ServiceLink) -> None:
    """Everything the end of a move updates: the panel's job and the quote's fields."""
    engine.refresh_request(link.request)
    engine.schedule_writeback(link.source_key)


def _finish(link: ServiceLink, beat) -> None:
    move = request_of(link)
    source, target = (move['module'], move['id']), (link.target_module, link.target_record_id)
    _set_progress(link, 'running')
    old = zoho.get(*source)
    if old is None and not progress(link).get('copied'):
        raise NotCopied(OLD_GONE, 'it was deleted before everything was copied')
    passes = 0
    while old is not None:
        _check_old_card(link, move, old)
        new = zoho.get(*target)
        if new is None:
            raise NotCopied('new_card_missing', 'the new card was not found')
        state = _fingerprint(source, old)
        if progress(link).get('copied') == state and not _activities(source):
            zoho.delete(*source)
            if zoho.get(*source, fields=['id']) is not None:
                raise zoho.ZohoTransient('the deleted card still answers', code='NOT_DELETED')
            break
        if passes == MAX_PASSES:
            raise zoho.ZohoTransient('the old card keeps changing', code='CHANGING')
        passes += 1
        _copy_notes(source, target, beat)
        _copy_files(source, target, beat)
        _attach_activities(source, target, beat)
        _carry_tracking(link, old, new)
        if not move.get('order_id'):        # a lead the quote already had there; a card just made has it all
            new |= fill(link, registry.get(link.service_key), {}, old, new, Budget())
        _move_note(link, old, new)
        _set_progress(link, 'running', copied=state)
        beat()
        old = zoho.get(*source)       # what people added meanwhile is copied before the card is deleted
    _point_django(link)
    _close_old_links(link)
    if link.quote is not None:
        _set_quote_column(link.quote)
    _set_progress(link, 'done')
    logger.info('move_done link=%s from=%s/%s to=%s/%s', link.pk, move['module'], move['id'], link.target_module,
                link.target_record_id)
    _settled(link)


def _check_old_card(link: ServiceLink, move: dict, old: dict) -> None:
    """The old card may still go: nobody took it into work (a call's lead), invoiced it, closed it or is moving it."""
    if move.get('order_id') and in_work(move['module'], old, exclude=link.pk):
        raise Cancelled(move['id'])
    if _is_invoiced(move['module'], old):
        raise NotCopied('has_invoice', 'an invoice was made on the old card meanwhile')
    if _is_booked(move['module'], old):
        raise NotCopied('has_appointment', 'an appointment was booked on the old card meanwhile')
    stage = str(old.get(STAGE_FIELDS[move['module']]) or '')
    if CLOSED_STAGE_PATTERN.search(stage):
        raise NotCopied('closed', f'somebody closed the old card meanwhile (stage "{stage}")')
    if in_open_move(move['module'], move['id'], exclude=link.pk):
        raise zoho.ZohoTransient('another move uses the old card', code='BUSY')


def _fingerprint(source: tuple[str, str], old: dict) -> str:
    """What the card holds now: its fields, Notes and files. Tasks, calls and meetings leave the card instead."""
    fields = schema.get_fields(source[0]) or {}
    values = {name: old.get(name) for name in (fields or old) if not name.startswith('$')
              and name not in ('Modified_Time', 'Modified_By', 'Last_Activity_Time')
              and (not fields or fields[name].get('data_type') in LISTED_TYPES)} | {'Tag': _text(old.get('Tag'))}
    notes = [[n.get('id'), n.get('Note_Title'), n.get('Note_Content'), n.get('Modified_Time'),
              [f.get('id') for f in n.get('$attachments') or []]] for n in zoho.related(*source, 'Notes')]
    files = [[f.get('id'), f.get('File_Name'), f.get('Size')] for f in zoho.related(*source, 'Attachments')]
    data = json.dumps([values, sorted(notes, key=str), sorted(files, key=str)], sort_keys=True, default=str)
    return hashlib.sha256(data.encode('utf-8')).hexdigest()


def _day(value) -> str:
    try:
        moment = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return ''
    local = moment.astimezone(ET) if moment.tzinfo else moment
    return f'{local.day} {local:%b %Y}'


def _person(value) -> str:
    return str(value.get('name') or '') if isinstance(value, dict) else ''


def _flat(*texts) -> str:
    """For comparing texts: Zoho may give a Note back with other white space and HTML entities."""
    return ' '.join(html.unescape(' '.join(str(text or '') for text in texts)).split())


def _copy_notes(source: tuple[str, str], target: tuple[str, str], beat) -> None:
    """The Notes, oldest first, each signed with its author and day; a Note's own files go with the files."""
    notes = [note for note in zoho.related(*source, 'Notes') if not ENGINE_NOTE.match(str(note.get('Note_Title') or ''))]
    there = {_flat(n.get('Note_Title'), n.get('Note_Content')) for n in zoho.related(*target, 'Notes')} if notes else ()
    for note in sorted(notes, key=lambda n: str(n.get('Created_Time') or '')):
        signed = ', '.join(part for part in (_person(note.get('Created_By')), _day(note.get('Created_Time'))) if part)
        title, content = str(note.get('Note_Title') or ''), str(note.get('Note_Content') or '').strip()
        if signed and not title.startswith(NOTE_PREFIX):
            content = f'{content}\n— {signed}'.strip()
        if _flat(title, content) not in there:
            zoho.add_note(*target, title, content)
            beat()
        for file in note.get('$attachments') or []:
            _copy_file(('Notes', str(note['id'])), target, file)
            beat()


def _copy_files(source: tuple[str, str], target: tuple[str, str], beat) -> None:
    for file in zoho.related(*source, 'Attachments'):
        _copy_file(source, target, file)
        beat()


def _copy_file(source: tuple[str, str], target: tuple[str, str], file: dict) -> None:
    name, size, link = (str(file.get(key) or '') for key in ('File_Name', 'Size', '$link_url'))
    there = zoho.related(*target, 'Attachments')
    if link and file.get('$type') != 'Attachment':          # an uploaded file has a link too, to its place in WorkDrive
        if not any(str(f.get('$link_url') or '') == link for f in there):
            zoho.attach_link(*target, link)
        return
    if any(str(f.get('File_Name') or '') == name and str(f.get('Size') or '') == size for f in there):
        return
    if size.isdigit() and int(size) > MAX_FILE_BYTES:
        raise NotCopied('file_too_big', 'a file is too big to copy')
    content = zoho.download(*source, str(file['id']))
    if not content or (size.isdigit() and int(size) != len(content)):
        raise NotCopied('file_unreadable', 'a file could not be read')
    zoho.attach_file(*target, name or 'file', content)


def _activities(source: tuple[str, str]) -> list[tuple[str, str]]:
    """(module, id) of the tasks, calls and meetings still under the old card, open and closed."""
    return [(module, str(activity['id'])) for related_list, module in ACTIVITIES.items()
            for activity in zoho.related(*source, related_list)]


def _attach_activities(source: tuple[str, str], target: tuple[str, str], beat) -> None:
    """The same tasks, calls and meetings, now under the new card."""
    for module, activity_id in _activities(source):
        zoho.update(module, activity_id, {'What_Id': {'id': target[1]}, '$se_module': target[0]})
        beat()


def _carry_tracking(link: ServiceLink, old: dict, new: dict) -> None:
    """The client may have the old card's tracking page: it goes to a card that has none of its own."""
    own = str(new.get('Tracking_ID') or '')
    if own and own != link.tracking_id:         # the card keeps its page; the old id is in the Note
        link.tracking_id = own
        link.save(update_fields=['tracking_id', 'updated_at'])
    old_tid = str(old.get('Tracking_ID') or '')
    if own and own == old_tid:                  # taken over by an earlier try of this move
        _take_tid(link, own)
    if own or not old_tid or not tid.service_of(link) or not Track.objects.filter(tid=old_tid).exists():
        return
    guarded = schema.guard(link.target_module, {'Tracking_ID': old_tid}, blocking=[])
    if guarded.payload:
        zoho.update(link.target_module, link.target_record_id, guarded.payload,
                    trigger=flags.trigger_for(link.target_module))
        new['Tracking_ID'] = old_tid
        _take_tid(link, old_tid)


def _move_note(link: ServiceLink, old: dict, new: dict) -> None:
    """One Note on the new card (more when it is too long): where it came from, who moved it, and every value of the
    old card that is not on the new one. A value that changed while the card was copied gets another Note."""
    move, target = request_of(link), (link.target_module, link.target_record_id)
    title = f'{NOTE_PREFIX}moved from {move["label"]} · {move["id"]}'
    left = _left_over(move['module'], old, new) + _other_lists((move['module'], move['id']))
    card = (f'Old card: {old.get(NAME_FIELDS.get(move["module"], "Name")) or "-"} · stage '
            f'{old.get(STAGE_FIELDS[move["module"]]) or "-"} · created {_day(old.get("Created_Time")) or "-"}')
    emails = zoho.sent_emails(move['module'], move['id'])
    before = [_flat(n.get('Note_Content')) for n in zoho.related(*target, 'Notes')
              if str(n.get('Note_Title') or '').startswith(title)]
    if before:
        late = [row for row in _pieces([card, *left, *emails]) if not any(_flat(row) in text for text in before)]
        _add_notes(target, f'{title} · changed during the move', late)
        return
    by = f' by {move["by"]}' if move.get('by') else ''
    rows = [f'Moved from {move["label"]}{by} on {_day(timezone.now().isoformat())}. The old card is in the Zoho '
            'Recycle Bin for 60 days.', card]
    if move.get('comment'):
        rows.append(f'{move.get("by") or "Manager"}: {move["comment"]}')
    if left:
        rows += ['Not on this card:', *left]
    if emails:
        rows += ['Emails sent from the old card:', *emails]
    _add_notes(target, title, _pieces(rows))


def _pieces(rows: list[str]) -> list[str]:
    """The rows, each short enough for one Note."""
    return [row[start:start + NOTE_MAX] for row in rows for start in range(0, len(row), NOTE_MAX)]


def _add_notes(target: tuple[str, str], title: str, rows: list[str]) -> None:
    texts: list[str] = []
    for row in rows:
        if texts and len(texts[-1]) + 1 + len(row) <= NOTE_MAX:
            texts[-1] += f'\n{row}'
        else:
            texts.append(row)
    for number, text in enumerate(texts, start=1):
        zoho.add_note(*target, title if number == 1 else f'{title} · {number}', text)


def _text(value) -> str:
    if isinstance(value, dict):
        return str(value.get('name') or '')
    if isinstance(value, (list, tuple)):
        return ', '.join(_text(v) for v in value)
    return 'Yes' if value is True else '' if value is None else str(value)


def _other_lists(source: tuple[str, str]) -> list[str]:
    """Checklists and messages of the old card, one row each: Zoho cannot move them, so the Note keeps their text."""
    rows = []
    for name, label in OTHER_LISTS.items():
        try:
            items = zoho.related(*source, name)
        except zoho.ZohoPermanent:          # this module has no such list
            continue
        for item in items:
            parts = [f'{key}: {_text(value)}' for key, value in item.items()
                     if not key.startswith('$') and key not in SKIPPED_FIELDS and _text(value)]
            rows.append(f'{label}: {" · ".join(parts)}')
    return rows


def _left_over(module: str, old: dict, new: dict) -> list[str]:
    """`Field: value` of every value of the old card that the new one does not show.

    A value is there when the field of the same name holds it. The client's details have other field names in other
    modules, so those, and a long text, may be in any field; a short one like "Yes" or "2" may not.
    """
    fields = {name.lower(): _flat(_text(value)).casefold() for name, value in new.items()
              if not name.startswith('$') and value not in (None, '', [], {})}
    anywhere = set(fields.values())
    client = {field for role, field in sources.SOURCE_FIELD_MAPS.get(module, {}).items() if role != 'count'}
    rows = []
    for name, meta in (schema.get_fields(module) or {}).items():
        value = old.get(name)
        if name in SKIPPED_FIELDS or name.startswith('$') or value in (None, '', [], {}, False) \
                or name in (STAGE_FIELDS.get(module), NAME_FIELDS.get(module)) \
                or meta.get('data_type') not in LISTED_TYPES:
            continue
        shown = _text(value).strip()
        flat = _flat(shown).casefold()
        if not flat or fields.get(name.lower()) == flat or (name in client and flat in anywhere) \
                or (len(flat) > 40 and any(flat in other for other in anywhere)):
            continue
        rows.append(f'{name.replace("_", " ")}: {shown}')
    tags = [tag for tag in map(_text, old.get('Tag') or []) if tag and tag not in map(_text, new.get('Tag') or [])]
    if tags:
        rows.append(f'Tags: {", ".join(tags)}')
    tracking_id = str(old.get('Tracking_ID') or '')
    if tracking_id and tracking_id != str(new.get('Tracking_ID') or ''):
        rows.append(f'Tracking ID: {tracking_id} (the client may have this tracking page)')
    return rows


def _point_django(link: ServiceLink) -> None:
    """Everything in Django that names the old record names the new one: a later order of this client updates the
    right card, and the tracking page follows it."""
    move = request_of(link)
    old_module, old_id, new_module, new_id = move['module'], move['id'], link.target_module, link.target_record_id
    new = zoho.get(new_module, new_id) or {}
    call = {'zoho_module': new_module, 'zoho_lead_id': new_id}
    order = FORM_KEY.match(str(new.get(KEY_FIELD) or ''))
    if order:       # a web order's card: the call belongs to this order, or the client's next one would overwrite it
        call |= {'matched_with_form': True, 'matched_order_type': order[1], 'matched_order_id': int(order[2])}
    PhoneCallLead.objects.filter(zoho_module=old_module, zoho_lead_id=old_id).update(**call)
    ZohoSyncJob.objects.filter(zoho_module=old_module, zoho_record_id=old_id).update(
        zoho_module=new_module, zoho_record_id=new_id)
    QuotePhoneMatch.objects.filter(phone_record_module=old_module, phone_record_id=old_id).update(
        phone_record_module=new_module, phone_record_id=new_id)
    _rekey_links(link, new)
    _follow_track(link)


def _rekey_links(link: ServiceLink, new: dict) -> None:
    """Services made from the old card (its own buttons) are now those of the new card, so they are not made again,
    and their records point at it. Their `external_key` stays: it is in Zoho on the records themselves."""
    move = request_of(link)
    if move['id'] in str(new.get('Created_From') or ''):        # the new card was once made from the old one
        _point_record(link.service_key, link.target_record_id, None, move['module'])
    source_kind, source_key = sources.record_key(link.target_module, link.target_record_id, new)
    made = ServiceLink.objects.filter(source_module=move['module'], source_record_id=move['id']).exclude(
        source_kind='quote').exclude(pk=link.pk).exclude(source_key=source_key).order_by('pk')
    for child in made:
        if child.state in DONE_STATES and child.target_record_id:
            _point_record(child.service_key, child.target_record_id, link.target_url, move['module'])
        last = ServiceLink.objects.filter(source_key=source_key, service_key=child.service_key).order_by('-seq').first()
        ServiceLink.objects.filter(pk=child.pk).update(
            source_kind=source_kind, source_key=source_key, seq=(last.seq if last else 0) + 1,
            source_module=link.target_module, source_record_id=link.target_record_id, updated_at=timezone.now())


def _point_record(service_key: str, record_id: str, url: str | None, old_module: str) -> None:
    """`Created From` of a service record (and its lookup to the old call card) no longer opens a deleted card."""
    spec = registry.get(service_key)
    fields = {'Created_From': url} | ({'Quote_Request': None} if spec.quote_request and old_module == GAQL_MODULE else {})
    guarded = schema.guard(spec.module, fields, blocking=[])
    try:
        if guarded.payload:
            zoho.update(spec.module, record_id, guarded.payload, trigger=flags.trigger_for(spec.module))
    except zoho.ZohoPermanent as exc:       # only a link for the managers; the move goes on
        logger.warning('move_source_link_refused module=%s id=%s code=%s', spec.module, record_id, exc.code)


def _follow_track(link: ServiceLink) -> None:
    """The tracking page taken over from the old card shows the new service: the same stage when it has one, else the
    first. A page the new card already had, or got at the create, stays as it is."""
    if link.tracking_id != request_of(link).get('tid'):
        tid.set_record_id(link)
        return
    track = Track.objects.filter(tid=link.tracking_id).first() if link.tracking_id else None
    service = tid.service_of(link)
    if track is None or not service or (track.data or {}).get('record_id') == link.target_record_id:
        return
    data = {**(track.data or {}), 'service': service, 'zoho_module': link.target_module,
            'record_id': link.target_record_id}
    if data.get('current_stage') not in {stage['code'] for stage in STAGE_DEFS.get(service, [])}:
        data['current_stage'] = tid.FIRST_STAGE
    track.service, track.data = service, data
    track.save(update_fields=['service', 'data', 'updated_at'])


def _close_old_links(link: ServiceLink) -> None:
    move = request_of(link)
    links = ServiceLink.objects.filter(target_module=move['module'], target_record_id=move['id'],
                                       state__in=DONE_STATES).exclude(pk=link.pk)
    for old in links:
        moved_to = link.service_key if old.source_key == link.source_key else ''
        ServiceLink.objects.filter(pk=old.pk).update(
            state=plan.MOVED, lease_until=None, next_attempt_at=None, updated_at=timezone.now(),
            overrides={**(old.overrides or {}), 'moved_to': moved_to, 'moved_url': link.target_url,
                       'moved_label': LABELS.get(link.target_module, link.target_module), 'moved_by': move.get('by')})
        if old.source_key != link.source_key:
            engine.schedule_writeback(old.source_key)


def _set_quote_column(quote: QuoteSubmission) -> None:
    """The quote's column follows its lead when the quote now has exactly one; a column the managers chose stays."""
    from quotes.gaql import SERVICE_BUCKETS, WEB_QUOTE_REQUEST

    services = {link.service_key for link in ServiceLink.objects.filter(source_key=f'qr:{quote.pk}',
                                                                       state__in=DONE_STATES)}
    main = services - {'translation'} or services
    buckets = SERVICE_BUCKETS | {'notary': SERVICE_BUCKETS['mobile-notary']}
    column = buckets.get(next(iter(main))) if len(main) == 1 else WEB_QUOTE_REQUEST
    if not column or not quote.zoho_record_id:
        return
    record = zoho.get(GAQL_MODULE, quote.zoho_record_id, fields=['GET_A_QUOTE_LEADS']) or {}
    current = record.get('GET_A_QUOTE_LEADS')
    if current in {*SERVICE_BUCKETS.values(), WEB_QUOTE_REQUEST} - {column}:
        guarded = schema.guard(GAQL_MODULE, {'GET_A_QUOTE_LEADS': column}, blocking=[])
        try:
            if guarded.payload:
                zoho.update(GAQL_MODULE, quote.zoho_record_id, guarded.payload, trigger=flags.trigger_for(GAQL_MODULE))
        except zoho.ZohoPermanent as exc:       # the move itself is done
            logger.warning('move_quote_column_refused quote=%s code=%s', quote.pk, exc.code)


# --- A paid FBI order whose client called first ---------------------------------------------------------

class NotYet(Exception):
    """The call has no Zoho record yet, or its card is being moved: try again later."""


def in_work(module: str, record: dict, *, exclude: int | None = None) -> bool:
    """Somebody already works this call's lead, or it is the lead of something else too (a web quote was linked to
    it, a service was made from it)."""
    record_id = str(record.get('id') or '')
    links = ServiceLink.objects.filter(state__in=DONE_STATES).filter(
        Q(target_module=module, target_record_id=record_id) | Q(source_module=module, source_record_id=record_id))
    key = str(record.get(KEY_FIELD) or '')
    return (record.get(STAGE_FIELDS[module]) != PHONE_CALL_RECEIVED or _refusal(module, record) is not None
            or bool(record.get('Quote_Request') or record.get('Quote_Reference'))
            or bool(key and not key.startswith('dcmn:phone:'))
            or links.exclude(pk=exclude).exists())


def absorb(phone_lead_id: int, order_id: int, deal_id: str) -> str:
    """The apostille lead made from the client's call goes into the deal of their paid FBI order.

    Only a lead nobody has worked yet. One the managers already took further stays where it is, with a Note on both
    cards. Returns the outcome (`finish`'s, or missing|noted|skipped).
    """
    if flags.engine_mode() != 'live':
        return 'skipped'
    lead = PhoneCallLead.objects.filter(pk=phone_lead_id).first()
    if lead is None or lead.zoho_module != 'Apostille_Services':
        return 'skipped'
    if not lead.zoho_lead_id:
        raise NotYet(phone_lead_id)
    module, card_id, deal = 'Apostille_Services', lead.zoho_lead_id, registry.get('fbi')
    source_key = f'rel:{sources.MODULE_CODES[module]}:{card_id}'
    link = ServiceLink.objects.filter(source_key=source_key, service_key='fbi', overrides__move__order_id=order_id
                                      ).order_by('-seq').first()
    if link is None:
        record = zoho.get(module, card_id)
        if record is None:
            return 'missing'
        if flags.engine_test_only() and not from_zoho_record(module, record).source['is_test']:
            return 'skipped'
        if in_open_move(module, card_id):
            raise NotYet(phone_lead_id)
        if in_work(module, record):
            tell_both(card_id, order_id, deal_id)
            return 'noted'
        last = ServiceLink.objects.filter(source_key=source_key, service_key='fbi').order_by('-seq').first()
        seq, now = (last.seq if last else 0) + 1, timezone.now()
        link = ServiceLink.objects.create(
            source_key=source_key, service_key='fbi', seq=seq, source_kind='zoho', source_module=module,
            source_record_id=card_id, external_key=engine.external_key(source_key, 'fbi', seq), state='adopted',
            origin='adopted_manual', target_module=deal.module, target_record_id=deal_id, target_url=deal.url(deal_id),
            done_at=now, trigger='fbi_order', caller='system', actor={'kind': 'system'}, reason='fbi_order',
            overrides={'move': {'module': module, 'id': card_id, 'label': LABELS[module], 'by': 'DCMN', 'self': True,
                                'order_id': order_id, 'at': now.isoformat()}})
    return finish(link.pk)


def tell_both(card_id: str, order_id: int, deal_id: str) -> None:
    """The call's lead stays: each card says that the other exists. When Zoho does not take the Notes, ops hear it."""
    try:
        _note_both(card_id, order_id, deal_id)
    except (zoho.ZohoTransient, zoho.ZohoPermanent) as exc:
        alert_ops('call_not_absorbed', f'{card_id}:{order_id}', 'FBI order: the client also has an apostille lead',
                  f'The client of paid FBI order #{order_id} (deal {deal_id}) called first, and the call is worked as '
                  f'Apostille lead {card_id}. Zoho refused the Notes that say so ({exc.code}). Tell the sales team.')


def _note_both(card_id: str, order_id: int, deal_id: str) -> None:
    card, deal = registry.get('apostille'), registry.get('fbi')
    _note_once(deal.module, deal_id, f'{NOTE_PREFIX}apostille lead · {card_id}',
               f'This client called before the order and has an apostille lead: {card.url(card_id)}')
    _note_once(card.module, card_id, f'{NOTE_PREFIX}FBI order · {order_id}',
               f'This client placed and paid FBI order #{order_id} on the website: {deal.url(deal_id)}')


def _note_once(module: str, record_id: str, title: str, content: str) -> None:
    if not any(str(n.get('Note_Title') or '').startswith(title) for n in zoho.related(module, record_id, 'Notes')):
        zoho.add_note(module, record_id, title, content)

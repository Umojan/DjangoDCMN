"""Auto-intake of a v5 quote (DESIGN §7.3), called by the quotes pipeline (step `intake`).

`quote.intake_mode` (the QUOTE_AUTO_INTAKE snapshot taken at save) decides what is created without a click:

- `none`: nothing (managers use the Create buttons of the GAQL card).
- `primary`: the primary line's record only.
- `all`: every requested service, primary first, then by position (`plan_services`): no-target lines
  (retrieval, other) and services the registry does not take at intake are skipped, and so is a service whose
  Zoho module another service already holds (mobile + office notary → one Notary_Services record; the rest
  stays on its Create button). A quote whose primary is retrieval/other still gets its other services.
  A service a manager dismissed is never sent again, so the admin "Re-run intake" keeps the dismissal.

Under `primary` and `all` a suspect quote (spam_status != clean) gets one GAQL Note and nothing else. The implied
services (fbi/ron with apostille=yes) are only suggested, in every mode (`suggest_implied`).

`quote_create_pending` (management command) applies the `all` rules to earlier quotes, as caller `admin`.

The chosen services go to ONE `crm.engine.handle` call (caller `system`, trigger `intake`,
client_request_id `qr:{pk}:intake`): the engine makes one ServiceLink per service and queues one task per link,
so adoption, `needs_decision` (the client already has an open record in that module) and failures are decided
per link and never stop the other services; the write-back (Services_Created, Lines_Pending, Service_Progress,
the Notes) runs per source. The source-level gates (engine mode, test-only, allowed sources, spam) refuse the
whole quote either way, and `system` is exempt from the create rate limits.

Idempotent: the ServiceLink of (qr:{pk}, service, 1) is unique, a re-run finds each service's link (a done link
answers `exists`, a needs-decision link waits for the manager, a pending one is queued again and the lease keeps
it single, a dismissed one is left out under `all`), an earlier still-running request with the same
client_request_id answers for a retry within two minutes, and the Notes are found by title prefix.
"""

import logging
from collections.abc import Iterable, Mapping

from quotes import contract as c
from quotes import render
from quotes.models import GAQL_MODULE, QuoteSubmission

from . import flags, rules, sources, zoho
from .engine import handle
from .models import ServiceLink, ServiceSignal
from .registry import REGISTRY
from .writeback import current_links

logger = logging.getLogger(__name__)

SYSTEM_ACTOR = {'kind': 'system'}
SPAM_NOTE_EVENT = 'possible spam'
IMPLIED_KIND = 'apostille_implied'
AUTO_MODES = ('primary', 'all')
DONE_LINK_STATES = ('created', 'adopted')
# Link states `all` intake never sends again (and why): the manager's decision stands.
INTAKE_LEFT_ALONE = {'dismissed': 'dismissed'}

# Why `select_services` leaves a requested service for its Create button.
SKIP_NO_TARGET = 'no pipeline'
SKIP_NOT_INTAKE = 'not created automatically'
SKIP_SAME_MODULE = 'same Zoho module as {service}'


def note_title(quote: QuoteSubmission, event: str) -> str:
    return f'DCMN · qr:{quote.pk} · {event}'


def start_intake(quote_id: int) -> list[int]:
    """ServiceLink ids queued for the quote (its primary line, or every service under `all`); [] when nothing is
    created automatically."""
    quote = QuoteSubmission.objects.get(pk=quote_id)
    suggest_implied(quote)
    if quote.intake_mode not in AUTO_MODES:
        return []
    if quote.spam_status != 'clean':
        _spam_note(quote)
        return []
    if quote.intake_mode == 'all':
        services = intake_services(quote)
        if not services:
            return []
    else:
        primary = quote.lines.filter(is_primary=True).first() or quote.lines.order_by('position').first()
        spec = REGISTRY.get(primary.service_key) if primary else None
        if spec is None or not spec.intake:
            return []
        services = [primary.service_key]
    result = handle(sources.for_quote(quote), services, mode='create', trigger='intake',
                    caller='system', actor=SYSTEM_ACTOR, client_request_id=f'qr:{quote.pk}:intake')
    return [r['link_id'] for r in result.body.get('results') or [] if r.get('link_id')]


def ordered_services(quote: QuoteSubmission) -> list[str]:
    """The quote's requested services: the primary line first, then by position."""
    lines = list(quote.lines.order_by('position'))
    primary = next((line for line in lines if line.is_primary), None)
    ordered = ([primary] if primary else []) + [line for line in lines if line is not primary]
    return [line.service_key for line in ordered]


def select_services(keys: Iterable[str], *, taken: Mapping[str, str] | None = None
                    ) -> tuple[list[str], list[tuple[str, str]]]:
    """(services to create, [(service, why not)]) in the order given, under the `all` rules.

    `taken` maps a Zoho module to the service whose existing link holds it (`module_holders`); a service of a
    module held by another service, or by one chosen earlier, is skipped (the holder itself is kept). Repeated
    keys are dropped silently.
    """
    chosen: list[str] = []
    skipped: list[tuple[str, str]] = []
    holders = dict(taken or {})
    for key in dict.fromkeys(keys):
        spec = REGISTRY.get(key)
        holder = holders.get(spec.module, key) if spec is not None else key
        if key in c.NO_TARGET_SERVICES:
            skipped.append((key, SKIP_NO_TARGET))
        elif spec is None or not spec.intake:
            skipped.append((key, SKIP_NOT_INTAKE))
        elif holder != key:
            skipped.append((key, SKIP_SAME_MODULE.format(service=holder)))
        else:
            chosen.append(key)
            holders[spec.module] = key
    return chosen, skipped


def module_holders(links: Mapping[str, ServiceLink], keys: list[str]) -> dict[str, str]:
    """Zoho module → the service whose existing link holds it: a created/adopted link first, then any other
    (pending, failed, needs_decision, dismissed, target_deleted …) in the quote's order. A suggestion holds
    nothing. A dismissed or deleted link keeps its module, so no other service of it is created automatically."""
    order = {key: index for index, key in enumerate(keys)}
    ranked = sorted((link for link in links.values() if link.state != 'suggested' and link.service_key in REGISTRY),
                    key=lambda link: (link.state not in DONE_LINK_STATES, order.get(link.service_key, len(order)),
                                      link.service_key))
    holders: dict[str, str] = {}
    for link in ranked:
        holders.setdefault(REGISTRY[link.service_key].module, link.service_key)
    return holders


def plan_services(quote: QuoteSubmission, left_alone: Mapping[str, str]
                  ) -> tuple[list[str], list[tuple[str, str]]]:
    """(services to send to the engine, [(service, why not)]) of a quote under the `all` rules, from its lines and
    current links. A service whose latest link is in a `left_alone` state is not sent (the value says why); the
    skipped list keeps the quote's order."""
    links = current_links(f'qr:{quote.pk}')
    keys = list(dict.fromkeys(ordered_services(quote)))
    left = [(key, left_alone[links[key].state]) for key in keys if key in links and links[key].state in left_alone]
    held = {key for key, _ in left}
    send, skipped = select_services([key for key in keys if key not in held], taken=module_holders(links, keys))
    order = {key: index for index, key in enumerate(keys)}
    return send, sorted(left + skipped, key=lambda item: order.get(item[0], len(order)))


def intake_services(quote: QuoteSubmission) -> list[str]:
    """The services `all` intake sends to the engine for the quote (a dismissed one never again)."""
    return plan_services(quote, INTAKE_LEFT_ALONE)[0]


def _spam_note(quote: QuoteSubmission) -> None:
    """The GAQL Note of §7.3 step 2, once."""
    if not quote.zoho_record_id:
        return
    title = note_title(quote, SPAM_NOTE_EVENT)
    notes = zoho.list_notes(GAQL_MODULE, quote.zoho_record_id)
    if any(str(n.get('Note_Title') or '').startswith(title) for n in notes):
        return
    reasons = ', '.join(render.SPAM_SIGNALS.get(code, code) for code in quote.spam_reasons or []) or 'unclear signals'
    zoho.add_note(GAQL_MODULE, quote.zoho_record_id, title,
                  f'Possible spam ({reasons}) — nothing was created automatically. '
                  'If the request is real, use Create … or Add service…')
    logger.info('intake_spam_note quote=%s', quote.pk)


def suggest_implied(quote: QuoteSubmission) -> list[ServiceSignal]:
    """§7.3 step 6: one `apostille_implied` signal per implied service, evaluated by the rules (suggest by default).

    Runs for suspect quotes too (a suggestion creates no record). Signals wait while the engine is off.
    """
    signals = []
    lines = list(quote.lines.order_by('position'))
    requested = {line.service_key for line in lines}
    for line in lines:
        for service in line.implied_services or []:
            if service not in REGISTRY or service in requested:
                continue
            signal, _ = ServiceSignal.objects.get_or_create(
                dedupe_key=f'{IMPLIED_KIND}:qr:{quote.pk}:{service}',
                defaults={'kind': IMPLIED_KIND, 'source_kind': 'quote', 'source_key': f'qr:{quote.pk}',
                          'source_module': GAQL_MODULE, 'source_record_id': quote.zoho_record_id, 'quote': quote,
                          'service_key': service, 'data': {'from_line': line.service_key}},
            )
            signals.append(signal)
    if flags.engine_mode() == 'off':
        return signals
    for signal in signals:
        if signal.state == 'new':
            rules.evaluate(signal)
    return signals


"""Which lead a web quote becomes (the sales team's rules of 2026-12-22).

1. Embassy legalization asked for → one lead, in the Embassy pipeline, whatever else was asked.
2. An apostille asked for → one lead, in the Apostille pipeline, whatever else was asked. An FBI background check
   counts as an apostille request, because the FBI pipeline (Deals) holds paid orders only, and so does "it needs an
   apostille" answered on an online-notary line.
3. Neither → every service gets its own lead in its own pipeline.

A lead that already exists is kept, and the lead a manager moved takes the services it carried along.

A service that goes along with another one's lead is "carried": it is listed in that lead's comments and is done when
that lead is. A service that already holds a record of its own keeps it. Records retrieval and other / not sure have
no pipeline and never get a lead.

Pure functions over `QuoteLine`s and ServiceLinks (service → its latest link): no HTTP, nothing is saved.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from . import contract as c

if TYPE_CHECKING:
    from crm.models import ServiceLink

    from .models import QuoteLine

EMBASSY = 'embassy'
APOSTILLE = 'apostille'
FBI = 'fbi'

SUGGESTED = 'suggested'
MOVED = 'moved'                         # the lead was moved to another pipeline (`crm.moves`)
GONE_STATES = (MOVED, 'dismissed')      # a manager's decision: the service asks for no lead any more


@dataclass(frozen=True)
class LeadPlan:
    leads: tuple[str, ...] = ()                                   # the services with a lead of their own
    carried: Mapping[str, str] = field(default_factory=dict)      # any other service → the lead that carries it
    single: str | None = None                                     # the one lead of rules 1 and 2


def ordered(lines: Iterable['QuoteLine']) -> list['QuoteLine']:
    """The primary line first, then by position."""
    return sorted(lines, key=lambda line: (not line.is_primary, line.position))


def lead_plan(services: Iterable[str], *, implied: Collection[str] = (), gone: Collection[str] = (),
              settled: Sequence[str] = ()) -> LeadPlan:
    """The plan of these services (primary first). `implied`: services the client's answers ask for
    (`contract.IMPLIED_BY`); `gone`: moved or dismissed ones; `settled`: ones with a link of their own, oldest
    first."""
    wanted = [key for key in dict.fromkeys(services) if key not in c.NO_TARGET_SERVICES and key not in gone]
    if APOSTILLE in gone:
        wanted = [key for key in wanted if key != FBI or key in settled]
    single = next((key for key in settled if key in (EMBASSY, APOSTILLE)), None)
    if EMBASSY in wanted and (single is None or EMBASSY not in settled):
        single = EMBASSY
    elif single is None and APOSTILLE not in gone and (APOSTILLE in {*wanted, *implied}
                                                       or (FBI in wanted and FBI not in settled)):
        single = APOSTILLE
    if single is None:
        return LeadPlan(tuple(wanted))
    own = [key for key in wanted if key in settled and key != single]
    return LeadPlan((single, *own), {key: single for key in wanted if key != single and key not in own}, single)


def quote_plan(lines: Iterable['QuoteLine'], links: Mapping[str, 'ServiceLink'] | None = None) -> LeadPlan:
    """`lead_plan` of a quote's lines and its current links."""
    links = _leads_only(links)
    gone = {key for key, link in links.items() if link.state in GONE_STATES}
    settled = [key for key, link in sorted(links.items(), key=lambda item: item[1].pk or 0)
               if link.state not in (SUGGESTED, *GONE_STATES)]
    lines = ordered(lines)
    implied = {service for line in lines if line.service_key not in {*settled, *gone}
               for service in line.implied_services or []}
    plan = lead_plan([line.service_key for line in lines], implied=implied, gone=gone, settled=settled)
    moved = next((links[key] for key in (EMBASSY, APOSTILLE) if key in links and links[key].state == MOVED), None)
    if moved is None or plan.single == EMBASSY or plan.single in settled:     # an embassy request is never carried
        return plan
    now = moved_to(moved, links)            # None: it went to a card outside this quote
    lead = (now or moved).service_key
    return LeadPlan(tuple(key for key in plan.leads if key in settled),
                    {key: lead for key in (*plan.leads, *plan.carried) if key not in settled},
                    now.service_key if now else None)


def is_failed_move(link: 'ServiceLink') -> bool:
    """A move of a lead to this service that made no card: the lead is still where it was."""
    return link.state == 'failed' and not link.target_record_id and bool((link.overrides or {}).get('move'))


def _leads_only(links: Mapping[str, 'ServiceLink'] | None) -> dict[str, 'ServiceLink']:
    """The links without an FBI one that made no record (it failed, or is older than the rules): that check goes with
    the apostille lead. One that waits for a manager's decision about a deal stays."""
    return {key: link for key, link in (links or {}).items() if not is_failed_move(link)
            if key != FBI or link.target_record_id or link.state in ('needs_decision', *GONE_STATES)}


def moved_to(link: 'ServiceLink | None', links: Mapping[str, 'ServiceLink']) -> 'ServiceLink | None':
    """Where a moved lead is now (a lead can be moved more than once); any other link is its own answer."""
    seen = set()
    while link is not None and link.state == MOVED:
        if link.service_key in seen:
            return None
        seen.add(link.service_key)
        link = links.get((link.overrides or {}).get('moved_to') or '')
    return link


def carriers(lines: Iterable['QuoteLine'], links: Mapping[str, 'ServiceLink'] | None = None
             ) -> dict[str, tuple[str, 'ServiceLink | None']]:
    """service → (the lead it is in, that lead's link) for every line: its own, the one lead of the plan, or the
    pipeline its lead was moved to."""
    lines, links = list(lines), _leads_only(links)
    plan = quote_plan(lines, links)
    found = {}
    for line in lines:
        key = line.service_key
        lead, link = key, links.get(key)
        if link is None or link.state == SUGGESTED:
            lead = plan.carried.get(key, key)
            if key == FBI and lead == key and APOSTILLE in links:
                lead = APOSTILLE          # its apostille lead was moved or dismissed
            link = links.get(lead)
        if link is not None and link.state == MOVED and (now := moved_to(link, links)) is not None:
            lead, link = now.service_key, now      # else it went to a card outside this quote: just moved
        found[key] = (lead, link)
    return found


def lead_line(lines: Iterable['QuoteLine'], service_key: str) -> 'QuoteLine | None':
    """The line a lead is written from: its own, else, for an apostille nobody ticked, the FBI line or the line
    whose answers ask for it."""
    lines = ordered(lines)
    own = next((line for line in lines if line.service_key == service_key), None)
    if own is not None or service_key != APOSTILLE:
        return own
    return next((line for line in lines if line.service_key == FBI), None) \
        or next((line for line in lines if APOSTILLE in (line.implied_services or [])), None)

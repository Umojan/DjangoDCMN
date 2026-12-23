"""Create the requested services of web quotes that still wait for a Create button (DESIGN §7.3, `all` rules).

    manage.py quote_create_pending (--refs Q-123456 [Q-…] | --since YYYY-MM-DD) [--include-test] [--apply]

Dry run by default: one line per quote with its reference, the services it would create and the services it
skips and why. A service is skipped when it already has a created/adopted record, waits for a manager's decision,
was dismissed or its record was deleted, has no pipeline (retrieval, other), is not created automatically, shares
its Zoho module with a service that already has a link or is chosen (mobile + office notary → one Notary record),
or when this client already has a record in its module that may answer the request: one created since the quote
in any stage, or an open one of any age. The engine's own adoption only looks at open records of the last
INTAKE_CANDIDATE_DAYS counted from now, so it would miss what managers made by hand for an older quote; such a
service stays on its Create button for a manager to judge.

A quote with something to create has its GAQL record read first (one GET, as for a Zoho button): a quote marked
spam in Zoho (`Quote_Status = Spam` or the `Useless/Spam Call Leads` bucket), whose record was deleted, or whose
record no longer holds its `dcmn:qr:` key is left out. The dry run makes these reads and the client searches
(GET only) and changes nothing.

`--apply` takes `--refs` only (check the dry run of `--since` first, then pass the references it lists). It sends
each quote's services to `crm.engine.handle` in one call with the record it read (caller `admin`, trigger
`backfill`, client_request_id `qr:{pk}:backfill:{run}`): one ServiceLink and one queued task per service, so a
service that needs a decision or fails never stops the others, and a second run finds the links instead of
duplicating them. Test quotes are left out unless --include-test, suspect quotes (spam_status != clean) always.
Prints references, service keys, Zoho record ids and states only: never a client's name, email or phone.
"""

from datetime import datetime, time

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from crm import adoption, flags, sources, zoho
from crm.engine import external_key, handle
from crm.intake import plan_services
from crm.limits import Budget
from crm.registry import CLOSED_STAGE_PATTERN, KEY_FIELD, REGISTRY
from crm.sources import SourceRef
from crm.writeback import current_links
from quotes.models import GAQL_MODULE, QuoteSubmission

ACTOR = {'kind': 'system'}
TRIGGER = 'backfill'
CALLER = 'admin'
# Link states the command leaves alone, and why; each keeps its Zoho module taken (`module_holders`).
LEFT_ALONE = {
    'created': 'already created', 'adopted': 'already linked', 'needs_decision': 'needs a decision',
    'target_deleted': 'record deleted in Zoho', 'dismissed': 'dismissed', 'moved': 'moved to another pipeline',
}
SKIP_CLIENT_RECORD = ('client has {module} record {ids}, open or made since the quote: check it, then use the '
                      'Create button')
MAX_IDS_SHOWN = 3


class LeftOut(Exception):
    """The quote is not planned (the message says why)."""


def pending_plan(quote: QuoteSubmission) -> tuple[list[str], list[tuple[str, str]]]:
    """(services to create, [(service, why not)]) of one quote, from its lines and current links (no HTTP)."""
    return plan_services(quote, LEFT_ALONE)


def zoho_source(quote: QuoteSubmission) -> SourceRef:
    """The quote's source with its GAQL record read from Zoho (one GET), as the engine reads it for a button.

    Raises LeftOut when the record is gone, not keyed to this quote, or marked spam in Zoho; ZohoTransient /
    ZohoPermanent when Zoho cannot answer.
    """
    try:
        src = sources.resolve(GAQL_MODULE, quote.zoho_record_id)
    except sources.SourceNotFound:
        raise LeftOut('GAQL record not found in Zoho') from None
    except sources.SourceNotAllowed:
        raise LeftOut(f'{GAQL_MODULE} is not in CRM_SOURCES_ALLOWED') from None
    if src.kind != 'quote' or src.key != f'qr:{quote.pk}':
        raise LeftOut(f'GAQL record does not hold the key dcmn:qr:{quote.pk}')
    if sources.is_spam(src):
        raise LeftOut('marked spam in Zoho')
    return src


def client_records(quote: QuoteSubmission, src: SourceRef, service: str, module_of: str = '') -> list[str]:
    """Ids of this client's records in the service's module (or `module_of` another service) that may already answer the request: created on or
    after the quote in any stage (a missing created time counts), or open at any age. A closed record from before
    the quote is an earlier order. A record keyed to this quote's own link is left to the engine, which adopts it;
    so is an FBI apostille deal in Deals (not an FBI check)."""
    spec = REGISTRY[module_of or service]
    found = adoption._search_client(spec, sources.facts_for(src, service), Budget())   # one search GET
    link = current_links(src.key).get(service)
    own_key = link.external_key if link else external_key(src.key, service, 1)
    created_name = adoption.created_field(spec.module)
    ids = []
    for record in found:
        if record.get(KEY_FIELD) == own_key or adoption._not_an_fbi_check(spec, record):
            continue
        created = adoption.parse_time(record.get(created_name))
        is_open = not CLOSED_STAGE_PATTERN.search(str(record.get(spec.stage_field) or ''))
        if is_open or created is None or created >= quote.created_at:
            ids.append(str(record.get('id')))
    return ids


def checked_plan(quote: QuoteSubmission, src: SourceRef, create: list[str], skipped: list[tuple[str, str]]
                 ) -> tuple[list[str], list[tuple[str, str]]]:
    """`create` without the services whose module already holds a record of this client (`client_records`)."""
    kept: list[str] = []
    skipped = list(skipped)
    for service in create:
        ids, module = client_records(quote, src, service), REGISTRY[service].module
        if not ids and service == 'apostille' and 'fbi' in src.requested:    # an FBI check, maybe already in Deals
            ids, module = client_records(quote, src, service, 'fbi'), REGISTRY['fbi'].module
        if ids:
            shown = '/'.join(ids[:MAX_IDS_SHOWN]) + (f' (+{len(ids) - MAX_IDS_SHOWN})' if len(ids) > MAX_IDS_SHOWN
                                                     else '')
            skipped.append((service, SKIP_CLIENT_RECORD.format(module=module, ids=shown)))
        else:
            kept.append(service)
    return kept, skipped


class Command(BaseCommand):
    help = ('Create the requested services of web quotes that no ServiceLink created yet (dry run unless --apply; '
            '--apply needs --refs). Prints references, service keys and Zoho record ids only.')

    def add_arguments(self, parser):
        which = parser.add_mutually_exclusive_group(required=True)
        which.add_argument('--refs', nargs='+', metavar='Q-123456', help='quote references')
        which.add_argument('--since', metavar='YYYY-MM-DD', help='quotes created on or after this date (dry run)')
        parser.add_argument('--include-test', action='store_true', help='also ZZ TEST quotes')
        parser.add_argument('--apply', action='store_true',
                            help='create them, with --refs only (default: dry run, nothing changes)')

    def handle(self, *args, refs=None, since=None, include_test=False, apply=False, **options):
        if apply and flags.engine_mode() != 'live':
            raise CommandError(f'CRM_ENGINE_MODE is {flags.engine_mode()}, not live: nothing would be created. '
                               'Nothing was changed.')
        if apply and not refs:
            raise CommandError('--apply takes --refs only: run the dry run with --since, check each quote, then '
                               'pass the references it lists. Nothing was changed.')
        quotes = self._quotes(refs, since)
        run = timezone.now().strftime('%Y%m%dT%H%M%S')
        planned = applied = left_out = 0
        to_apply: list[str] = []
        for quote in quotes:
            excluded = self._excluded(quote, include_test)
            if excluded:
                left_out += 1
                if refs:
                    self.stdout.write(f'{quote.reference} left out: {excluded}')
                continue
            create, skipped = pending_plan(quote)
            src = None
            if create:
                try:
                    src = zoho_source(quote)
                    create, skipped = checked_plan(quote, src, create, skipped)
                except LeftOut as exc:
                    left_out += 1
                    self.stdout.write(f'{quote.reference} left out: {exc}')
                    continue
                except (zoho.ZohoTransient, zoho.ZohoPermanent) as exc:
                    self.stdout.write(self.style.ERROR(
                        f'{quote.reference} error: Zoho did not answer ({exc.__class__.__name__}); nothing sent'))
                    continue
            planned += len(create)
            if create:
                to_apply.append(quote.reference)
            skip_text = ', '.join(f'{key} ({why})' for key, why in skipped) or '-'
            self.stdout.write(f'{quote.reference} create: {", ".join(create) or "-"} · skip: {skip_text}')
            if apply and create:
                applied += self._apply(quote, src, create, run)
        verb = 'applied' if apply else 'dry run'
        self.stdout.write(f'{verb}: {len(quotes) - left_out} quote(s), {planned} service(s) to create'
                          + (f', {applied} sent to the engine' if apply else ', nothing changed')
                          + (f'; {left_out} quote(s) left out (test, suspect, spam in Zoho or not in Zoho)'
                             if left_out else ''))
        if not apply and to_apply:
            self.stdout.write(f'to apply after checking: --refs {" ".join(to_apply)} --apply')

    def _quotes(self, refs: list[str] | None, since: str | None) -> list[QuoteSubmission]:
        if refs:
            wanted = list(dict.fromkeys(ref.strip().upper() for ref in refs if ref.strip()))
            found = {quote.reference: quote for quote in QuoteSubmission.objects.filter(reference__in=wanted)}
            for ref in wanted:
                if ref not in found:
                    self.stdout.write(f'{ref} not found')
            return [found[ref] for ref in wanted if ref in found]
        try:
            day = datetime.strptime(since, '%Y-%m-%d').date()
        except (TypeError, ValueError) as exc:
            raise CommandError('--since must be YYYY-MM-DD') from exc
        start = timezone.make_aware(datetime.combine(day, time.min))
        return list(QuoteSubmission.objects.filter(created_at__gte=start).order_by('created_at'))

    @staticmethod
    def _excluded(quote: QuoteSubmission, include_test: bool) -> str:
        if quote.is_test and not include_test:
            return 'test quote (use --include-test)'
        if quote.spam_status != 'clean':
            return f'spam status {quote.spam_status}'
        if not quote.zoho_record_id:
            return 'not in Zoho yet'
        return ''

    def _apply(self, quote: QuoteSubmission, src: SourceRef, services: list[str], run: str) -> int:
        """One engine call with the source as read from Zoho, so its spam and test gates see the GAQL record."""
        try:
            result = handle(src, services, mode='create', trigger=TRIGGER, caller=CALLER, actor=ACTOR,
                            client_request_id=f'qr:{quote.pk}:backfill:{run}')
        except Exception as exc:   # recorded on the EngineRequest by the engine; the other quotes go on
            self.stdout.write(self.style.ERROR(f'{quote.reference} error: {exc.__class__.__name__}'))
            return 0
        body = result.body
        states = ', '.join(f'{r.get("service")}={r.get("status")}' for r in body.get('results') or []) or '-'
        detail = f' ({body["detail"]})' if body.get('detail') else ''
        self.stdout.write(f'{quote.reference} {result.request.ref} {body.get("state")}{detail}: {states}')
        return len(services) if result.http_status < 400 and body.get('state') != 'refused' else 0

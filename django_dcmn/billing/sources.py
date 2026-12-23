"""Reading a Zoho record to bill (DESIGN §5.7).

Own maps: `crm.facts.SOURCE_FIELD_MAPS` has no I-9 and no Translation row, and a row there would open the
service engine on the module. Order details are for the panel header only and are never sent to Square.
"""

import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from django.utils.dateparse import parse_datetime

from crm import zoho
from crm.api_views import Refusal
from crm.facts import is_test_name, zoho_text
from crm.flags import org_id
from crm.limits import Budget
from crm.models import ServiceLink
from crm.registry import CLOSED_STAGE_PATTERN
from orders.models import FbiApostilleOrder, MarriageOrder
from quotes.models import GAQL_MODULE, QuoteSubmission

from . import flags, money
from .messages import zoho as messages
from .models import OrderAccount
from .types import RecipientInput
from .zoho_port import CONTACTS_MODULE, get_port

logger = logging.getLogger(__name__)

PANEL_TIMEOUT: zoho.Timeout = (3, 8)
RECORD_ID = re.compile(r'[0-9]{5,25}')
TAB_PATH = re.compile(r'/crm/(?:(?P<org>org[0-9]+)/)?tab/(?P<tab>\w+)/(?P<id>[0-9]{5,25})(?:/.*)?')
WEBSITE_KEY = re.compile(r'dcmn:(fbi|marriage):([0-9]{1,9})')
WEBSITE_ORDERS = {'fbi': FbiApostilleOrder, 'marriage': MarriageOrder}
HIDDEN_STAGE_PATTERN = re.compile(r'(?i)lost|cancel|spam')
SEARCH_LIMIT = 10
DETAIL_MAX = 200
CLOSED_LABEL = 'Closed'   # label of the stage of a closed order in SourceRecord.details


@dataclass(frozen=True)
class SourceMap:
    code: str
    tab: str
    title: tuple[str, ...]
    name: str
    email: tuple[str, ...]
    phone: tuple[str, ...]
    contact: str                              # lookup of the Contact; 'id' on the Contact itself
    kind: str = 'order'
    quantity: str = ''
    paid_field: str = ''
    paid_values: tuple[str, ...] = ()
    stage: tuple[str, ...] = ()
    details: tuple[tuple[str, str], ...] = ()


_DOCUMENT, _COUNTRY = ('Document type', 'Document_Type'), ('Country', 'Country_of_Use')
_TRACKING = ('Tracking id', 'Tracking_ID')
SOURCE_MAPS: dict[str, SourceMap] = {
    'Deals': SourceMap(
        'DL', 'Potentials', ('Deal_Name',), 'Name1', ('Email_1',), ('Phone',), 'Client_Contact',
        paid_field='Payment_Status', paid_values=('Fully Paid', 'Deposit Paid - Pending'), stage=('Stage',),
        details=(('Package', 'Package'), ('Certificate', 'Certificate'), _COUNTRY, _TRACKING)),
    'Apostille_Services': SourceMap(
        'AP', 'CustomModule2', ('Name',), 'Client_Name', ('Client_Email', 'Email'), ('Phone_Number',),
        'Client_Contact', quantity='Number_of_copies', paid_field='Payment_Status',
        # 'Paid' is the actual value behind "Deposit Paid" in this module.
        paid_values=('Fully Paid', 'Deposit Paid', 'Paid', 'Refunded', 'Refund Processed'), stage=('Status',),
        details=(_DOCUMENT, _COUNTRY, ('Copies', 'Number_of_copies'), _TRACKING)),
    'Embassy_Legalization': SourceMap(
        'EM', 'CustomModule1', ('Name',), 'Client_Name', ('Email',), ('Phone',), 'Client_Contact',
        paid_field='Payment_Status', paid_values=('Fully Paid', 'Deposit Paid'), stage=('Status',),
        details=(_DOCUMENT, ('Country', 'Country_of_Legalization'), _TRACKING)),
    'Translation_Services': SourceMap(
        'TR', 'CustomModule3', ('Name',), 'Client_Name1', ('Email',), ('Phone',), 'Client_Name',
        quantity='Pages', paid_field='Payment_Status', paid_values=('Fully Paid', 'Deposit'),
        stage=('Translation_Status',),
        details=(('Languages', 'Languages'), ('Translation', 'Translation_Type'), ('Pages', 'Pages'),
                 ('Documents', 'Number_of_Document'), _TRACKING)),
    'FINGERPRINT_SERVICES': SourceMap(
        'FP', 'CustomModule10', ('Name',), 'Client_Name', ('Email',), ('Phone',), 'Client_Name',
        quantity='Number_of_Cards', paid_field='Amount_Paid', stage=('Fingerprint_Stage',),
        details=(('Service', 'Fingerprint_Service_Type'), ('Cards', 'Number_of_Cards'))),
    'Notary_Services': SourceMap(
        'NT', 'CustomModule6', ('Name',), 'Client_Name', ('Client_Email',), ('Client_Phone_Number',), 'Client_Name',
        quantity='Number_of_Documents', stage=('Notary_Stages',),
        details=(('Service', 'Service_Requesting'), _DOCUMENT, ('Documents', 'Number_of_Documents'))),
    'I_9_Verification': SourceMap(
        'I9', 'CustomModule5', ('Name',), 'Client_Name', ('Client_Email',), ('Client_Phone',), 'Client_Contact',
        paid_field='Payment_Status', paid_values=('Fully Paid', 'Deposit'), stage=('Stage',), details=(_DOCUMENT,)),
    # Amount_Paid of Triple Seal is an order total set by the Stripe flow: no proof of payment.
    'Triple_Seal_Apostilles': SourceMap(
        'TS', 'CustomModule4', ('Name',), 'Client_Name', ('Client_Email',), ('Client_Phone',), 'Client_Contact',
        quantity='Number_of_Copies', paid_field='Payment_Status', paid_values=('Fully Paid', 'Deposit'),
        stage=('Stage',),
        details=(('Legalization', 'Type_of_Legalization'), ('Copies', 'Number_of_Copies'))),
    GAQL_MODULE: SourceMap(
        'GQ', 'CustomModule7', ('Quote_Reference', 'Name'), 'Client_Name', ('Client_Email',), ('Client_Phone',),
        'Name_of_Client', kind='quote', stage=('GET_A_QUOTE_LEADS', 'Quote_Status'),
        details=(('Services requested', 'Services_Requested'), _DOCUMENT, _COUNTRY)),
    CONTACTS_MODULE: SourceMap(
        'CT', 'Contacts', ('Full_Name',), 'Full_Name', ('Email',), ('Phone', 'Mobile'), 'id', kind='contact'),
}
MODULE_OF_TAB = {source_map.tab: module for module, source_map in SOURCE_MAPS.items()}


@dataclass(frozen=True)
class SourceRecord:
    module: str
    record_id: str
    code: str
    title: str
    url: str
    name: str
    email: str
    phone: str
    contact_id: str | None
    quote_id: str | None
    is_test: bool
    quantity: int
    details: tuple[tuple[str, str], ...]
    payment_hint: str
    has_payment: bool
    raw: dict = field(default_factory=dict, repr=False, compare=False)   # the Zoho record, for the app `booking`


# --- One record -------------------------------------------------------------------------------------

def gate(module: str, record_id: str, *, timeout=None) -> SourceRecord:   # raises crm.api_views.Refusal
    """Flags → module allowed → circuit → one GET → not found → test only."""
    if flags.effective_mode() != 'off' and module not in flags.sources_allowed():
        raise Refusal(403, 'module_not_allowed', messages.MODULE_NOT_ALLOWED)
    record = _read(module, record_id, timeout)
    if flags.test_only() and not is_test_record(module, record):
        raise Refusal(403, 'test_only', messages.TEST_ONLY)
    return from_record(module, record)


def gate_to_cancel(module: str, record_id: str) -> SourceRecord:
    """Without the module list and test only: a cancel only stops a money request (§6.2)."""
    return from_record(module, _read(module, record_id, None))


def _read(module: str, record_id: str, timeout) -> dict:
    if flags.effective_mode() == 'off':
        raise Refusal(503, 'off', messages.OFF)
    if module not in SOURCE_MAPS:
        raise Refusal(403, 'module_not_allowed', messages.MODULE_NOT_ALLOWED)
    if not RECORD_ID.fullmatch(str(record_id)):   # it becomes a part of the Zoho URL
        raise Refusal(404, 'not_found', messages.NOT_FOUND)
    if zoho.circuit_is_open():
        raise Refusal(503, 'zoho_down', messages.ZOHO_DOWN)
    try:
        record = get_port().get(module, str(record_id), timeout=timeout or PANEL_TIMEOUT)
    except (zoho.ZohoTransient, zoho.ZohoPermanent):
        raise Refusal(503, 'zoho_down', messages.ZOHO_DOWN) from None
    if record is None:
        raise Refusal(404, 'not_found', messages.NOT_FOUND)
    return {**record, 'id': str(record_id)}


def is_test_record(module: str, record: dict) -> bool:
    """The client name starts with ZZ TEST."""
    return is_test_name(_text(record.get(SOURCE_MAPS[module].name)))


def from_record(module: str, record: dict) -> SourceRecord:
    """A Zoho record as billing sees it; one ServiceLink query for the parent quote."""
    source_map = SOURCE_MAPS[module]
    record_id = str(record.get('id') or '')
    hints = _payment_hints(source_map, record)
    return SourceRecord(
        module=module, record_id=record_id, code=source_map.code, title=_first(record, source_map.title),
        url=zoho.record_url(source_map.tab, record_id), name=_text(record.get(source_map.name)),
        email=_first(record, source_map.email), phone=_first(record, source_map.phone),
        contact_id=_lookup_id(record.get(source_map.contact)), quote_id=_quote_id(module, record_id, record),
        is_test=is_test_record(module, record), quantity=_quantity(record.get(source_map.quantity)),
        details=_details(module, record), payment_hint=' · '.join(hints), has_payment=bool(hints), raw=record)


def _text(value) -> str:
    """A Zoho value as one line: a lookup gives its name, a list its values."""
    value = zoho_text(value)
    if isinstance(value, (list, tuple)):
        value = ', '.join(str(item) for item in value)
    return '' if value is None else ' '.join(str(value).split())


def _first(record: dict, names: tuple[str, ...]) -> str:
    return next((text for name in names if (text := _text(record.get(name)))), '')


def _lookup_id(value) -> str | None:
    if isinstance(value, dict):
        value = value.get('id')
    return str(value) if value and RECORD_ID.fullmatch(str(value)) else None


def _quantity(value) -> int:
    text = _text(value)
    return int(text) if re.fullmatch(r'[1-9][0-9]?', text) else 1


def _details(module: str, record: dict) -> tuple[tuple[str, str], ...]:
    rows = [(label, _text(record.get(field))[:DETAIL_MAX]) for label, field in SOURCE_MAPS[module].details]
    if stage_class(module, record) == 'closed':
        rows.append((CLOSED_LABEL, _first(record, SOURCE_MAPS[module].stage)[:DETAIL_MAX]))
    return tuple((label, text) for label, text in rows if text)


def _payment_hints(source_map: SourceMap, record: dict) -> list[str]:
    hints = []
    paid = record.get(source_map.paid_field)
    if source_map.paid_values:
        if paid in source_map.paid_values:
            hints.append(messages.ZOHO_SAYS.format(value=paid))
    elif isinstance(paid, (int, float)) and paid > 0:
        hints.append(messages.ZOHO_AMOUNT_PAID.format(amount=money.fmt(round(paid * 100))))
    match = WEBSITE_KEY.fullmatch(str(record.get(zoho.KEY_FIELD) or ''))
    if match and WEBSITE_ORDERS[match[1]].objects.filter(pk=int(match[2]), is_paid=True).exists():
        hints.append(messages.PAID_ON_WEBSITE)
    return hints


def _quote_id(module: str, record_id: str, record: dict) -> str | None:
    """The parent quote of an order: its lookup, else the ServiceLink that made it (Triple Seal has no lookup)."""
    if SOURCE_MAPS[module].kind != 'order':
        return None
    quote_id = _lookup_id(record.get('Quote_Request'))
    if quote_id or not record_id:
        return quote_id
    links = ServiceLink.objects.filter(target_module=module, target_record_id=record_id).select_related('quote')
    for link in links.order_by('-created_at'):
        if link.quote_id and link.quote.zoho_record_id:
            return link.quote.zoho_record_id
        if link.source_module == GAQL_MODULE and link.source_record_id:
            return link.source_record_id
    return None


# --- Stages -----------------------------------------------------------------------------------------

def stage_class(module: str, record: dict) -> str:
    """'hidden' (lost, canceled, spam), 'closed' (delivered, completed, …) or 'open'."""
    stages = ' | '.join(_text(record.get(field)) for field in SOURCE_MAPS[module].stage)
    if HIDDEN_STAGE_PATTERN.search(stages):
        return 'hidden'
    return 'closed' if CLOSED_STAGE_PATTERN.search(stages) else 'open'


def is_closed(source: SourceRecord) -> bool:
    return any(label == CLOSED_LABEL for label, _ in source.details)


# --- Accounts ---------------------------------------------------------------------------------------

def account_for(source: SourceRecord) -> OrderAccount:
    """The account of a record just read; its links and test mark follow the record."""
    values = {
        'zoho_contact_id': source.contact_id or '', 'email_hash': _email_hash(source.email),
        'parent_quote_id': source.quote_id or '', 'is_test': source.is_test,
        'quote': _submission(source.record_id if source.module == GAQL_MODULE else source.quote_id),
    }
    account, created = OrderAccount.objects.get_or_create(
        environment=flags.environment(), module=source.module, record_id=source.record_id,
        defaults={'kind': SOURCE_MAPS[source.module].kind, **values})
    if created:
        return account
    old_parent = account.parent_quote_id
    if account.zoho_state == 'off':   # it was not found at a write, and it is there
        values['zoho_state'] = 'dirty'
    changed = [name for name, value in values.items() if getattr(account, name) != value]
    for name in changed:
        setattr(account, name, values[name])
    if changed:
        account.save(update_fields=changed)
    if 'parent_quote_id' in changed:
        from .zoho_sync import mark_dirty   # zoho_sync imports this module

        mark_dirty(OrderAccount.objects.filter(
            environment=account.environment, module=GAQL_MODULE,
            record_id__in=[quote_id for quote_id in (old_parent, account.parent_quote_id) if quote_id]))
    return account


def family_of(account: OrderAccount) -> list[OrderAccount]:
    """The record, its parent quote (made if new) and its child orders.

    The Contact is not family: an invoice on it is `loose` for an order (§2.9 row 5). `locks.keys_for` takes it
    as `contact_id`.
    """
    family = [account]
    if account.parent_quote_id:
        family.append(parent_account(account))
    if account.kind == 'quote':
        family += OrderAccount.objects.filter(environment=account.environment, parent_quote_id=account.record_id)
    return family


def parent_account(account: OrderAccount) -> OrderAccount:
    """The account of the parent quote, with the client of the child until the quote itself is read."""
    return OrderAccount.objects.get_or_create(
        environment=account.environment, module=GAQL_MODULE, record_id=account.parent_quote_id,
        defaults={'kind': 'quote', 'zoho_contact_id': account.zoho_contact_id, 'email_hash': account.email_hash,
                  'quote': account.quote})[0]


def contact_account(contact_id: str) -> OrderAccount:
    """The account of a Contact, for its Square customer id (§5.6 rule 9)."""
    return OrderAccount.objects.get_or_create(
        environment=flags.environment(), module=CONTACTS_MODULE, record_id=contact_id,
        defaults={'kind': 'contact', 'zoho_contact_id': contact_id})[0]


def _email_hash(email: str) -> str:
    """The hash an invoice to this address gets; empty for text that is no address."""
    from .drafts import normalise   # drafts imports this module

    return normalise(RecipientInput('', email, '')).email_hash


def _submission(quote_id: str | None) -> QuoteSubmission | None:
    rows = list(QuoteSubmission.objects.filter(zoho_record_id=quote_id)[:2]) if quote_id else []
    return rows[0] if len(rows) == 1 else None


# --- Orders of a contact (§1.10) ----------------------------------------------------------------------

def find_orders(email: str, contact_id: str | None, *, budget: Budget) -> tuple[list[SourceRecord], bool]:
    """(orders and quotes of this email, newest first with the closed ones at the end; some module failed)."""
    email = email.strip().casefold()
    if not email:
        return [], False
    found: list[tuple[tuple, SourceRecord]] = []
    partial = False
    for module in flags.sources_allowed():
        if module == CONTACTS_MODULE:
            continue
        criteria = 'or'.join(f'({field}:equals:{zoho.criteria_value(email)})' for field in SOURCE_MAPS[module].email)
        try:
            rows = get_port().search(module, f'({criteria})' if 'or(' in criteria else criteria,
                                     per_page=SEARCH_LIMIT, timeout=budget.timeout())
        except (zoho.ZohoTransient, zoho.ZohoPermanent) as exc:
            logger.warning('billing_find_orders_incomplete module=%s code=%s', module, exc.code)
            partial = True
            continue
        found += [(_recency(row), from_record(module, row)) for row in rows
                  if _is_order_of(module, row, email, contact_id)]
    found.sort(key=lambda item: item[0], reverse=True)
    sources = [source for _, source in found]
    return sorted(sources, key=is_closed), partial


def _is_order_of(module: str, row: dict, email: str, contact_id: str | None) -> bool:
    source_map = SOURCE_MAPS[module]
    if email not in [_text(row.get(field)).casefold() for field in source_map.email]:
        return False   # Zoho's equals can return similar addresses
    if flags.test_only() and not is_test_record(module, row):
        return False
    row_contact = _lookup_id(row.get(source_map.contact))
    return stage_class(module, row) != 'hidden' and (not contact_id or row_contact in (None, contact_id))


def _recency(row: dict) -> tuple[float, int]:
    """Translation hides Created_Time; ids grow with time."""
    try:
        created = parse_datetime(row.get('Created_Time') or row.get('Modified_Time') or '')
    except (TypeError, ValueError):
        created = None
    return created.timestamp() if created and created.tzinfo else 0.0, int(_lookup_id(row.get('id')) or 0)


def parse_zoho_url(url: str) -> tuple[str, str] | None:
    """(module, record id) of a pasted record link of this org, or None."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    match = TAB_PATH.fullmatch(parts.path)
    if parts.scheme != 'https' or parts.netloc != 'crm.zoho.com' or not match:
        return None
    if match['org'] not in (None, org_id()) or match['tab'] not in MODULE_OF_TAB:
        return None
    return MODULE_OF_TAB[match['tab']], match['id']

"""The `Get_A_Quote_Leads` record of a v3 quote (DESIGN §5.3).

`build_gaql_record` maps a submission to the GAQL create payload; `guarded_record` passes it through
`crm.schema.guard`, which drops what Zoho would not accept. Only `External_Order_Key`, `Name` and the
bucket block the create.

The bucket (`GET_A_QUOTE_LEADS`, the column of the GAQL kanban) is `Web Quote Request` (DESIGN D3, C1). With
QUOTE_SERVICE_BUCKETS on, a quote that becomes one lead (`quotes.plan`: embassy, or an apostille or an FBI check,
whatever else was asked) and a quote for one service (translation aside) go to that service's column instead, as
the classic forms did. The record is still created with `trigger: []`, so no copy rule fires on it. Until the copy
rules fire on a bucket change alone (ZOHO-SETUP Z12), an edit of such a quote in the Zoho UI makes a copy in the
service module, as it does for the classic forms' quotes.
"""

from crm import schema
from crm.schema import GuardResult

from . import contract as c
from . import flags, geo, plan
from .models import GAQL_MODULE, QuoteLine, QuoteSubmission
from .render import comments_text, line_price_text, line_summary, lines_text, source_page

GAQL_BLOCKING = ('External_Order_Key', 'Name', 'GET_A_QUOTE_LEADS')
WEB_QUOTE_REQUEST = 'Web Quote Request'
# The six bucket values the native copy rules fire on (DESIGN §6.5): written only with QUOTE_SERVICE_BUCKETS.
COPYING_VALUES = frozenset({
    'Apostille Service', 'Notary Service', 'Translation Service', 'Embassy Legalization Services',
    'I-9 Employment Verification Services', 'Fingerprinting Services',
})
# The column of a one-lead quote (QUOTE_SERVICE_BUCKETS). An FBI check goes to the apostille column; records
# retrieval and other / not sure have no column and stay in `Web Quote Request`.
SERVICE_BUCKETS = {
    'apostille': 'Apostille Service',
    'embassy': 'Embassy Legalization Services',
    'translation': 'Translation Service',
    'mobile-notary': 'Notary Service',
    'ron': 'Notary Service',
    'office-notary': 'Notary Service',
    'i9': 'I-9 Employment Verification Services',
    'fingerprinting': 'Fingerprinting Services',
}
ADDON_BUCKET_SERVICES = ('translation',)    # rides along with the main service, as the classic forms' checkbox
SUBFORM_FIELD = 'Quote_Lines'

NAME_MAX = 120
PHONE_MAX = 30
EMAIL_MAX = 100
TEXT_MAX = 255
LANGUAGE = {'en': 'English', 'es': 'Spanish'}

# Document_Type lists every line of the quote (text 255): `Mobile Notary: Power of attorney; Apostille: …`.
DOC_SEPARATOR = '; '
EMBASSY_DOC_TYPES = {
    'personal': 'Personal documents', 'corporate': 'Company documents',
    'both': 'Personal and company documents', 'unsure': 'Not sure',
}
NOTARY_SERVICES = ('mobile-notary', 'ron', 'office-notary')


def record_key(quote: QuoteSubmission) -> str:
    """`dcmn:qr:{pk}`: never collides with the legacy `dcmn:quote:{id}` keys (DESIGN D7)."""
    return f'dcmn:qr:{quote.pk}'


def record_name(quote: QuoteSubmission) -> str:
    """`Q-482913 · Maria Fernández`, cut to fit 120 (the guard never cuts a Name)."""
    prefix = f'{quote.reference} · '
    return prefix + quote.full_name[:NAME_MAX - len(prefix)]


def primary_line(lines: list[QuoteLine]) -> QuoteLine | None:
    return next((line for line in lines if line.is_primary), lines[0] if lines else None)


def build_gaql_record(quote: QuoteSubmission, *, subform: bool = False) -> dict:
    """The §5.3 create payload, before the schema guard; `subform` adds the `Quote_Lines` rows."""
    lines = list(quote.lines.order_by('position'))
    primary = primary_line(lines)
    targetable = [line for line in lines if line.service_key not in c.NO_TARGET_SERVICES]

    record = {
        'Name': record_name(quote),
        'External_Order_Key': record_key(quote),
        'Quote_Reference': quote.reference,
        'GET_A_QUOTE_LEADS': bucket(quote, lines),
        'Quote_Status': 'New',     # written once, here; managers own it afterwards (DESIGN C7)
        'Service_Progress': 'Not started' if targetable else 'Nothing to create',
        'Lines_Pending': len(targetable),
        'Primary_Service': c.SERVICE_DISPLAY.get(quote.primary_service or (primary and primary.service_key)),
        'Services_Requested': [c.SERVICE_DISPLAY[line.service_key] for line in lines],
        'Services_Created': [],
        'Quote_Lines_Text': lines_text(quote),
        'Client_Name': quote.full_name,
        'Client_Phone': quote.phone_e164 or quote.phone_raw[:PHONE_MAX],
    }
    if quote.email and len(quote.email) <= EMAIL_MAX:
        record['Client_Email'] = quote.email
    if quote.zoho_contact_id:
        record['Name_of_Client'] = {'id': quote.zoho_contact_id}
    if quote.zoho_attribution_id:
        record['Attribution_Record'] = {'id': quote.zoho_attribution_id}
    record.update(_document_fields(lines, primary))
    location = client_location(quote)
    if location:
        record['Client_Address_Location'] = location   # the client's own address wins over the notary ZIP
    if quote.when in c.WHEN_LABELS:
        record['Urgency'] = c.WHEN_LABELS[quote.when]
    if quote.deadline:
        record['Date_Time'] = f'By {quote.deadline.isoformat()}'
    if quote.effective_channel in c.CHANNEL_DISPLAY:
        record['Contact_Preference'] = c.CHANNEL_DISPLAY[quote.effective_channel]
    record['WhatsApp_Opt_In'] = quote.whatsapp_opt_in
    record['SMS_Opt_In'] = quote.sms_opt_in
    if quote.consent_text_version:
        record['Consent_Version'] = quote.consent_text_version
    record['Lead_Language'] = LANGUAGE.get(quote.locale, 'English')
    page = source_page(quote)
    if page:
        record['Quote_Source_Page'] = page[:TEXT_MAX]
    record['Client_Comments'] = comments_text(quote)
    owner = flags.quote_owner_id()
    if owner:
        record['Owner'] = {'id': owner}
    if subform:
        record[SUBFORM_FIELD] = [_subform_row(quote, line) for line in lines]
    return {name: value for name, value in record.items() if value is not None}


def bucket(quote: QuoteSubmission, lines: list[QuoteLine]) -> str:
    """The GAQL column with QUOTE_SERVICE_BUCKETS on: the one lead's (`quotes.plan`), else the one service's
    (translation aside), else `Web Quote Request`. A suspect quote and a package of several leads stay in
    `Web Quote Request`, also when the services share a column (two kinds of notary): the second one is still to
    be created from the quote."""
    if not flags.service_buckets() or quote.spam_status == 'suspect':
        return WEB_QUOTE_REQUEST
    single = plan.quote_plan(lines).single
    if single:
        return SERVICE_BUCKETS.get(single, WEB_QUOTE_REQUEST)
    services = {line.service_key for line in lines}
    main = services - set(ADDON_BUCKET_SERVICES) or services
    if len(main) != 1:
        return WEB_QUOTE_REQUEST
    return SERVICE_BUCKETS.get(main.pop(), WEB_QUOTE_REQUEST)


def client_location(quote: QuoteSubmission) -> str:
    """`Client_Address_Location` from the contact: address and ZIP, or `ZIP <zip>`; '' when neither was given."""
    return geo.location_text(quote.address, quote.zip_code)[:TEXT_MAX]


def _document_fields(lines: list[QuoteLine], primary: QuoteLine | None) -> dict:
    """Document_Type (every line), Country_of_Use and Number_Of_Documents (apostille and embassy lines, only if
    answered) and the mobile-notary ZIP."""
    fields: dict = {}
    docs = documents_text(lines)
    if docs:
        fields['Document_Type'] = docs
    legal = [line for line in lines if line.service_key in ('apostille', 'embassy')]
    if primary in legal:
        legal.remove(primary)
        legal.insert(0, primary)
    count = next((line.answers['count'] for line in legal if isinstance((line.answers or {}).get('count'), int)), None)
    if count is not None:
        fields['Number_Of_Documents'] = count   # never a default 1 [04 R4]
    countries = [(c.SERVICE_DISPLAY[line.service_key], c.country_name(line.answers['country']))
                 for line in legal if (line.answers or {}).get('country')]
    if len({country for _, country in countries}) == 1:
        fields['Country_of_Use'] = countries[0][1][:TEXT_MAX]
    elif countries:
        fields['Country_of_Use'] = _join([f'{name}: {country}' for name, country in countries])
    zip_line = next((line for line in lines if line.service_key == 'mobile-notary' and (line.answers or {}).get('zip')),
                    None)
    if zip_line is not None:
        # Pages before the contact address sent only this ZIP; build_gaql_record replaces it with the contact's.
        fields['Client_Address_Location'] = f'ZIP {zip_line.answers["zip"]}'
    return fields


def documents_text(lines: list[QuoteLine]) -> str:
    """`Mobile Notary: Power of attorney; Apostille: Birth, marriage or death; I-9 Verification` (≤255)."""
    parts = []
    for line in lines:
        name = c.SERVICE_DISPLAY.get(line.service_key, line.service_key)
        detail = _line_detail(line.service_key, line.answers or {})
        parts.append(f'{name}: {detail}' if detail else name)
    return _join(parts)


def _join(parts: list[str]) -> str:
    """The parts joined by `; `, cut at a part boundary with `…` when longer than the text field."""
    text = DOC_SEPARATOR.join(parts)
    if len(text) <= TEXT_MAX:
        return text
    kept = []
    for part in parts:
        if len(DOC_SEPARATOR.join(kept + [part])) + len(DOC_SEPARATOR) + 1 > TEXT_MAX:
            break
        kept.append(part)
    return (DOC_SEPARATOR.join(kept) + DOC_SEPARATOR + '…') if kept else text[:TEXT_MAX - 1] + '…'


def _line_detail(service: str, answers: dict) -> str:
    """The document (or the closest detail) the client gave for one line; '' when none."""
    if service == 'apostille' and answers.get('doc'):
        return c.APOSTILLE_DOC_LABELS.get(answers['doc'], '')
    if service == 'embassy' and answers.get('kind'):
        return EMBASSY_DOC_TYPES.get(answers['kind'], '')
    if service in NOTARY_SERVICES and answers.get('doc'):
        return c.ANSWER_LABELS[(service, 'doc')].get(answers['doc'], '')
    if service == 'translation' and answers.get('from') and answers.get('to'):
        return f'{c.language_name(answers["from"])} → {c.language_name(answers["to"])}'
    if service == 'fingerprinting' and answers.get('type'):
        return c.ANSWER_LABELS[('fingerprinting', 'type')].get(answers['type'], '')
    return ''


def _subform_row(quote: QuoteSubmission, line: QuoteLine) -> dict:
    """One `Quote_Lines` row at create (phase 2, QUOTE_V3_SUBFORM=auto)."""
    no_target = line.service_key in c.NO_TARGET_SERVICES
    return {
        'Service': c.SERVICE_DISPLAY[line.service_key],
        'Service_Key': line.service_key,
        'Line_Ref': f'{quote.reference}/{line.position}',
        'Details': line_summary(line)[:2000],
        'Price_Shown': line_price_text(line)[:TEXT_MAX],
        'Line_Status': 'No pipeline' if no_target else 'Requested',
    }


def use_subform() -> bool:
    """Subform rows only with QUOTE_V3_SUBFORM=auto and the field present in the metadata (DESIGN §5.3)."""
    return flags.subform_mode() == 'auto' and SUBFORM_FIELD in (schema.get_fields(GAQL_MODULE) or {})


def guarded_record(quote: QuoteSubmission, *, subform: bool | None = None) -> GuardResult:
    """The payload as it may be written: off-list values dropped, text cut, blocking fields reported."""
    record = build_gaql_record(quote, subform=use_subform() if subform is None else subform)
    result = schema.guard(GAQL_MODULE, record, GAQL_BLOCKING)
    if 'GET_A_QUOTE_LEADS' in result.blocked and record['GET_A_QUOTE_LEADS'] != WEB_QUOTE_REQUEST:
        # A service column Zoho no longer offers: the quote still lands, in `Web Quote Request`.
        result = schema.guard(GAQL_MODULE, {**record, 'GET_A_QUOTE_LEADS': WEB_QUOTE_REQUEST}, GAQL_BLOCKING)
    return result


def dropped_text(result: GuardResult) -> str:
    """`Not recorded in Zoho fields: Urgency 'As soon as possible', …` for the receipt Note; '' when none."""
    if not result.dropped:
        return ''
    items = ', '.join(f"{name} '{value}'" for name, value in result.dropped)
    return f'Not recorded in Zoho fields: {items}'

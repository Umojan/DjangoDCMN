# orders/services/whatconverts.py
"""
WhatConverts integration service.
Handles phone call lead processing, service detection, and duplicate matching.
"""

import json
import logging
import re
import traceback
from datetime import datetime, timezone as dt_timezone
from typing import Any, Dict, List, Optional, Tuple
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.db.models import Q

logger = logging.getLogger(__name__)


# =============================================================================
# SERVICE DETECTION FROM LANDING URL
# =============================================================================

# IMPORTANT: Order matters! More specific patterns must come before generic ones.
# '/apostille-fbi' must be checked BEFORE '/apostille' to avoid false matches.
SERVICE_URL_PATTERNS = [
    ('fbi', [
        '/apostille-fbi',
        '/apostille-fbi-form',
        '/fbi-apostille',
    ]),
    ('embassy', [
        '/embassy-legalization',
        '/embassy-legalization-form',
    ]),
    ('translation', [
        '/translation-services',
        '/translation-form',
        '/translation-languages',
    ]),
    ('marriage', [
        '/triple-seal-marriage',
        '/seal-marriage-form',
    ]),
    ('i9', [
        '/i-9-verification-form',
        '/i-9',
    ]),
    ('notary', [
        '/online-notary-form',
        '/mobile-notary-services',
    ]),
    # apostille LAST — generic '/apostille' would match fbi/embassy URLs otherwise
    ('apostille', [
        '/apostille-services-form',
        '/ssa-letter-apostille-services',
        '/nara-apostille-services',
        '/uscis-apostille-services',
        '/nationwide-apostille-services',
        '/arlington-apostille',
        '/apostille',
    ]),
]

# Zoho module a call goes to. An FBI call is an unconfirmed request, and the sales team works those as
# apostille leads: the FBI pipeline (Deals) holds paid orders only.
SERVICE_TO_ZOHO_MODULE = {
    'fbi': 'Apostille_Services',
    'embassy': 'Embassy_Legalization',
    'translation': 'Translation_Services',
    'apostille': 'Apostille_Services',
    'marriage': 'Triple_Seal_Apostilles',
    'i9': 'I_9_Verification',
    'notary': 'Notary_Services',
    'quote': 'Get_A_Quote_Leads',
}
# Zoho module of a web form order of each type.
ORDER_ZOHO_MODULE = {**SERVICE_TO_ZOHO_MODULE, 'fbi': 'Deals'}


def calls_of_service(service_type: str) -> Q:
    """The calls about this service, and those whose lead a manager moved into its pipeline."""
    module = ORDER_ZOHO_MODULE.get(service_type)
    query = Q(detected_service=service_type)
    if module and module != SERVICE_TO_ZOHO_MODULE['quote']:       # nobody moves a lead to Get A Quote
        at_home = [service for service, home in SERVICE_TO_ZOHO_MODULE.items() if home == module]
        query |= Q(zoho_module=module) & ~Q(detected_service__in=at_home)
    return query


def is_in_order_pipeline(phone_lead: 'PhoneCallLead', order_type: str) -> bool:
    """The call's Zoho record is in the module of this order type, so the order can be written into it. An FBI call
    (in Apostille) and a lead moved to another pipeline are not: the order gets a record of its own."""
    module = ORDER_ZOHO_MODULE.get(order_type)
    return not phone_lead.zoho_module or not module or phone_lead.zoho_module == module


def detect_service_from_url(landing_url: str) -> Tuple[Optional[str], Optional[str]]:
    """
    Detect service type from landing URL.

    Returns:
        Tuple of (service_name, zoho_module)
    """
    if not landing_url:
        return None, None

    landing_url_lower = landing_url.lower()

    # Ignore tracking pages
    if '/tracking' in landing_url_lower:
        logger.info(f"Ignoring tracking page: {landing_url}")
        return None, None

    # Check each service pattern (order matters — specific patterns first)
    for service, patterns in SERVICE_URL_PATTERNS:
        for pattern in patterns:
            if pattern in landing_url_lower:
                zoho_module = SERVICE_TO_ZOHO_MODULE.get(service)
                logger.info(f"✅ Detected service '{service}' from URL: {landing_url}")
                return service, zoho_module

    logger.info(f"❓ Could not detect service from URL: {landing_url}")
    return None, None


# =============================================================================
# DUPLICATE DETECTION
# =============================================================================

# Fewer digits than this is not a phone number ('+1', an extension): matching on it with
# __icontains would hit almost any record and swallow the call.
MIN_PHONE_DIGITS = 7


def _phone_digits(phone) -> str:
    """Last 10 digits of a phone number, or '' when it has too few digits to match on."""
    digits = ''.join(c for c in safe_text(phone) if c.isdigit())
    return digits[-10:] if len(digits) >= MIN_PHONE_DIGITS else ''


def find_duplicate_phone_lead(phone: str = None, email: str = None, service_type: str = None) -> Optional['PhoneCallLead']:
    """
    Check if a phone call lead already exists with the same contact info AND service type.

    CRITICAL: Only searches within the same service pipeline.
    FBI call → Only matches FBI phone leads (one left in Deals from before FBI calls went to Apostille is no lead)
    I-9 call → Only matches I-9 phone leads

    Args:
        phone: Phone number
        email: Email address
        service_type: Service type (fbi, marriage, embassy, etc.)

    Returns:
        Existing PhoneCallLead or None
    """
    from ..models import PhoneCallLead

    if not phone and not email:
        return None

    query = Q()

    if phone:
        # Normalize phone (remove spaces, dashes, parentheses)
        normalized_phone = _phone_digits(phone)
        if normalized_phone:
            query |= Q(contact_phone__icontains=normalized_phone)  # Match last 10 digits

    if email:
        query |= Q(contact_email__iexact=email)

    # A phone with no usable digits ('Restricted', '+1') and no email: nothing to match on.
    # Without this the service filter below would be the whole query and pick the pipeline's
    # latest lead, so this call would overwrite someone else's lead and never reach Zoho.
    if not query:
        return None

    # CRITICAL: Filter by service type to avoid cross-service duplicates
    # FBI phone lead should NOT match I-9 phone lead even with same phone
    if service_type:
        query &= calls_of_service(service_type)
        logger.info(f"🔍 Checking for duplicate phone lead in '{service_type}' pipeline only")

    if query:
        leads = PhoneCallLead.objects.filter(query).order_by('-created_at')
        existing = next((lead for lead in leads if not _is_unconfirmed_in_deals(lead)), None)
        if existing:
            logger.info(f"🔄 Found existing phone lead: {existing.id} (phone={phone}, service={service_type})")
            return existing

    return None


def _is_unconfirmed_in_deals(lead: 'PhoneCallLead') -> bool:
    """An FBI call from before FBI calls went to Apostille that nobody took into work: a new call of the client is a
    new lead. A deal in work, one a manager moved to Deals or a paid order's is the client's real card."""
    from crm.models import ServiceLink
    from ..zoho_sync import get_record_by_id

    if lead.detected_service != 'fbi' or lead.zoho_module != 'Deals' or lead.matched_with_form:
        return False
    if not lead.zoho_lead_id:
        return True
    if ServiceLink.objects.filter(target_module='Deals', target_record_id=lead.zoho_lead_id).exists():
        return False
    try:
        deal = get_record_by_id('Deals', lead.zoho_lead_id, ['Stage'])
    except Exception:
        logger.exception('Stage of deal %s not read', lead.zoho_lead_id)
        return True         # rather a second lead than a call nobody sees
    return deal is None or deal.get('Stage') == 'Phone Call Received'


def find_matching_order(phone: str = None, email: str = None, service_type: str = None) -> Optional[Tuple[str, int, object]]:
    """
    Search for matching web form order by phone/email within the same service pipeline.

    CRITICAL: Only searches within the same service type.
    FBI phone call → Only matches FBI orders, and only paid ones: an unpaid one is not in Zoho, so skipping the
    call would lose the client
    I-9 phone call → Only matches I-9 orders

    Args:
        phone: Phone number from WhatConverts
        email: Email address from WhatConverts
        service_type: Service detected from landing URL (fbi, marriage, embassy, etc.)

    Returns:
        Tuple of (order_type, order_id, order_object) or None
    """
    from ..models import (
        FbiApostilleOrder,
        MarriageOrder,
        EmbassyLegalizationOrder,
        TranslationOrder,
        ApostilleOrder,
        I9VerificationOrder,
        QuoteRequest,
    )

    if not phone and not email:
        return None

    # Normalize phone
    normalized_phone = _phone_digits(phone) if phone else None

    # List of order models to check
    order_models = [
        ('fbi', FbiApostilleOrder),
        ('marriage', MarriageOrder),
        ('embassy', EmbassyLegalizationOrder),
        ('translation', TranslationOrder),
        ('apostille', ApostilleOrder),
        ('i9', I9VerificationOrder),
        ('quote', QuoteRequest),
    ]

    # If service detected, only check that specific order type
    if service_type:
        order_models = [(order_type, model) for order_type, model in order_models if order_type == service_type]
        logger.info(f"🔍 Searching for orders in '{service_type}' pipeline only")

    for order_type, model in order_models:
        query = Q()

        if normalized_phone:
            query |= Q(phone__icontains=normalized_phone)

        if email:
            query |= Q(email__iexact=email)

        if query:
            orders = model.objects.filter(query)
            if order_type == 'fbi':
                orders = orders.filter(is_paid=True)
            order = orders.order_by('-created_at').first()
            if order:
                logger.info(f"✅ Found matching {order_type} order: {order.id}")
                return (order_type, order.id, order)

    return None


# =============================================================================
# WHATCONVERTS WEBHOOK DATA PARSING
# =============================================================================
#
# WhatConverts documents lead_analysis as an object of strings ({"Lead Summary": "...",
# "Sentiment Detection": "...", "Intent Detection": "...", ...}) and every other field as a
# plain string or number. Production does not always keep to it: lead_analysis has come as a
# list (WhatConverts encodes an empty object as []), and fields can be null. Each of those used
# to raise here, the webhook answered 500 and the call never reached Zoho. The helpers below
# accept any JSON value and never raise; for documented payloads the result is the same.

INT_FIELD_MAX = 2 ** 31 - 1  # IntegerField on Postgres

# lead_analysis label -> (model field, rank): the documented label (rank 0) wins over an alias.
_ANALYSIS_LABELS = {
    'lead summary': ('lead_summary', 0),
    'summary': ('lead_summary', 1),
    'sentiment detection': ('sentiment', 0),
    'sentiment': ('sentiment', 1),
    'intent detection': ('intent', 0),
    'intent': ('intent', 1),
}
# Keys of one lead_analysis item written as {"name": "Lead Summary", "value": "..."}.
_ANALYSIS_NAME_KEYS = ('name', 'key', 'label', 'title', 'type', 'category', 'field')
_ANALYSIS_VALUE_KEYS = ('value', 'result', 'text', 'content', 'answer', 'data', 'output')

# Payload keys read as text (only used to name unexpected types in the warning).
_TEXT_KEYS = (
    'contact_name', 'contact_email_address', 'email_address', 'contact_email',
    'contact_phone_number', 'phone_number', 'contact_phone', 'contact_company_name',
    'play_recording', 'recording', 'lead_status', 'landing_url', 'lead_url',
    'lead_source', 'lead_medium', 'lead_campaign', 'lead_keyword', 'gclid',
    'city', 'state', 'zip', 'country',
    'device_type', 'device_make', 'operating_system', 'browser', 'spotted_keywords',
)

# date_created is ISO 8601 UTC by the docs; these fallbacks are read as UTC too.
_DATE_FORMATS = (
    '%Y-%m-%d %H:%M:%S %Z',
    '%m/%d/%Y %H:%M:%S',
    '%m/%d/%Y %H:%M',
    '%m/%d/%Y %I:%M:%S %p',
    '%m/%d/%Y %I:%M %p',
    '%Y-%m-%d',
    '%m/%d/%Y',
)


def safe_text(value: Any) -> str:
    """Any JSON value as text: '' for None, list items joined with ', ', no NUL (Postgres refuses it)."""
    if value is None:
        return ''
    if isinstance(value, str):
        text = value
    elif isinstance(value, (list, tuple)):
        text = ', '.join(part for part in (safe_text(item) for item in value) if part)
    elif isinstance(value, dict):
        text = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text = str(value)
    return text.replace('\x00', '')


def safe_int(value: Any) -> Optional[int]:
    """An int that fits an IntegerField, or None: 50, 50.0, '50', '50.5' -> 50; '', 'n/a', [], True -> None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, str):
            try:
                number = int(value)
            except ValueError:
                number = int(float(value))
        elif isinstance(value, (int, float)):
            number = int(value)
        else:
            return None
    except (ValueError, OverflowError):
        return None
    return number if -INT_FIELD_MAX - 1 <= number <= INT_FIELD_MAX else None


def _parse_call_duration(data: Dict) -> Optional[int]:
    """Extract call duration in seconds from WhatConverts webhook data.
    WC sends: call_duration_seconds=52, call_duration="52 seconds"
    """
    # Prefer numeric seconds field
    seconds = safe_int(data.get('call_duration_seconds'))
    if seconds is not None:
        return seconds

    # Fallback: parse human-readable "X minutes and Y seconds"
    duration_str = data.get('call_duration', '')
    if duration_str and isinstance(duration_str, str):
        total = 0
        m = re.search(r'(\d{1,9})\s*minute', duration_str)
        s = re.search(r'(\d{1,9})\s*second', duration_str)
        if m:
            total += int(m.group(1)) * 60
        if s:
            total += int(s.group(1))
        return safe_int(total) if total > 0 else None

    return None


def _parse_created_at(value: Any) -> Optional[datetime]:
    """date_created as an aware datetime, or None when it is missing or unreadable."""
    if value is None or isinstance(value, bool) or value == '':
        return None
    moment = None
    if isinstance(value, (int, float)) or (
        isinstance(value, str) and re.fullmatch(r'\s*\d{9,13}(\.\d+)?\s*', value)
    ):
        # Unix time, in seconds or milliseconds
        try:
            seconds = float(value)
            moment = datetime.fromtimestamp(seconds / 1000 if seconds > 1e11 else seconds, tz=dt_timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        try:
            moment = parse_datetime(text)
        except ValueError:  # well formed but impossible, e.g. 2026-02-30
            moment = None
        for fmt in _DATE_FORMATS:
            if moment is not None:
                break
            try:
                moment = datetime.strptime(text, fmt)
            except ValueError:
                continue
    if moment is not None and timezone.is_naive(moment):
        moment = timezone.make_aware(moment, dt_timezone.utc)
    return moment


def _analysis_key(label: Any) -> str:
    return re.sub(r'[\s_-]+', ' ', safe_text(label)).strip().casefold()


def _json_container(text: str) -> Any:
    """The object or list a string holds as JSON, else None."""
    stripped = text.strip()
    if not stripped or stripped[0] not in '[{':
        return None
    try:
        decoded = json.loads(stripped)
    except (ValueError, RecursionError):
        return None
    return decoded if isinstance(decoded, (dict, list)) else None


def _analysis_pairs(value: Any, depth: int = 0) -> List[Tuple[Any, Any]]:
    """(label, value) pairs of lead_analysis in any shape: an object; a list of {"name": ..., "value": ...}
    or single-key objects; ["Label", "text"] pairs; "Label: text" strings; any of these as a JSON string."""
    if depth > 4 or value is None:
        return []
    if isinstance(value, dict):
        name = next((value[key] for key in _ANALYSIS_NAME_KEYS if isinstance(value.get(key), str)), None)
        has_value = any(key in value for key in _ANALYSIS_VALUE_KEYS)
        if name is not None and has_value and _analysis_key(name) in _ANALYSIS_LABELS:
            return [(name, value)]
        return list(value.items())
    if isinstance(value, (list, tuple)):
        if len(value) == 2 and isinstance(value[0], str) and _analysis_key(value[0]) in _ANALYSIS_LABELS:
            return [(value[0], value[1])]
        pairs = []
        for item in value:
            pairs.extend(_analysis_pairs(item, depth + 1))
        return pairs
    if isinstance(value, str):
        decoded = _json_container(value)
        if decoded is not None:
            return _analysis_pairs(decoded, depth + 1)
        pairs = []
        for line in value.splitlines():
            label, colon, text = line.partition(':')
            if colon and _analysis_key(label) in _ANALYSIS_LABELS:
                pairs.append((label, text.strip()))
        return pairs
    return []


def _analysis_text(value: Any) -> str:
    """The text of one lead_analysis entry; for {"name": ..., "value": ...} it is the value."""
    if isinstance(value, dict):
        key = next((key for key in _ANALYSIS_VALUE_KEYS if key in value), None)
        if key is not None:
            return safe_text(value[key])
    return safe_text(value)


def parse_lead_analysis(value: Any) -> Dict[str, str]:
    """lead_summary, sentiment and intent from lead_analysis in whatever shape it came; '' when absent."""
    found = {'lead_summary': '', 'sentiment': '', 'intent': ''}
    ranks = {}
    for label, item in _analysis_pairs(value):
        target = _ANALYSIS_LABELS.get(_analysis_key(label))
        if target is None:
            continue
        field, rank = target
        text = _analysis_text(item)
        if text.strip() and rank < ranks.get(field, len(_ANALYSIS_LABELS)):
            found[field], ranks[field] = text, rank
    return found


def _lead_id(data: Any) -> str:
    return safe_text(data.get('lead_id')) if isinstance(data, dict) else ''


def _contact_fields(data: Dict) -> Dict:
    return {
        'contact_name': safe_text(data.get('contact_name')),
        'contact_email': safe_text(
            data.get('contact_email_address') or data.get('email_address') or data.get('contact_email')
        ),
        'contact_phone': safe_text(
            data.get('contact_phone_number') or data.get('phone_number') or data.get('contact_phone')
        ),
        'contact_company': safe_text(data.get('contact_company_name')),
    }


def _unexpected_types(data: Dict, lead_score: Optional[int], created_at: Optional[datetime]) -> List[str]:
    """'field=type' for each value that is not of its documented type (names only: no PII in logs)."""
    odd = [f'{key}={type(data[key]).__name__}' for key in _TEXT_KEYS
           if data.get(key) is not None and not isinstance(data[key], str)]
    analysis = data.get('lead_analysis')
    if analysis is not None and not isinstance(analysis, dict):
        odd.append(f'lead_analysis={type(analysis).__name__}')
    if lead_score is None and data.get('lead_score') not in (None, ''):
        odd.append(f"lead_score={type(data['lead_score']).__name__}")
    if created_at is None and data.get('date_created'):
        odd.append(f"date_created={type(data['date_created']).__name__}")
    return odd


def _parse_payload(data: Dict, lead_id: str) -> Dict:
    lead_score = safe_int(data.get('lead_score'))
    created_at = _parse_created_at(data.get('date_created'))
    odd = _unexpected_types(data, lead_score, created_at)
    if odd:
        logger.warning('WhatConverts lead %s: normalized unexpected values: %s', lead_id, ', '.join(odd))

    # Extract AI analysis
    analysis = parse_lead_analysis(data.get('lead_analysis'))

    # Detect service from Lead URL (more accurate than landing page)
    landing_url = safe_text(data.get('landing_url'))
    lead_url = safe_text(data.get('lead_url'))
    detected_service, zoho_module = detect_service_from_url(lead_url or landing_url)

    return {
        # Identifiers
        'whatconverts_lead_id': lead_id,

        # Contact info
        **_contact_fields(data),

        # Call details
        'call_duration': _parse_call_duration(data),
        'call_recording_url': safe_text(data.get('play_recording') or data.get('recording')) or None,
        'lead_score': lead_score,
        'lead_status': safe_text(data.get('lead_status')),

        # Service detection
        'detected_service': detected_service or '',
        'landing_url': landing_url,
        'lead_url': lead_url,

        # Attribution
        'source': safe_text(data.get('lead_source')),
        'medium': safe_text(data.get('lead_medium')),
        'campaign': safe_text(data.get('lead_campaign')),
        'keyword': safe_text(data.get('lead_keyword')),
        'gclid': safe_text(data.get('gclid')),

        # Location
        'city': safe_text(data.get('city')),
        'state': safe_text(data.get('state')),
        'zip_code': safe_text(data.get('zip')),
        'country': safe_text(data.get('country')),

        # Device
        'device_type': safe_text(data.get('device_type')),
        'device_make': safe_text(data.get('device_make')),
        'operating_system': safe_text(data.get('operating_system')),
        'browser': safe_text(data.get('browser')),

        # AI Analysis
        **analysis,
        'spotted_keywords': safe_text(data.get('spotted_keywords')),

        # Raw data
        'raw_webhook_data': data,

        # Sync
        'zoho_module': zoho_module or '',

        # Timestamps
        'whatconverts_created_at': created_at,
    }


def _minimal_payload(data: Any, lead_id: str) -> Dict:
    """Only the contact fields: enough to save the call and send it to Zoho when the full parse fails."""
    return {
        'whatconverts_lead_id': lead_id,
        **_contact_fields(data if isinstance(data, dict) else {}),
        'detected_service': '',
        'landing_url': '',
        'zoho_module': '',
        'raw_webhook_data': data,
    }


def _fit_to_model(parsed: Dict, lead_id: str) -> Dict:
    """Cut text longer than its column: Postgres refuses it, and the call would be lost."""
    from ..models import PhoneCallLead

    for name, value in parsed.items():
        max_length = getattr(PhoneCallLead._meta.get_field(name), 'max_length', None)
        if isinstance(value, str) and max_length and len(value) > max_length:
            parsed[name] = value[:max_length]
            logger.warning(
                'WhatConverts lead %s: %s cut from %d to %d characters', lead_id, name, len(value), max_length
            )
    return parsed


def _where(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    return f'{frames[-1].name}:{frames[-1].lineno}' if frames else '?'


def parse_whatconverts_webhook(data: Dict) -> Dict:
    """
    Parse and normalize WhatConverts webhook data.

    Never raises: a value of an unexpected type is normalized (logged by field name with the lead id,
    no PII), and if the parse fails anyway the call still comes back with its contact fields, so it is
    saved and synced. raw_webhook_data is the payload exactly as received.

    Args:
        data: Raw webhook payload from WhatConverts

    Returns:
        Dictionary with normalized phone lead data
    """
    lead_id = _lead_id(data)
    try:
        parsed = _parse_payload(data, lead_id)
    except Exception as exc:
        logger.warning(
            'WhatConverts lead %s: parse failed (%s at %s), saving the contact fields only',
            lead_id, type(exc).__name__, _where(exc),
        )
        parsed = _minimal_payload(data, lead_id)
    return _fit_to_model(parsed, lead_id)


# =============================================================================
# MAIN PROCESSING FUNCTION
# =============================================================================

def process_whatconverts_phone_lead(webhook_data: Dict) -> Optional['PhoneCallLead']:
    """
    Main function to process WhatConverts phone call webhook.

    1. Parse webhook data
    2. Check for existing web form orders FIRST (90% probability: clarification call)
    3. If order exists: Skip phone lead creation, add note to order
    4. If no order: Check for duplicate phone leads
    5. Create or update PhoneCallLead

    Args:
        webhook_data: Raw webhook payload from WhatConverts

    Returns:
        PhoneCallLead instance or None (None if matching order exists)
    """
    from ..models import PhoneCallLead

    # Parse webhook data
    parsed = parse_whatconverts_webhook(webhook_data)

    logger.info("=" * 80)
    logger.info(f"📞 Processing WhatConverts Phone Lead: {parsed['whatconverts_lead_id']}")
    logger.info(f"   Contact: {parsed['contact_name']} | {parsed['contact_phone']}")
    logger.info(f"   Service: {parsed['detected_service'] or 'Unknown'}")
    logger.info(f"   Landing: {parsed['landing_url']}")
    logger.info("=" * 80)

    # CRITICAL: Check for existing web form order FIRST
    # 90% probability: call is clarification about existing order
    # If customer wants new service, they'll fill out form (not just call)
    match = find_matching_order(
        phone=parsed['contact_phone'],
        email=parsed['contact_email'],
        service_type=parsed['detected_service']  # Only match within same service pipeline
    )

    if match:
        order_type, order_id, order_obj = match
        logger.info("=" * 80)
        logger.info(f"⏭️ SKIPPING PHONE LEAD CREATION")
        logger.info(f"   Found existing {order_type} order #{order_id}")
        logger.info(f"   Contact: {parsed['contact_name']} | {parsed['contact_phone']}")
        logger.info(f"   90% probability: Clarification call about existing order")
        logger.info(f"   If customer wants NEW service, they'll fill out a form")
        logger.info("=" * 80)

        # Optionally: Add note to order about the call
        # This could be implemented in future if needed:
        # add_call_note_to_order(order_obj, parsed)

        return None  # Don't create phone lead

    # No matching order found - proceed with phone lead creation
    logger.info("✓ No existing order found, proceeding with phone lead creation")

    # Check if this lead already exists in WhatConverts
    existing_lead = PhoneCallLead.objects.filter(
        whatconverts_lead_id=parsed['whatconverts_lead_id']
    ).first()

    if existing_lead:
        logger.info(f"🔄 Updating existing phone lead {existing_lead.id}")
        preserve_fields = {
            'zoho_lead_id',
            'zoho_attribution_id',
            'zoho_synced',
            'zoho_module',
        }
        for key, value in parsed.items():
            if key in preserve_fields and getattr(existing_lead, key, None):
                continue
            setattr(existing_lead, key, value)
        existing_lead.save()
        phone_lead = existing_lead
    else:
        # Check for duplicate by phone/email within same service
        duplicate = find_duplicate_phone_lead(
            phone=parsed['contact_phone'],
            email=parsed['contact_email'],
            service_type=parsed['detected_service']  # CRITICAL: Only same service
        )

        if duplicate:
            logger.info(f"⚠️ Found duplicate phone lead by contact info: {duplicate.id}")
            # Preserve existing Zoho sync data if already synced
            preserve_fields = {'zoho_lead_id', 'zoho_attribution_id', 'zoho_synced', 'zoho_module'}
            if not parsed['detected_service']:
                parsed['detected_service'] = duplicate.detected_service     # a call from a general page
            for key, value in parsed.items():
                if key in preserve_fields and getattr(duplicate, key, None):
                    continue  # Don't overwrite existing Zoho IDs
                setattr(duplicate, key, value)
            duplicate.save()
            phone_lead = duplicate
        else:
            # Create new phone lead
            phone_lead = PhoneCallLead.objects.create(**parsed)
            logger.info(f"✅ Created new phone lead: {phone_lead.id}")

    return phone_lead


# =============================================================================
# ATTRIBUTION DATA BUILDING FOR ZOHO
# =============================================================================

def build_attribution_from_phone_lead(phone_lead: 'PhoneCallLead') -> Dict:
    """
    Build attribution data dictionary for Zoho Lead Attribution Records.

    Args:
        phone_lead: PhoneCallLead instance

    Returns:
        Dictionary ready for Zoho Attribution payload
    """
    attribution = {
        'source': phone_lead.source,
        'medium': phone_lead.medium or 'phone',
        'campaign': phone_lead.campaign,
        'landing_page': phone_lead.landing_url,
        'lead_url': phone_lead.lead_url,
        'device_type': phone_lead.device_type,
        'browser': phone_lead.browser,
        'city': phone_lead.city,
        'state': phone_lead.state,
        'country': phone_lead.country,
        'gclid': phone_lead.gclid,
        'lead_type': 'phone',  # Always 'phone' for WhatConverts
        'call_duration': phone_lead.call_duration,
        'call_recording_url': phone_lead.call_recording_url,
        'first_visit_at': phone_lead.whatconverts_created_at.isoformat() if phone_lead.whatconverts_created_at else None,
    }

    # Remove None values
    attribution = {k: v for k, v in attribution.items() if v is not None}

    return attribution

"""Who gets the "Order Received" (`created`) tracking email.

Zoho's "Create TID" rules fire for every new record in Deals, Apostille, Embassy, Translation and Triple Seal, in
any stage. A phone call, a quote lead or a manager's lead therefore gets a TID too, and used to get "Order Received"
for an order it never placed. Now:

- a record created in a lead stage (Phone Call Received, ... LEADS FROM GET QUOTE PIPELINE, Initial Contact, the
  follow-up emails, FBI - Federal Apostille Requests, FROM APOSTILLE REQUEST, Useless, Lost, no stage) gets its TID
  and no email; the email follows if the record later reaches its first order stage (`held_email_due`);
- a second record for the same client and service within 7 days gets no second email (`earlier_created_email`);
- when the stage cannot be read, the email goes as before.
"""

import logging
from datetime import timedelta

from django.utils import timezone

from .models import Track

logger = logging.getLogger(__name__)

CREATED_EMAIL_DEDUP_WINDOW = timedelta(days=7)
CREATED_EMAIL_MARKERS = ('created_email_at', 'created_email_queued_at')
HELD_MARKER = 'created_email_held_stage'
NO_STAGE = '-None-'

# The status picklist of each module with a Create-TID rule (Zoho field metadata, 18.12.2026).
STAGE_FIELDS = {
    'Deals': 'Stage',
    'Apostille_Services': 'Status',
    'Embassy_Legalization': 'Status',
    'Translation_Services': 'Translation_Status',
    'Triple_Seal_Apostilles': 'Stage',
}

# Lowercase fragments of lead stages: a client in one of these has not ordered anything yet.
LEAD_STAGE_FRAGMENTS = (
    'phone call',                        # Phone Call Received, Apostille Requests ( FROM PHONE CALLS), ...
    'leads from get quote pipeline',     # APOSTILE / EMBASSY / TRANSLATION / FBI LEADS FROM GET QUOTE PIPELINE
    'initial contact',
    'follow up',                         # Call Follow Up, Email 4 Follow Up, Final Follow Up Call and LOST the lead
    'useless leads',
    'lost',                              # Client Lost, LOST (Silent or Not Proceeding with Us)
    'warm (',
    'fbi - federal apostille requests',
    'from apostille request',            # the Deal made by FEDERAL APOSTILLE from an Apostille lead
)
LEAD_STAGE_PREFIXES = ('email ', 'send email')   # Email 1 DAY 1 AUTOMATED - BY CRM, Send Email 1 (quote) IF No response


def is_lead_stage(stage: str | None) -> bool:
    """True for a lead stage or no stage at all; False for an order stage."""
    text = ' '.join(str(stage or '').split()).lower()
    if not text or text == NO_STAGE.lower():
        return True
    return text.startswith(LEAD_STAGE_PREFIXES) or any(fragment in text for fragment in LEAD_STAGE_FRAGMENTS)


def record_stage(zoho_module: str, record_id: str) -> str | None:
    """The record's stage as Zoho has it now ('' when empty), or None when it cannot be read.

    `zoho_module` is the API name. Raises on a Zoho error, so the caller can retry.
    """
    field = STAGE_FIELDS.get(zoho_module)
    if not field or not record_id:
        return None
    from .zoho_sync import get_record_by_id
    record = get_record_by_id(zoho_module, record_id, fields=[field])
    if record is None:
        return None
    return str(record.get(field) or '')


def earlier_created_email(track: Track) -> Track | None:
    """Another Track of the same client (email) and service, made in the last 7 days, that already sent or queued
    its "Order Received" email; None when there is none or the track has no email."""
    email = str((track.data or {}).get('email') or '').strip()
    if not email or not track.service:
        return None
    since = timezone.now() - CREATED_EMAIL_DEDUP_WINDOW
    others = (Track.objects.filter(service=track.service, created_at__gte=since, data__email__iexact=email)
              .exclude(pk=track.pk).order_by('created_at'))
    return next((other for other in others if any((other.data or {}).get(k) for k in CREATED_EMAIL_MARKERS)), None)


def mark(track: Track, **values) -> None:
    """Merge `values` into the Track's data from a fresh read, so a concurrent write is not lost."""
    data = Track.objects.filter(pk=track.pk).values_list('data', flat=True).first() or {}
    track.data = {**data, **values}
    track.save(update_fields=['data'])


def held_email_due(data: dict, crm_stage_name: str | None, first_stage_code: str | None) -> bool:
    """A held "Order Received" is due when a stage update moves the lead into an order stage that is still the
    first tracking stage (Order Received, Client placed the request), and no created email went out yet."""
    return bool(data.get(HELD_MARKER) and crm_stage_name and not is_lead_stage(crm_stage_name)
                and first_stage_code and data.get('current_stage') == first_stage_code
                and not any(data.get(k) for k in CREATED_EMAIL_MARKERS))

# orders/services/phone_lead_matcher.py
"""
Phone lead matching and updating logic.
Used when web form is submitted after phone call to update existing lead.
"""

import logging
from datetime import timedelta
from typing import Optional, Dict, Any
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)


def find_phone_lead_for_order(phone: str, service_type: str) -> Optional['PhoneCallLead']:
    """
    Find matching PhoneCallLead by phone number and service type.

    Only searches within the same pipeline (service type).

    Args:
        phone: Phone number from web form
        service_type: Service type (fbi, marriage, embassy, etc.)

    Returns:
        PhoneCallLead instance or None
    """
    from ..models import PhoneCallLead

    if not phone:
        return None

    # Normalize phone (remove spaces, dashes, parentheses)
    normalized_phone = ''.join(c for c in phone if c.isdigit())

    if not normalized_phone or len(normalized_phone) < 10:
        logger.warning(f"Phone number too short after normalization: {phone}")
        return None

    # Get last 10 digits for matching
    phone_last_10 = normalized_phone[-10:]

    logger.info(f"🔍 Searching for phone lead: phone={phone_last_10}, service={service_type}")

    # A phone call can only be consumed once, and only while it is recent
    # enough to plausibly belong to this form submission.
    query = (
        Q(contact_phone__icontains=phone_last_10)
        & Q(matched_with_form=False)
        & Q(created_at__gte=timezone.now() - timedelta(days=14))
    )

    # Filter by service if provided
    if service_type:
        from .whatconverts import calls_of_service

        query &= calls_of_service(service_type)

    # Get most recent matching lead
    phone_lead = PhoneCallLead.objects.filter(query).order_by('-created_at').first()

    if phone_lead:
        logger.info(f"✅ Found matching phone lead: {phone_lead.id} (created {phone_lead.created_at})")
        return phone_lead

    logger.info(f"❌ No matching phone lead found")
    return None


def _last_digits(phone: str | None) -> str:
    digits = ''.join(c for c in phone or '' if c.isdigit())
    return digits[-10:] if len(digits) >= 10 else ''


def find_apostille_call_of_fbi_order(order, taken_only: bool = False) -> Optional['PhoneCallLead']:
    """The FBI call of this paid FBI order's client that is still an apostille lead: matched to this order when the
    form was sent, made between the form and its payment, or matched to an earlier FBI form the client never paid.
    `taken_only`: only a call this order has already taken."""
    from ..models import FbiApostilleOrder, PhoneCallLead

    calls = PhoneCallLead.objects.filter(detected_service='fbi', zoho_module='Apostille_Services').order_by('-created_at')
    taken = calls.filter(matched_with_form=True, matched_order_type='fbi', matched_order_id=order.id).first()
    if taken is not None or taken_only:
        return taken
    phone = _last_digits(order.phone)
    if not phone:
        return None
    for call in calls.filter(created_at__gte=order.created_at - timedelta(days=14)):
        if _last_digits(call.contact_phone) != phone:       # clients type it with brackets, spaces and dashes
            continue
        if not call.matched_with_form or (call.matched_order_type == 'fbi' and (
                call.matched_order_id == order.id
                or not FbiApostilleOrder.objects.filter(pk=call.matched_order_id, is_paid=True).exists())):
            return call
    return None


def update_phone_lead_with_form_data(
    phone_lead: 'PhoneCallLead',
    order_data: Dict[str, Any],
    order_type: str,
    order_id: int
) -> bool:
    """
    Update existing PhoneCallLead with data from web form submission.

    Preserves WhatConverts attribution data (source, medium, campaign, etc.)
    Updates contact info and marks as matched with form.

    Args:
        phone_lead: PhoneCallLead instance to update
        order_data: Dictionary with form data (name, email, address, etc.)
        order_type: Type of order (fbi, marriage, etc.)
        order_id: Order ID

    Returns:
        True if updated successfully
    """
    try:
        with transaction.atomic():
            locked_lead = (
                phone_lead.__class__.objects.select_for_update().get(
                    pk=phone_lead.pk,
                )
            )
            if locked_lead.matched_with_form:
                logger.info(
                    'Phone lead %s was already matched while waiting for lock',
                    phone_lead.id,
                )
                return False

            locked_lead.contact_name = order_data.get('name', '')
            locked_lead.contact_email = order_data.get('email', '')
            # The same number (that is how the call was found), but as typed: the call's own format is the one the
            # client's next call is compared with.
            if _last_digits(locked_lead.contact_phone) != _last_digits(order_data.get('phone')):
                locked_lead.contact_phone = order_data.get('phone', '')
            locked_lead.city = order_data.get('city', '') or locked_lead.city
            locked_lead.state = order_data.get('state', '') or locked_lead.state
            locked_lead.country = (
                order_data.get('country', '') or locked_lead.country
            )
            locked_lead.matched_with_form = True
            locked_lead.matched_order_type = order_type
            locked_lead.matched_order_id = order_id
            locked_lead.save(
                update_fields=[
                    'contact_name',
                    'contact_email',
                    'contact_phone',
                    'city',
                    'state',
                    'country',
                    'matched_with_form',
                    'matched_order_type',
                    'matched_order_id',
                    'updated_at',
                ]
            )

        phone_lead.refresh_from_db()
        logger.info("=" * 80)
        logger.info(f"🔄 Updating phone lead {phone_lead.id} with form data")
        logger.info(f"   Order: {order_type} #{order_id}")
        logger.info("=" * 80)

        logger.info(f"✅ Phone lead {phone_lead.id} updated with form data")
        logger.info("=" * 80)

        return True

    except Exception as e:
        logger.error(f"❌ Error updating phone lead {phone_lead.id}: {e}", exc_info=True)
        return False


def update_zoho_lead_stage(phone_lead: 'PhoneCallLead', new_stage: str = 'Order Received') -> bool:
    """
    Update Zoho lead stage when form is submitted after phone call.

    Args:
        phone_lead: PhoneCallLead instance
        new_stage: New stage name (default: "Order Received")

    Returns:
        True if successful
    """
    from ..zoho_client import ZohoCRMClient

    if not phone_lead.zoho_lead_id:
        logger.warning(f"Phone lead {phone_lead.id} doesn't have Zoho lead ID")
        return False

    if not phone_lead.zoho_module:
        logger.warning(f"Phone lead {phone_lead.id} doesn't have Zoho module")
        return False

    try:
        client = ZohoCRMClient()

        # Stage field name depends on module
        stage_field = _get_stage_field(phone_lead.zoho_module)
        update_payload = {
            stage_field: new_stage
        }

        logger.info(f"📤 Updating Zoho lead {phone_lead.zoho_lead_id} in {phone_lead.zoho_module}")
        logger.info(f"   {stage_field}: {new_stage}")

        response = client.update_record(
            phone_lead.zoho_module,
            phone_lead.zoho_lead_id,
            update_payload
        )

        if response and response.get('data'):
            logger.info(f"✅ Updated Zoho lead stage to '{new_stage}'")
            return True

        logger.error(f"❌ Failed to update Zoho lead stage: {response}")
        return False

    except Exception as e:
        logger.error(f"❌ Error updating Zoho lead stage: {e}", exc_info=True)
        return False


def _get_stage_field(zoho_module: str) -> str:
    """Return the correct stage/status field name for a Zoho module."""
    stage_field_map = {
        'Deals': 'Stage',
        'Embassy_Legalization': 'Status',
        'Apostille_Services': 'Status',
        'Translation_Services': 'Translation_Status',
        'Triple_Seal_Apostilles': 'Stage',
        'I_9_Verification': 'Stage',
        'Notary_Services': 'Notary_Stages',
        'FINGERPRINT_SERVICES': 'Fingerprint_Stage',
        'Get_A_Quote_Leads': 'GET_A_QUOTE_LEADS',
    }
    return stage_field_map.get(zoho_module, 'Stage')


def _get_form_stage(zoho_module: str) -> str:
    """Return the correct 'order received' stage value per module (from zoho_sync.py)."""
    form_stage_map = {
        'Deals': 'Order Received',
        'Embassy_Legalization': 'Order Received',
        'Apostille_Services': 'Client placed the request',
        'Translation_Services': 'Client Placed Request',
        'Triple_Seal_Apostilles': 'Order Received',
        'I_9_Verification': 'Order Received',
        'Notary_Services': 'Order Received',
        'Get_A_Quote_Leads': 'Order Received',
    }
    return form_stage_map.get(zoho_module, 'Order Received')


def update_zoho_lead_with_order_data(
    phone_lead: 'PhoneCallLead',
    order_data: Dict[str, Any],
    new_stage: str = None
) -> bool:
    """
    Update Zoho lead with form data. Optionally update stage.

    This updates:
    - Client Name (from form)
    - Email (from form)
    - Location (from form)
    - Stage ONLY if new_stage is provided (None = don't touch stage)

    Args:
        phone_lead: PhoneCallLead instance
        order_data: Dictionary with form data
        new_stage: New stage name, or None to leave stage untouched

    Returns:
        True if successful
    """
    from ..zoho_client import ZohoCRMClient

    if not phone_lead.zoho_lead_id:
        logger.warning(f"Phone lead {phone_lead.id} doesn't have Zoho lead ID")
        return False

    if not phone_lead.zoho_module:
        logger.warning(f"Phone lead {phone_lead.id} doesn't have Zoho module")
        return False

    try:
        client = ZohoCRMClient()
        zoho_module = phone_lead.zoho_module

        update_payload = {}

        # Only update stage if explicitly requested
        if new_stage is not None:
            stage_field = _get_stage_field(zoho_module)
            update_payload[stage_field] = new_stage

        # Name/Email field names depend on module — form data always overwrites
        name = order_data.get('name', '')
        if zoho_module == 'Deals':
            update_payload['Name1'] = name
        elif zoho_module == 'Translation_Services':
            update_payload['Client_Name1'] = name
        elif zoho_module not in ('FINGERPRINT_SERVICES', 'Notary_Services'):    # a Contacts lookup there
            update_payload['Client_Name'] = name

        email = order_data.get('email', '')
        if zoho_module == 'Deals':
            update_payload['Email_1'] = email
        elif zoho_module in ('Triple_Seal_Apostilles', 'I_9_Verification', 'Get_A_Quote_Leads', 'Notary_Services'):
            update_payload['Client_Email'] = email
        else:
            update_payload['Email'] = email

        # Location — form data overwrites if provided
        if order_data.get('city'):
            update_payload['City'] = order_data['city']
        if order_data.get('state'):
            update_payload['State'] = order_data['state']
        if order_data.get('country'):
            update_payload['Country'] = order_data['country']

        logger.info(f"📤 Updating Zoho lead {phone_lead.zoho_lead_id} in {zoho_module}")
        logger.info(f"   Update payload: {update_payload}")

        response = client.update_record(
            phone_lead.zoho_module,
            phone_lead.zoho_lead_id,
            update_payload
        )

        if response and response.get('data'):
            logger.info(f"✅ Updated Zoho lead with form data and stage '{new_stage}'")
            return True

        logger.error(f"❌ Failed to update Zoho lead: {response}")
        return False

    except Exception as e:
        logger.error(f"❌ Error updating Zoho lead: {e}", exc_info=True)
        return False


def process_order_with_phone_lead_check(
    order_instance: Any,
    order_type: str,
    order_data: Dict[str, Any]
) -> Optional['PhoneCallLead']:
    """
    Main function to check for phone lead and update if found.

    Call this after creating an order from web form.

    Args:
        order_instance: Order model instance (FbiApostilleOrder, MarriageOrder, etc.)
        order_type: Service type (fbi, marriage, embassy, etc.)
        order_data: Dictionary with form data

    Returns:
        PhoneCallLead if found and updated, None otherwise
    """
    phone = order_data.get('phone')

    if not phone:
        logger.info("⏭️ No phone number in order, skipping phone lead check")
        return None

    # Find matching phone lead
    phone_lead = find_phone_lead_for_order(phone, order_type)

    if not phone_lead:
        logger.info("⏭️ No matching phone lead found")
        return None

    # Update phone lead with form data
    updated = update_phone_lead_with_form_data(
        phone_lead,
        order_data,
        order_type,
        order_instance.id
    )

    if not updated:
        logger.warning("⚠️ Failed to update phone lead with form data")
        return None

    # NOTE: We do NOT set order.zoho_synced = True here.
    # That flag should only be True after data actually reaches Zoho.
    # Instead, Celery task checks for matched phone lead to decide CREATE vs UPDATE.
    # zoho_synced will be set to True by Celery after successful Zoho operation.

    # Check current stage in Zoho before updating
    # Only advance from "Phone Call Received" → "Order Received"
    # If manager already moved it further — don't roll back
    if phone_lead.zoho_lead_id and phone_lead.zoho_module:
        from ..zoho_sync import get_record_by_id
        from .whatconverts import is_in_order_pipeline

        stage_field = _get_stage_field(phone_lead.zoho_module)
        record = get_record_by_id(phone_lead.zoho_module, phone_lead.zoho_lead_id, [stage_field])
        current_stage = record.get(stage_field) if record else None

        if not is_in_order_pipeline(phone_lead, order_type):
            # An FBI order gets its own record in Deals once it is paid; until then the call is still a lead.
            if update_zoho_lead_with_order_data(phone_lead, order_data, new_stage=None):
                logger.info(f"⏭️ Phone lead is in {phone_lead.zoho_module}, stage untouched, contact data updated")
        elif current_stage == 'Phone Call Received':
            target_stage = _get_form_stage(phone_lead.zoho_module)
            zoho_updated = update_zoho_lead_with_order_data(phone_lead, order_data, new_stage=target_stage)
            if zoho_updated:
                logger.info(f"✅ Moved phone lead from 'Phone Call Received' → '{target_stage}'")
            else:
                logger.warning(f"⚠️ Failed to update Zoho lead stage")
        else:
            zoho_updated = update_zoho_lead_with_order_data(phone_lead, order_data, new_stage=None)
            logger.info(f"⏭️ Phone lead already at '{current_stage}', stage untouched, contact data updated")
    else:
        logger.info(f"⏭️ Phone lead not synced to Zoho yet, skipping Zoho update")

    return phone_lead

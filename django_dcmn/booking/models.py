"""Appointments made from Zoho or Gmail in Square.

Square is the source of truth of time, person and status; the row keeps what Square does not know (the Zoho
record, the kind, the texts of the client) and what is still to be told to people and to Zoho. Allowed values are in
help_text, as in `billing`.
"""

import uuid
from datetime import datetime, timedelta

from django.conf import settings
from django.db import models
from django.db.models import Q

ACTIVE = ('ACCEPTED', 'PENDING')   # Square statuses of an appointment that will happen
IN_FLIGHT = ('sending', 'unknown')


def new_ref() -> str:
    return f'APT-{uuid.uuid4().hex[:8].upper()}'


class Appointment(models.Model):
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    ref = models.CharField(max_length=16, unique=True, default=new_ref, editable=False, help_text='APT-0B5C6A8E')
    environment = models.CharField(max_length=12, help_text='fake|sandbox|production')
    source = models.CharField(max_length=8, default='panel', help_text='panel|square (made by hand, put on a record)')
    stage = models.CharField(max_length=8, default='sending', help_text='sending|unknown|booked|failed')
    account = models.ForeignKey('billing.OrderAccount', on_delete=models.PROTECT, related_name='appointments',
                                help_text='the Zoho record')
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name='+', help_text='the login that made it')
    made_by = models.CharField(max_length=150, blank=True, help_text='its name, for the notes')

    # The client
    client_name = models.CharField(max_length=300, blank=True)
    client_email = models.CharField(max_length=254, blank=True)
    client_phone = models.CharField(max_length=20, blank=True)
    square_customer_id = models.CharField(max_length=191, blank=True)

    # What was agreed
    kind = models.CharField(max_length=8, help_text='office|mobile|online|phone (made in Square only)')
    service_id = models.CharField(max_length=64)
    service_name = models.CharField(max_length=255, blank=True)
    team_id = models.CharField(max_length=64)
    team_name = models.CharField(max_length=150, blank=True)
    location_id = models.CharField(max_length=64)
    timezone = models.CharField(max_length=64, default='America/New_York')
    place = models.CharField(max_length=500, blank=True, help_text='address of the office or of the client')
    square_place = models.CharField(max_length=500, blank=True, help_text='mobile: the address Square had last')
    link = models.CharField(max_length=500, blank=True, help_text='of an online meeting')
    start_at = models.DateTimeField()
    minutes = models.PositiveSmallIntegerField()
    client_note = models.TextField(blank=True, help_text='instructions, in the email and in Square')
    staff_note = models.TextField(blank=True, help_text='internal: Square and Zoho only')

    # Square
    square_booking_id = models.CharField(max_length=64, blank=True)
    square_version = models.IntegerField(null=True, blank=True)
    square_status = models.CharField(max_length=24, blank=True, help_text='blank until booked; GONE = not found')
    last_synced_at = models.DateTimeField(null=True, blank=True)

    # The create call: one key and one body for every try
    nonce = models.CharField(max_length=32, unique=True, null=True, blank=True)
    body = models.JSONField(default=dict, blank=True)
    accepted = models.CharField(max_length=8, blank=True, help_text='busy|closed: what the manager agreed to')
    attempts = models.PositiveSmallIntegerField(default=0)
    next_try_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=60, blank=True)

    # A move or a cancel whose answer is not known yet
    change_op = models.CharField(max_length=8, blank=True, help_text='move|cancel')
    change = models.JSONField(default=dict, blank=True)
    change_at = models.DateTimeField(null=True, blank=True)

    tell_client = models.BooleanField(default=True, help_text='the client gets our emails')
    client_behind = models.BooleanField(default=False, help_text='changed in Square, and we did not email the client')
    sequence = models.PositiveSmallIntegerField(default=0, help_text='of the calendar event')
    cancel_reason = models.CharField(max_length=200, blank=True)
    purged_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Appointment'
        ordering = ['-start_at']
        constraints = [
            models.UniqueConstraint(fields=['environment', 'square_booking_id'], condition=~Q(square_booking_id=''),
                                    name='booking_unique_square_booking'),
            models.CheckConstraint(condition=Q(minutes__gte=1, minutes__lte=1440), name='booking_minutes'),
        ]
        indexes = [models.Index(fields=['team_id', 'start_at'], name='booking_team_day'),
                   models.Index(fields=['stage', 'start_at'], name='booking_stage_start')]

    def __str__(self):
        return f'{self.ref} {self.stage}'

    @property
    def end_at(self) -> datetime:
        return self.start_at + timedelta(minutes=self.minutes)

    @property
    def active(self) -> bool:
        return self.stage in IN_FLIGHT or (self.stage == 'booked' and self.square_status in ACTIVE)


class Notice(models.Model):
    """The outbox: an email to the client or to the person who comes, or a Note on the Zoho record."""

    appointment = models.ForeignKey(Appointment, on_delete=models.CASCADE, related_name='notices')
    audience = models.CharField(max_length=6, help_text='client|staff|note')
    event = models.CharField(max_length=8, help_text='booked|moved|canceled|changed|attached|failed|lost')
    sequence = models.PositiveSmallIntegerField(default=0)
    team_id = models.CharField(max_length=64, blank=True, help_text='staff only')
    facts = models.JSONField(default=dict, blank=True, help_text='the appointment as it was at this event')
    state = models.CharField(max_length=8, default='pending', help_text='pending|sending|sent|failed|skipped')
    attempts = models.PositiveSmallIntegerField(default=0)
    next_try_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=60, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Appointment notice'
        ordering = ['pk']
        indexes = [models.Index(fields=['state', 'next_try_at'], name='booking_notice_due')]

    def __str__(self):
        return f'{self.audience} {self.event} {self.state}'


class RecordSync(models.Model):
    """Whether the Square_Appointment* fields of a Zoho record are up to date."""

    account = models.OneToOneField('billing.OrderAccount', on_delete=models.CASCADE, related_name='booking_sync')
    state = models.CharField(max_length=8, default='dirty', db_index=True, help_text='dirty|retry|clean|blocked|off')
    attempts = models.PositiveSmallIntegerField(default=0)
    next_try_at = models.DateTimeField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    written_hash = models.CharField(max_length=64, blank=True)
    error_code = models.CharField(max_length=60, blank=True)
    written_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Appointment Zoho state'

    def __str__(self):
        return f'{self.account_id} {self.state}'

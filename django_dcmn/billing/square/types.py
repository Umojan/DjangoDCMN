"""Square objects and errors (DESIGN §11.2).

`parse` reads only what the app uses. Money is integer cents; a missing amount is 0, a missing text is ''.
"""

import re
from dataclasses import dataclass, field


class SquareError(Exception):
    """`detail` of Square is never kept: it may hold client data."""

    def __init__(self, code: str = '', *, op: str = '', http_status: int | None = None, category: str = '',
                 field: str = '', retry_after: float | None = None):
        super().__init__(code)
        self.op = op
        self.http_status = http_status
        self.code = code
        self.category = category
        self.field = field
        self.retry_after = retry_after


class SquareTransient(SquareError):
    """Nothing is known to have happened."""


class SquareUnknown(SquareTransient):
    """Sent, no answer."""


class SquarePermanent(SquareError):
    pass


class SquareConflict(SquarePermanent):
    """409, VERSION_MISMATCH."""


class SquareAuth(SquarePermanent):
    pass


class SquareCircuitOpen(SquareTransient):
    pass


class WriteBlocked(SquareError):
    """The client does not make this call; `code` is why: purpose · not_configured · mode · fake_not_allowed."""


class BodyChanged(Exception):
    """Another body for an idempotency key that was already used (DESIGN §3.3). Nothing is sent."""


def _text(data: dict, name: str) -> str:
    return str(data.get(name) or '')


def _cents(data: dict, name: str) -> int:
    return int((data.get(name) or {}).get('amount') or 0)


def address_line(data) -> str:
    """'1629 K St NW, Suite 300, Washington, DC 20006'"""
    data = data if isinstance(data, dict) else {}
    region = ' '.join(filter(None, (_text(data, 'administrative_district_level_1'), _text(data, 'postal_code'))))
    parts = (_text(data, 'address_line_1'), _text(data, 'address_line_2'), _text(data, 'locality'), region)
    return ', '.join(part.strip() for part in parts if part.strip())


@dataclass(frozen=True)
class Location:
    id: str
    name: str
    status: str
    timezone: str
    currency: str
    country: str
    capabilities: tuple[str, ...]
    address: str = ''

    @classmethod
    def parse(cls, data: dict) -> 'Location':
        return cls(id=_text(data, 'id'), name=_text(data, 'name'), status=_text(data, 'status'),
                   timezone=_text(data, 'timezone'), currency=_text(data, 'currency'),
                   country=_text(data, 'country'), capabilities=tuple(data.get('capabilities') or ()),
                   address=address_line(data.get('address')))


@dataclass(frozen=True)
class SquareCustomer:
    id: str
    given_name: str
    family_name: str
    company_name: str
    email: str
    phone: str
    reference_id: str
    version: int
    created_at: str

    @classmethod
    def parse(cls, data: dict) -> 'SquareCustomer':
        return cls(id=_text(data, 'id'), given_name=_text(data, 'given_name'),
                   family_name=_text(data, 'family_name'), company_name=_text(data, 'company_name'),
                   email=_text(data, 'email_address'), phone=_text(data, 'phone_number'),
                   reference_id=_text(data, 'reference_id'), version=int(data.get('version') or 0),
                   created_at=_text(data, 'created_at'))


@dataclass(frozen=True)
class SquareLine:
    uid: str
    name: str
    quantity: str
    unit_cents: int
    discount_cents: int
    total_cents: int

    @classmethod
    def parse(cls, data: dict) -> 'SquareLine':
        return cls(uid=_text(data, 'uid'), name=_text(data, 'name'), quantity=_text(data, 'quantity'),
                   unit_cents=_cents(data, 'base_price_money'), discount_cents=_cents(data, 'total_discount_money'),
                   total_cents=_cents(data, 'total_money'))


@dataclass(frozen=True)
class SquareOrder:
    id: str
    state: str
    version: int
    customer_id: str
    location_id: str
    total_cents: int
    lines: tuple[SquareLine, ...]
    metadata: dict
    payment_ids: tuple[str, ...]
    source_order_ids: tuple[str, ...]

    @classmethod
    def parse(cls, data: dict) -> 'SquareOrder':
        # A tender id is the payment id; some tenders carry the payment id in a field of its own.
        payments = (_text(tender, 'payment_id') or _text(tender, 'id') for tender in data.get('tenders') or ())
        sources = (_text(item, 'source_order_id') for item in data.get('returns') or ())
        return cls(id=_text(data, 'id'), state=_text(data, 'state'), version=int(data.get('version') or 0),
                   customer_id=_text(data, 'customer_id'), location_id=_text(data, 'location_id'),
                   total_cents=_cents(data, 'total_money'),
                   lines=tuple(SquareLine.parse(line) for line in data.get('line_items') or ()),
                   metadata=dict(data.get('metadata') or {}),
                   payment_ids=tuple(dict.fromkeys(filter(None, payments))),
                   source_order_ids=tuple(dict.fromkeys(filter(None, sources))))


@dataclass(frozen=True)
class SquareRequest:
    uid: str
    type: str
    due_date: str
    computed_cents: int
    completed_cents: int

    @classmethod
    def parse(cls, data: dict) -> 'SquareRequest':
        return cls(uid=_text(data, 'uid'), type=_text(data, 'request_type'), due_date=_text(data, 'due_date'),
                   computed_cents=_cents(data, 'computed_amount_money'),
                   completed_cents=_cents(data, 'total_completed_amount_money'))


@dataclass(frozen=True)
class SquareInvoice:
    id: str
    version: int
    status: str
    order_id: str
    location_id: str
    customer_id: str
    recipient_email: str
    recipient_phone: str
    recipient_name: str
    title: str
    number: str
    delivery_method: str
    methods: dict
    requests: tuple[SquareRequest, ...]
    public_url: str
    timezone: str
    created_at: str
    updated_at: str

    @classmethod
    def parse(cls, data: dict) -> 'SquareInvoice':
        recipient = data.get('primary_recipient') or {}
        name = ' '.join(filter(None, (_text(recipient, 'given_name'), _text(recipient, 'family_name'))))
        return cls(id=_text(data, 'id'), version=int(data.get('version') or 0), status=_text(data, 'status'),
                   order_id=_text(data, 'order_id'), location_id=_text(data, 'location_id'),
                   customer_id=_text(recipient, 'customer_id'), recipient_email=_text(recipient, 'email_address'),
                   recipient_phone=_text(recipient, 'phone_number'),
                   recipient_name=name or _text(recipient, 'company_name'), title=_text(data, 'title'),
                   number=_text(data, 'invoice_number'), delivery_method=_text(data, 'delivery_method'),
                   methods=dict(data.get('accepted_payment_methods') or {}),
                   requests=tuple(SquareRequest.parse(item) for item in data.get('payment_requests') or ()),
                   public_url=_text(data, 'public_url'), timezone=_text(data, 'timezone'),
                   created_at=_text(data, 'created_at'), updated_at=_text(data, 'updated_at'))


@dataclass(frozen=True)
class SquarePayment:
    id: str
    order_id: str
    status: str
    amount_cents: int
    total_cents: int
    refunded_cents: int
    refund_ids: tuple[str, ...]

    @classmethod
    def parse(cls, data: dict) -> 'SquarePayment':
        return cls(id=_text(data, 'id'), order_id=_text(data, 'order_id'), status=_text(data, 'status'),
                   amount_cents=_cents(data, 'amount_money'), total_cents=_cents(data, 'total_money'),
                   refunded_cents=_cents(data, 'refunded_money'), refund_ids=tuple(data.get('refund_ids') or ()))


@dataclass(frozen=True)
class SquareRefund:
    id: str
    payment_id: str
    order_id: str
    status: str
    amount_cents: int

    @classmethod
    def parse(cls, data: dict) -> 'SquareRefund':
        """`order_id` is the return order, not the order of the invoice (DESIGN N9)."""
        return cls(id=_text(data, 'id'), payment_id=_text(data, 'payment_id'), order_id=_text(data, 'order_id'),
                   status=_text(data, 'status'), amount_cents=_cents(data, 'amount_money'))


# --- Appointments (app `booking`) -------------------------------------------------------------------


@dataclass(frozen=True)
class SquareService:
    """One bookable variation of a service. `location_ids` empty: every office."""

    id: str
    version: int
    name: str
    minutes: int
    bookable: bool
    team_ids: tuple[str, ...]
    location_ids: tuple[str, ...]
    absent_ids: tuple[str, ...] = ()

    @classmethod
    def parse_item(cls, item: dict) -> list['SquareService']:
        data = item.get('item_data') or {}
        variations = [entry for entry in data.get('variations') or () if not entry.get('is_deleted')]
        services = []
        for entry in variations:
            details = entry.get('item_variation_data') or {}
            label = _text(details, 'name')
            name = _text(data, 'name').strip()
            if len(variations) > 1 and label and label != 'Regular':
                name = f'{name}, {label}'
            everywhere = item.get('present_at_all_locations', True)
            services.append(cls(
                id=_text(entry, 'id'), version=int(entry.get('version') or 0), name=name,
                minutes=int(details.get('service_duration') or 0) // 60000,
                # The Bookings API refuses a service with a no-show fee: it is booked in the Square app only.
                bookable=details.get('available_for_booking') is True and not _cents(details, 'no_show_fee'),
                team_ids=tuple(details.get('team_member_ids') or ()),
                location_ids=() if everywhere else tuple(item.get('present_at_location_ids') or ('-',)),
                absent_ids=(*(item.get('absent_at_location_ids') or ()), *(entry.get('absent_at_location_ids') or ()))))
        return services


@dataclass(frozen=True)
class TeamProfile:
    id: str
    name: str
    bookable: bool

    @classmethod
    def parse(cls, data: dict) -> 'TeamProfile':
        return cls(id=_text(data, 'team_member_id'), name=_text(data, 'display_name'),
                   bookable=data.get('is_bookable') is True)


@dataclass(frozen=True)
class TeamMember:
    id: str
    name: str
    email: str
    active: bool

    @classmethod
    def parse(cls, data: dict) -> 'TeamMember':
        return cls(id=_text(data, 'id'), email=_text(data, 'email_address'), active=_text(data, 'status') == 'ACTIVE',
                   name=' '.join(filter(None, (_text(data, 'given_name'), _text(data, 'family_name')))))


@dataclass(frozen=True)
class BookingSegment:
    service_id: str
    service_version: int
    team_id: str
    minutes: int

    @classmethod
    def parse(cls, data: dict) -> 'BookingSegment':
        return cls(service_id=_text(data, 'service_variation_id'),
                   service_version=int(data.get('service_variation_version') or 0),
                   team_id=_text(data, 'team_member_id'), minutes=int(data.get('duration_minutes') or 0))


@dataclass(frozen=True)
class Availability:
    """`team_id` is free at `start_at` for this service."""

    start_at: str
    team_id: str
    minutes: int

    @classmethod
    def parse(cls, data: dict) -> 'Availability':
        segment = BookingSegment.parse((data.get('appointment_segments') or [{}])[0])
        return cls(start_at=_text(data, 'start_at'), team_id=segment.team_id, minutes=segment.minutes)


OUR_REF = re.compile(r'\bAPT-[0-9A-F]{8}\b')


@dataclass(frozen=True)
class SquareBooking:
    id: str
    version: int
    status: str
    start_at: str
    location_id: str
    customer_id: str
    location_type: str
    address: str
    segments: tuple[BookingSegment, ...]
    created_at: str
    updated_at: str
    ref: str = ''   # our number, at the end of the seller note
    address_fields: dict = field(default_factory=dict, repr=False, compare=False)   # as Square sent it
    customer_note: str = field(default='', repr=False, compare=False)

    @classmethod
    def parse(cls, data: dict) -> 'SquareBooking':
        refs = OUR_REF.findall(_text(data, 'seller_note'))
        return cls(id=_text(data, 'id'), version=int(data.get('version') or 0), status=_text(data, 'status'),
                   start_at=_text(data, 'start_at'), location_id=_text(data, 'location_id'),
                   customer_id=_text(data, 'customer_id'), location_type=_text(data, 'location_type'),
                   address=address_line(data.get('address')),
                   segments=tuple(BookingSegment.parse(item) for item in data.get('appointment_segments') or ()),
                   created_at=_text(data, 'created_at'), updated_at=_text(data, 'updated_at'),
                   ref=refs[-1] if refs else '', address_fields=dict(data.get('address') or {}),
                   customer_note=_text(data, 'customer_note'))

    @property
    def minutes(self) -> int:
        return sum(segment.minutes for segment in self.segments)

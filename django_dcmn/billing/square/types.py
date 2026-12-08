"""Square objects and errors (DESIGN §11.2).

`parse` reads only what the app uses. Money is integer cents; a missing amount is 0, a missing text is ''.
"""

from dataclasses import dataclass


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


@dataclass(frozen=True)
class Location:
    id: str
    name: str
    status: str
    timezone: str
    currency: str
    country: str
    capabilities: tuple[str, ...]

    @classmethod
    def parse(cls, data: dict) -> 'Location':
        return cls(id=_text(data, 'id'), name=_text(data, 'name'), status=_text(data, 'status'),
                   timezone=_text(data, 'timezone'), currency=_text(data, 'currency'),
                   country=_text(data, 'country'), capabilities=tuple(data.get('capabilities') or ()))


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

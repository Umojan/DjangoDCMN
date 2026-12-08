"""Types shared by the billing packages (DESIGN §11.2). Names and fields are fixed."""

from dataclasses import dataclass
from datetime import date
from typing import Literal, NotRequired, TypedDict

Actor = TypedDict('Actor', {
    'kind': Literal['staff', 'gmail', 'system', 'admin'], 'staff_user_id': NotRequired[int],
    'login': NotRequired[str], 'gmail_actor_id': NotRequired[str],
})
Role = Literal['agent', 'manager', 'owner']


@dataclass(frozen=True)
class RecipientInput:
    """Raw form values."""

    name: str
    email: str
    phone: str


@dataclass(frozen=True)
class Recipient:
    name: str
    email: str
    phone_e164: str
    phone_raw: str
    email_hash: str
    phone_hash: str
    problems: tuple[str, ...]   # 'no_recipient', 'bad_phone', 'bad_email'


@dataclass(frozen=True)
class CustomerChoice:
    customer_id: str
    add_email: bool = False
    add_phone: bool = False
    checked: bool = False


@dataclass(frozen=True)
class PaymentInput:
    plan: Literal['full', 'deposit']
    due_full: date | None
    due_deposit: date | None
    due_balance: date | None
    title: str
    location_id: str
    discount_code: str = ''
    discount_cents: int | None = None
    discount_note: str = ''


@dataclass(frozen=True)
class ExtraConfirm:
    ticked: bool
    reason: str


# --- Scan: JSON-able, lives in the cache ----------------------------------------------------------


@dataclass(frozen=True)
class ProfileView:
    customer_id: str
    name: str
    email: str
    phone: str
    created: str
    open_count: int
    match: tuple[str, ...]
    also_other_contact: bool
    proof: bool   # may become a permanent link


@dataclass(frozen=True)
class InvoiceRow:
    public_id: str
    ref: str
    number: str
    title: str
    date: str
    total_cents: int
    paid_cents: int
    balance_cents: int
    due: str
    status: str
    square_status: str
    hand_made: bool
    line_names: tuple[str, ...]
    recipient: str
    url: str
    money_class: Literal['open', 'paid', 'closed']
    relation: Literal['this', 'loose', 'other']
    needs_decision: bool


@dataclass(frozen=True)
class ScanView:
    scan_id: str
    state: Literal['running', 'done', 'failed', 'not_configured']
    code: str
    age_s: int
    profiles: tuple[ProfileView, ...]
    phone_overflow: bool
    this: tuple[InvoiceRow, ...]
    loose: tuple[InvoiceRow, ...]
    other: tuple[InvoiceRow, ...]
    needs_extra: bool
    extra_reasons: tuple[str, ...]
    fingerprint: str

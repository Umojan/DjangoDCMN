"""Errors shared by the billing packages (DESIGN §11.2). Square errors are in billing/square/types.py."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import Invoice


class ConfirmRefused(Exception):
    """The panel may not go on; `code` is one of §1.9."""

    def __init__(self, code: str, data: dict | None = None):
        super().__init__(code)
        self.code = code
        self.data = data or {}


class Returned(Exception):
    """The send job gives the invoice back as a draft; `code` is a return_code of §2.4."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class WaitAgain(Exception):
    """A step must be tried later, nothing failed."""

    def __init__(self, seconds: int):
        super().__init__(seconds)
        self.seconds = seconds


class CancelChanged(Exception):
    """The cancel is not done; ask again. `cause`: changed (it is not what the manager saw) · unknown (no answer) ·
    auth · down (Square took no request) · refused."""

    def __init__(self, invoice: 'Invoice', cause: str = 'changed'):
        super().__init__(invoice.ref)
        self.invoice = invoice
        self.cause = cause

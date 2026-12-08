"""Row locks across records (DESIGN §2.1 BillingLock)."""

from collections.abc import Iterable

from django.db import connection, transaction

from .models import BillingLock, OrderAccount


def keys_for(accounts: Iterable[OrderAccount], *, contact_id: str = '', email_hash: str = '',
             phone_hash: str = '') -> list[str]:
    """`acc:` of each account, `zc:` of the recipient and of each account, `em:` and `ph:` of the recipient."""
    keys = set()
    for account in accounts:
        keys.add(f'acc:{account.module}:{account.record_id}')
        if account.zoho_contact_id:
            keys.add(f'zc:{account.zoho_contact_id}')
    keys |= {f'{prefix}:{value}' for prefix, value in
             (('zc', contact_id), ('em', email_hash), ('ph', phone_hash)) if value}
    return sorted(keys)


def hold(keys: Iterable[str]) -> None:   # inside atomic()
    """Locks the keys until the end of the transaction, in one order for everybody (no deadlock)."""
    if not connection.in_atomic_block:
        raise transaction.TransactionManagementError('locks.hold() needs a transaction')
    ordered = sorted(set(keys))
    BillingLock.objects.bulk_create([BillingLock(key=key) for key in ordered], ignore_conflicts=True)
    list(BillingLock.objects.select_for_update().filter(key__in=ordered).order_by('key'))

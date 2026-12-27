"""Every Zoho call of billing (DESIGN §5.6): a thin door to `crm.zoho`, or the demo records (§9.6)."""

from typing import Protocol

from django.conf import settings

from crm import zoho

from . import flags

CONTACTS_MODULE = 'Contacts'
FIRST_NAME_MAX = 40   # lengths of the live Contacts fields
LAST_NAME_MAX = 80


class ZohoPort(Protocol):
    def get(self, module, record_id, *, fields=None, timeout=zoho.DEFAULT_TIMEOUT) -> dict | None: ...

    def search(self, module, criteria, *, fields=None, per_page=10, timeout=zoho.DEFAULT_TIMEOUT) -> list[dict]: ...

    def update(self, module, record_id, fields, *, trigger=()) -> None: ...

    def add_note(self, module, record_id, title, content) -> str: ...

    def list_notes(self, module, record_id) -> list[dict]: ...

    def create_contact(self, *, first_name: str, last_name: str, email: str, phone: str = '') -> tuple[str, bool]: ...


class CrmPort:
    """The real Zoho. Errors are those of `crm.zoho` (ZohoTransient, ZohoPermanent)."""

    def get(self, module, record_id, *, fields=None, timeout=zoho.DEFAULT_TIMEOUT) -> dict | None:
        return zoho.get(module, record_id, fields=fields, timeout=timeout)

    def search(self, module, criteria, *, fields=None, per_page=10, timeout=zoho.DEFAULT_TIMEOUT) -> list[dict]:
        return zoho.search(module, criteria, fields=fields, per_page=per_page, timeout=timeout)

    def update(self, module, record_id, fields, *, trigger=()) -> None:
        assert not trigger, 'billing never fires a Zoho workflow'
        zoho.update(module, record_id, fields, trigger=[])

    def add_note(self, module, record_id, title, content) -> str:
        return zoho.add_note(module, record_id, title, content)

    def list_notes(self, module, record_id) -> list[dict]:
        return zoho.list_notes(module, record_id)

    def create_contact(self, *, first_name: str, last_name: str, email: str, phone: str = '') -> tuple[str, bool]:
        """(contact id, created). The caller searched first; an existing Contact is never changed (N12)."""
        record = {'Last_Name': last_name[:LAST_NAME_MAX], 'Email': email}
        if first_name:
            record['First_Name'] = first_name[:FIRST_NAME_MAX]
        if phone:
            record['Phone'] = phone
        try:
            body = zoho.zoho_call('POST', CONTACTS_MODULE, json={'data': [record], 'trigger': []})
            return zoho.result_id(body, 'POST', CONTACTS_MODULE), True
        except zoho.ZohoPermanent as exc:
            if exc.code != 'DUPLICATE_DATA' or exc.field not in ('', 'Email'):
                raise
            duplicate_id = exc.duplicate_id
        if duplicate_id:
            return duplicate_id, False
        rows = self.search(CONTACTS_MODULE, f'(Email:equals:{zoho.criteria_value(email)})')
        for row in rows:   # equals can return similar addresses
            if str(row.get('Email') or '').casefold() == email.casefold():
                return str(row['id']), False
        raise zoho.ZohoTransient('POST Contacts: DUPLICATE_DATA, contact not searchable yet', code='DUPLICATE_DATA')


def demo_mode() -> bool:
    """Both constants of the staging settings (§9.6); settings.py has neither."""
    return (getattr(settings, 'BILLING_DEMO_CRM', False) is True
            and getattr(settings, 'SQUARE_FAKE_ALLOWED', False) is True and flags.environment() == 'fake')


def get_port() -> ZohoPort:
    if demo_mode():
        from .demo import DemoCrm

        return DemoCrm()
    return CrmPort()

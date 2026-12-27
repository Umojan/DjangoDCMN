"""Demo Zoho for the fake staging (DESIGN §9.6): ten ZZ TEST records and one Contact, kept in the cache.

Used only with both fake constants (`zoho_port.demo_mode`). Nothing here reaches Zoho.
"""

import copy
import re

from django.core.cache import cache
from django.utils import timezone

from crm import zoho
from crm.schema import GuardResult
from crm.schema_spec import APPOINTMENT_FIELDS, SQUARE_CONTACT_FIELDS
from quotes.models import GAQL_MODULE

from .zoho_port import CONTACTS_MODULE

CACHE_KEY = 'billing:demo:crm'
CONTACT_ID = '6686316000000900001'
QUOTE_ID = '6686316000000900002'
NAME, EMAIL, PHONE = 'ZZ TEST Jane Doe', 'zz.test@example.com', '(202) 555-0100'   # the email INVOICES_TEST_EMAILS allows
CRITERION = re.compile(r'\((\w+):equals:((?:\\.|[^\\)])*)\)')


def _records() -> dict[str, dict[str, dict]]:
    lookup = {'id': CONTACT_ID, 'name': NAME}
    quote = {'id': QUOTE_ID, 'name': 'Q-000001'}
    apostille = {'Client_Name': NAME, 'Client_Email': EMAIL, 'Phone_Number': PHONE, 'Client_Contact': lookup,
                 'Document_Type': 'Birth certificate', 'Country_of_Use': 'Spain'}
    rows = {
        CONTACTS_MODULE: [{'id': CONTACT_ID, 'Full_Name': NAME, 'Email': EMAIL, 'Phone': PHONE}],
        GAQL_MODULE: [{'id': QUOTE_ID, 'Name': 'ZZ TEST quote', 'Quote_Reference': 'Q-000001', 'Client_Name': NAME,
                       'Client_Email': EMAIL, 'Client_Phone': PHONE, 'Name_of_Client': lookup,
                       'Services_Requested': ['Apostille', 'Translation']}],
        'Apostille_Services': [
            {'Name': 'ZZ TEST apostille', **apostille, 'Number_of_copies': '2', 'Quote_Request': quote},
            {'Name': 'ZZ TEST apostille 2', **apostille, 'Number_of_copies': '1', 'Payment_Status': 'Fully Paid'}],
        'Deals': [{'Deal_Name': 'ZZ TEST FBI', 'Name1': NAME, 'Email_1': EMAIL, 'Phone': PHONE,
                   'Client_Contact': lookup, 'Country_of_Use': 'Brazil'}],
        'Embassy_Legalization': [{'Name': 'ZZ TEST embassy', 'Client_Name': NAME, 'Email': EMAIL, 'Phone': PHONE,
                                  'Client_Contact': lookup, 'Country_of_Legalization': 'UAE'}],
        'Translation_Services': [{'Name': 'ZZ TEST translation', 'Client_Name1': NAME, 'Email': EMAIL, 'Phone': PHONE,
                                  'Client_Name': lookup, 'Languages': 'Spanish to English', 'Pages': 3,
                                  'Quote_Request': quote}],
        'FINGERPRINT_SERVICES': [{'Name': 'ZZ TEST fingerprints', 'Client_Name': lookup, 'Email': EMAIL,
                                  'Phone': PHONE, 'Number_of_Cards': 2}],
        'Notary_Services': [{'Name': 'ZZ TEST notary', 'Client_Name': lookup, 'Client_Email': EMAIL,
                             'Client_Phone_Number': PHONE, 'Number_of_Documents': '1'}],
        'I_9_Verification': [{'Name': 'ZZ TEST I-9', 'Client_Name': NAME, 'Client_Phone': PHONE,
                              'Client_Contact': lookup}],   # no email, as on phone leads
        'Triple_Seal_Apostilles': [{'Name': 'ZZ TEST triple seal', 'Client_Name': NAME, 'Client_Email': EMAIL,
                                    'Client_Phone': PHONE, 'Client_Contact': lookup, 'Number_of_Copies': 1}],
    }
    number = int(QUOTE_ID)
    store: dict[str, dict[str, dict]] = {}
    for module, records in rows.items():
        store[module] = {}
        for record in records:
            if 'id' not in record:
                number += 1
                record = {'id': str(number), **record}
            store[module][record['id']] = record
    return store


class DemoCrm:
    """`ZohoPort` over the demo records."""

    def _load(self) -> dict:
        return cache.get(CACHE_KEY) or {'records': _records(), 'notes': {}}

    def _save(self, store: dict) -> None:
        cache.set(CACHE_KEY, store, None)

    def reset(self) -> None:
        cache.delete(CACHE_KEY)

    def all_records(self) -> list[tuple[str, dict]]:
        """(module, record) for the demo page."""
        return [(module, record) for module, records in self._load()['records'].items() for record in records.values()]

    def get(self, module, record_id, *, fields=None, timeout=None) -> dict | None:
        return copy.deepcopy(self._load()['records'].get(module, {}).get(str(record_id)))

    def search(self, module, criteria, *, fields=None, per_page=10, timeout=None) -> list[dict]:
        terms = [(name, re.sub(r'\\(.)', r'\1', value).casefold()) for name, value in CRITERION.findall(criteria)]
        return [copy.deepcopy(record) for record in self._load()['records'].get(module, {}).values()
                if any(str(record.get(name) or '').casefold() == value for name, value in terms)][:per_page]

    def update(self, module, record_id, fields, *, trigger=()) -> None:
        store = self._load()
        record = store['records'].get(module, {}).get(str(record_id))
        if record is None:
            raise zoho.ZohoPermanent('demo record not found', code='INVALID_DATA', field='id', http_status=404)
        record.update(fields)
        self._save(store)

    def add_note(self, module, record_id, title, content) -> str:
        store = self._load()
        notes = store['notes'].setdefault(f'{module}:{record_id}', [])
        note_id = f'{len(notes) + 1}'
        notes.append({'id': note_id, 'Note_Title': title, 'Note_Content': content,
                      'Created_Time': timezone.now().isoformat()})
        self._save(store)
        return note_id

    def list_notes(self, module, record_id) -> list[dict]:
        return list(self._load()['notes'].get(f'{module}:{record_id}', []))

    def create_contact(self, *, first_name: str, last_name: str, email: str, phone: str = '') -> tuple[str, bool]:
        existing = self.search(CONTACTS_MODULE, f'(Email:equals:{zoho.criteria_value(email)})')
        if existing:
            return existing[0]['id'], False
        store = self._load()
        contact_id = str(max(int(record['id']) for records in store['records'].values()
                             for record in records.values()) + 1)
        store['records'][CONTACTS_MODULE][contact_id] = {
            'id': contact_id, 'First_Name': first_name, 'Last_Name': last_name, 'Email': email,
            'Full_Name': f'{first_name} {last_name}'.strip(), 'Phone': phone}
        self._save(store)
        return contact_id, True


def guard(module: str, payload: dict, blocking) -> GuardResult:
    """`crm.schema.guard` against the spec instead of live metadata: there is no Zoho to read it from."""
    specs = {spec.api_name: spec for spec in (*SQUARE_CONTACT_FIELDS, *APPOINTMENT_FIELDS)
             if module == CONTACTS_MODULE or spec.api_name != 'Square_Customer_ID'}
    result = GuardResult(payload={})
    for name, value in payload.items():
        spec = specs.get(name)
        if spec is None or (spec.values and value is not None and value not in spec.values):
            result.dropped.append((name, str(value)))
        else:
            result.payload[name] = value
    result.blocked = [name for name in blocking if name not in result.payload]
    return result

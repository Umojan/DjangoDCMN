"""The client's ZIP code: the format check, the DC / MD / VA area, and the location text written to Zoho.

Pure functions, no lookups: the area comes from the first three digits of the ZIP (the USPS sectional centers of
the three service areas), which is enough to tell the office whether the client is local.
"""

import re

ZIP_RE = re.compile(r'[0-9]{5}(?:-[0-9]{4})?')   # ASCII digits only; fullmatch
DC_PREFIXES = frozenset({'200', '202', '203', '204', '205', '569'})
MD_PREFIXES = frozenset(str(prefix) for prefix in range(206, 220))
VA_PREFIXES = frozenset({'201', *(str(prefix) for prefix in range(220, 247))})
LOCAL_AREAS = ('DC', 'MD', 'VA')
AREA_LABELS = {'DC': 'DC', 'MD': 'Maryland', 'VA': 'Virginia', 'other': 'outside DC, MD and VA'}


def is_zip(text: str) -> bool:
    """`20001` or `20001-1234`."""
    return isinstance(text, str) and ZIP_RE.fullmatch(text) is not None


def zip_area(zip_code: str | None) -> str:
    """'DC', 'MD', 'VA' or 'other' for a valid ZIP; '' without one."""
    if not zip_code or not is_zip(zip_code):
        return ''
    prefix = zip_code[:3]
    if prefix in DC_PREFIXES:
        return 'DC'
    if prefix in MD_PREFIXES:
        return 'MD'
    if prefix in VA_PREFIXES:
        return 'VA'
    return 'other'


def area_label(zip_code: str | None) -> str:
    """'DC', 'Maryland', 'Virginia', 'outside DC, MD and VA', or '' without a valid ZIP."""
    return AREA_LABELS.get(zip_area(zip_code), '')


def location_text(address: str | None, zip_code: str | None) -> str:
    """`1 Main St, Arlington, VA, 22201`: the address plus `, <zip>` unless it already holds that ZIP;
    `ZIP 22201` for a ZIP alone; '' for neither."""
    address, zip_code = (address or '').strip(), (zip_code or '').strip()
    if address and zip_code and not re.search(rf'(?<![0-9]){re.escape(zip_code)}(?![0-9])', address):
        return f'{address}, {zip_code}'
    if address:
        return address
    return f'ZIP {zip_code}' if zip_code else ''

"""Invoice titles of the client manual (DESIGN §2.8, N7)."""

TITLES: tuple[str, ...] = (
    'Apostille Service', 'Federal Service', 'Embassy Legalization', 'Digital Certified Translation',
    'Certified Translation with Notarization and Wet Signature', 'Notary Service', 'Triple Seal',
    'Fingerprinting Service', 'I-9 Verification', 'International Mailing', 'Overnight Mailing', '2nd Day Mailing',
    'Upgrade Service',
)
_DEFAULTS = {
    'Apostille_Services': 'Apostille Service',
    'Deals': 'Federal Service',
    'Embassy_Legalization': 'Embassy Legalization',
    'Translation_Services': 'Digital Certified Translation',
    'Notary_Services': 'Notary Service',
    'Triple_Seal_Apostilles': 'Triple Seal',
    'FINGERPRINT_SERVICES': 'Fingerprinting Service',
    'I_9_Verification': 'I-9 Verification',
}


def default_title(module: str) -> str:
    """Empty for a quote and a Contact: the manager picks."""
    return _DEFAULTS.get(module, '')

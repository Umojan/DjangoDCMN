"""Webhook signatures (DESIGN §4.1)."""

import base64
import hashlib
import hmac


def sign(key: bytes, url: str, body: bytes) -> str:
    """base64(HMAC-SHA256(key, url + raw body)); `url` is the one saved in Square, character by character."""
    return base64.b64encode(hmac.new(key, url.encode() + body, hashlib.sha256).digest()).decode()


def verify(key: bytes, url: str, body: bytes, presented: str) -> bool:
    if not key or not url or not presented:
        return False
    return hmac.compare_digest(sign(key, url, body).encode(), presented.encode('utf-8', 'surrogateescape'))

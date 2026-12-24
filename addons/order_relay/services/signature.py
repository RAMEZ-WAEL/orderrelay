"""WooCommerce webhook signatures: base64(HMAC-SHA256(secret, raw body))."""
import base64
import hashlib
import hmac


def sign(secret: str, body: bytes) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def is_valid(secret: str, body: bytes, signature: str | None) -> bool:
    """Compare in constant time. An unset secret never validates anything."""
    if not secret or not signature:
        return False
    # Compare bytes: compare_digest() raises on non-ASCII str, and the header is untrusted input.
    return hmac.compare_digest(sign(secret, body).encode(), signature.encode("utf-8", "replace"))

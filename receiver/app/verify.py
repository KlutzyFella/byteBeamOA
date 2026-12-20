"""Pure webhook verification: no I/O, no framework."""
import hashlib
import hmac

SIGNATURE_PREFIX = "sha256="


class VerificationError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def sign(secret: str, timestamp: str, key: str, body: bytes) -> str:
    """X-Fleet-Signature value: sha256=<hex HMAC of "<timestamp>.<idempotency key>." + body>.

    The key is signed so a replayed request cannot claim another event's key."""
    mac = hmac.new(secret.encode(), f"{timestamp}.{key}.".encode() + body, hashlib.sha256)
    return SIGNATURE_PREFIX + mac.hexdigest()


def verify(secret: str, timestamp: str, key: str, signature: str, body: bytes,
           now: float, tolerance_s: int = 300) -> None:
    """Raise VerificationError('bad_signature' | 'stale_timestamp') on failure.

    Signature is checked first, so an attacker cannot learn from the error
    whether a forged timestamp was in range.
    """
    if not hmac.compare_digest(sign(secret, timestamp, key, body), signature):
        raise VerificationError("bad_signature")
    if abs(now - int(timestamp)) > tolerance_s:
        raise VerificationError("stale_timestamp")

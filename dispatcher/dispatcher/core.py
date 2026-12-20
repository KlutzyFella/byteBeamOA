"""Pure functions: signing, backoff, status classification. No I/O."""
import hashlib
import hmac
import random
from typing import Callable, Literal

SIGNATURE_PREFIX = "sha256="

Outcome = Literal["delivered", "retry", "permanent"]


def sign(secret: str, timestamp: str, key: str, body: bytes) -> str:
    """X-Fleet-Signature value: sha256=<hex HMAC of "<timestamp>.<idempotency key>." + body>.

    The key is signed so a replayed request cannot claim another event's key."""
    mac = hmac.new(secret.encode(), f"{timestamp}.{key}.".encode() + body, hashlib.sha256)
    return SIGNATURE_PREFIX + mac.hexdigest()


def backoff(failures: int, base_s: float, cap_s: float,
            rng: Callable[[float, float], float] = random.uniform) -> float:
    """Delay before retry number `failures` (0-based): min(base*2^n, cap) * U(0.5, 1.0)."""
    return min(base_s * 2 ** failures, cap_s) * rng(0.5, 1.0)


def classify(status: int) -> Outcome:
    if 200 <= status < 300:
        return "delivered"
    if status in (408, 429) or status >= 500:
        return "retry"
    return "permanent"

"""The boundary: raw request bytes in, a validated Reading or a Reject out."""
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator

MAX_BODY_BYTES = 64 * 1024
MAX_SEQ = 2**63 - 1  # Postgres bigint
MIN_TEMP_C, MAX_TEMP_C = -100.0, 200.0
_DEVICE_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
_DEVICE_ID_RE = re.compile(_DEVICE_ID_PATTERN)
_DEVICE_ID_SCAN = re.compile(r'"device_id"\s*:\s*"([A-Za-z0-9_-]{1,64})"')

RejectReason = Literal["malformed_json", "missing_battery", "invalid_field", "too_large"]
REJECT_REASONS: tuple[str, ...] = ("malformed_json", "missing_battery", "invalid_field", "too_large")


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)


class Battery(_Strict):
    soc: Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]
    temp_c: Annotated[float, Field(ge=MIN_TEMP_C, le=MAX_TEMP_C, allow_inf_nan=False)]


class Gps(_Strict):
    lat: Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
    lon: Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]


class Reading(_Strict):
    device_id: Annotated[str, Field(pattern=_DEVICE_ID_PATTERN)]
    seq: Annotated[int, Field(ge=0, le=MAX_SEQ)]
    ts: AwareDatetime
    battery: Battery
    gps: Gps | None = None

    @field_validator("ts")
    @classmethod
    def _representable_in_utc(cls, ts: datetime) -> datetime:
        try:
            return ts.astimezone(UTC)
        except OverflowError:
            raise ValueError("ts is outside the range a UTC timestamp can hold") from None


@dataclass(frozen=True)
class Reject:
    reason: RejectReason
    device_id: str | None
    detail: str


def _guess_device_id(raw: bytes, parsed: object) -> str | None:
    if isinstance(parsed, dict):
        candidate = parsed.get("device_id")
        if isinstance(candidate, str) and _DEVICE_ID_RE.match(candidate):
            return candidate
        return None
    match = _DEVICE_ID_SCAN.search(raw[:MAX_BODY_BYTES].decode("utf-8", errors="replace"))
    return match.group(1) if match else None


def parse(raw: bytes) -> Reading | Reject:
    if len(raw) > MAX_BODY_BYTES:
        return Reject("too_large", None, f"body exceeds {MAX_BODY_BYTES} bytes")
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        return Reject("malformed_json", _guess_device_id(raw, None), str(exc)[:200])
    device_id = _guess_device_id(raw, parsed)
    if not isinstance(parsed, dict):
        return Reject("malformed_json", None, "body is not a JSON object")
    if parsed.get("battery") is None:
        return Reject("missing_battery", device_id, "battery is required")
    try:
        return Reading.model_validate_json(raw, strict=True)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        return Reject("invalid_field", device_id, f"{where}: {first['msg']}"[:200])

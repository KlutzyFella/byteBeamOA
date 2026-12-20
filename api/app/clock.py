"""Pure device-clock classification."""
from datetime import datetime, timedelta

MAX_FUTURE_SKEW = timedelta(minutes=5)
MAX_PAST_AGE = timedelta(days=7)


def classify(ts: datetime, received_at: datetime) -> tuple[datetime, bool]:
    """Return (event_ts, clock_ok). An implausible ts is replaced by received_at."""
    if received_at - MAX_PAST_AGE <= ts <= received_at + MAX_FUTURE_SKEW:
        return ts, True
    return received_at, False

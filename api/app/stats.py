"""Thread-safe in-memory counters since process start."""
import threading
from collections import Counter


class Stats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: Counter[str] = Counter()
        self._rejected: Counter[str] = Counter()

    def inc(self, name: str) -> None:
        with self._lock:
            self._counts[name] += 1

    def reject(self, reason: str) -> None:
        with self._lock:
            self._rejected[reason] += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "accepted": self._counts["accepted"],
                "duplicate": self._counts["duplicate"],
                "clock_corrected": self._counts["clock_corrected"],
                "rejected": dict(self._rejected),
            }

    def reset(self) -> None:
        with self._lock:
            self._counts.clear()
            self._rejected.clear()


stats = Stats()

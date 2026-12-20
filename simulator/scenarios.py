"""Pure bus and scenario logic. No network, no clock: callers pass `now`."""
from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
BENGALURU = (12.97, 77.59)


@dataclass(frozen=True)
class Send:
    """One HTTP body to POST. `label` is set for scenario events worth logging."""

    body: str
    label: str | None = None


def iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"


def encode(msg: dict) -> str:
    return json.dumps(msg, separators=(",", ":"))


class Bus:
    """A simulated device. `make` is the only place seq advances."""

    def __init__(self, device_id: str, rng: random.Random, scenario: "Scenario | None" = None,
                 first_seq: int = 1):
        self.device_id = device_id
        self.rng = rng
        self.seq = first_seq - 1
        self.soc = rng.uniform(60, 95)
        self.temp = rng.uniform(35, 40)
        self.lat = BENGALURU[0] + rng.uniform(-0.02, 0.02)
        self.lon = BENGALURU[1] + rng.uniform(-0.02, 0.02)
        self.last_body: str | None = None
        self.scenario = scenario or Normal()

    def walk_temp(self) -> float:
        self.temp = min(45.0, max(30.0, self.temp + self.rng.uniform(-0.4, 0.4)))
        return self.temp

    def jitter(self, center: float) -> float:
        return center + self.rng.uniform(-0.5, 0.5)

    def make(self, temp_c: float, ts: str) -> dict:
        self.seq += 1
        self.soc = max(5.0, self.soc - self.rng.uniform(0.0, 0.01))
        self.lat += self.rng.uniform(-0.0002, 0.0002)
        self.lon += self.rng.uniform(-0.0002, 0.0002)
        return {
            "device_id": self.device_id,
            "seq": self.seq,
            "ts": ts,
            "battery": {"soc": round(self.soc, 1), "temp_c": round(temp_c, 1)},
            "gps": {"lat": round(self.lat, 5), "lon": round(self.lon, 5)},
        }

    def tick(self, k: int, now: datetime) -> list[Send]:
        sends = self.scenario.emit(self, k, now)
        for s in sends:
            if s.label is None:
                self.last_body = s.body
        return sends


class Scenario:
    """Default behaviour: one normal message per tick. Subclasses override `temp`
    for a temperature pattern, or `emit` for extra or reordered sends."""

    def temp(self, bus: Bus, k: int) -> float:
        return bus.walk_temp()

    def emit(self, bus: Bus, k: int, now: datetime) -> list[Send]:
        return [Send(encode(bus.make(self.temp(bus, k), iso(now))))]


Normal = Scenario


class Cycle(Scenario):
    """Fixed temperature pattern followed by `rest` normal readings (~40 C), repeating."""

    def __init__(self, pattern: list[float], rest: int):
        self.pattern, self.rest, self.i = pattern, rest, 0

    def temp(self, bus: Bus, k: int) -> float:
        n = len(self.pattern)
        i, self.i = self.i, (self.i + 1) % (n + self.rest)
        return float(self.pattern[i]) if i < n else bus.jitter(40)


def overheat() -> Scenario:
    return Cycle([54, 56, 57, 58, 56, 52, 53, 49], rest=10)


class Hysteresis(Scenario):
    """57,57,57 opens; ~60 readings in 51..57 keep it open; 45 closes; 20 normal."""

    HOVER = 60
    REST = 20

    def __init__(self):
        self.i = 0

    def temp(self, bus: Bus, k: int) -> float:
        i, self.i = self.i, (self.i + 1) % (3 + self.HOVER + 1 + self.REST)
        if i < 3:
            return 57.0
        if i < 3 + self.HOVER:
            return round(bus.rng.uniform(51, 57), 1)
        if i == 3 + self.HOVER:
            return 45.0
        return bus.jitter(40)


class Glitch(Scenario):
    """Normal ~40 C, with one reading of 60 every 20 s."""

    def temp(self, bus: Bus, k: int) -> float:
        return 60.0 if k % 20 == 19 else bus.jitter(40)


class Duplicate(Scenario):
    """Every 10 s, resend the previous message byte-for-byte."""

    def emit(self, bus: Bus, k: int, now: datetime) -> list[Send]:
        prev = bus.last_body
        sends = super().emit(bus, k, now)
        if k % 10 == 0 and prev is not None:
            seq = json.loads(prev)["seq"]
            sends.append(Send(prev, f"resend seq={seq}"))
        return sends


class OutOfOrder(Scenario):
    """Every 10 s, hold seq n, then next tick send n+1 followed by n."""

    def __init__(self):
        self.held: Send | None = None

    def emit(self, bus: Bus, k: int, now: datetime) -> list[Send]:
        if self.held is None and k % 10 == 0 and k > 0:
            msg = bus.make(self.temp(bus, k), iso(now))
            self.held = Send(encode(msg), f"hold seq={msg['seq']}")
            return []
        sends = super().emit(bus, k, now)
        if self.held is not None:
            held, self.held = self.held, None
            seq = json.loads(held.body)["seq"]
            sends.append(Send(held.body, f"late seq={seq} after seq={seq + 1}"))
        return sends


class BadClock(Scenario):
    """Every 15 s, the message carries a wrong ts. It still uses the real next seq."""

    def __init__(self, ts_for: Callable[[int, datetime], datetime], what: str):
        self.ts_for, self.what = ts_for, what

    def emit(self, bus: Bus, k: int, now: datetime) -> list[Send]:
        if k % 15 != 0 or k == 0:
            return super().emit(bus, k, now)
        msg = bus.make(self.temp(bus, k), iso(self.ts_for(bus.seq + 1, now)))
        return [Send(encode(msg), f"{self.what} seq={msg['seq']}")]


def clock_past() -> Scenario:
    return BadClock(lambda seq, now: EPOCH + timedelta(seconds=seq % 86400), "ts=1970")


def clock_future() -> Scenario:
    return BadClock(lambda seq, now: now + timedelta(days=1), "ts=+1d")


class Malformed(Scenario):
    """Every 10 s, an extra bad send, alternating truncated JSON and no `battery`.
    Neither consumes a seq."""

    def __init__(self):
        self.n = 0

    def emit(self, bus: Bus, k: int, now: datetime) -> list[Send]:
        sends = super().emit(bus, k, now)
        if k % 10 == 0 and k > 0:
            self.n += 1
            good = {
                "device_id": bus.device_id,
                "seq": bus.seq + 1,
                "ts": iso(now),
                "battery": {"soc": 50.0, "temp_c": 40.0},
                "gps": {"lat": 12.97, "lon": 77.59},
            }
            if self.n % 2:
                sends.append(Send(encode(good)[:-15], "malformed truncated json"))
            else:
                good.pop("battery")
                sends.append(Send(encode(good), "malformed missing battery"))
        return sends


SCENARIOS: dict[str, Callable[[], Scenario]] = {
    "bus-002": Duplicate,
    "bus-003": overheat,
    "bus-004": Glitch,
    "bus-005": Hysteresis,
    "bus-006": OutOfOrder,
    "bus-008": clock_past,
    "bus-009": clock_future,
    "bus-010": Malformed,
}


def make_bus(device_id: str, rng: random.Random, first_seq: int = 1) -> Bus:
    factory = SCENARIOS.get(device_id, Normal)
    return Bus(device_id, rng, factory(), first_seq)

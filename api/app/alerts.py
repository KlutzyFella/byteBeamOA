"""Pure overheat alert state machine. No I/O."""
from dataclasses import dataclass

OPEN_ABOVE_C = 55.0
CLOSE_BELOW_C = 50.0
OPEN_AFTER_READINGS = 3


@dataclass(frozen=True)
class Normal:
    streak: int  # consecutive readings above OPEN_ABOVE_C


@dataclass(frozen=True)
class Alerting:
    alert_id: int
    max_temp_c: float


@dataclass(frozen=True)
class OpenAlert:
    temp_c: float


@dataclass(frozen=True)
class RaiseMax:
    alert_id: int
    temp_c: float


@dataclass(frozen=True)
class CloseAlert:
    alert_id: int


AlertState = Normal | Alerting
Effect = OpenAlert | RaiseMax | CloseAlert | None


def step(state: AlertState, temp_c: float) -> tuple[AlertState, Effect]:
    if isinstance(state, Alerting):
        if temp_c < CLOSE_BELOW_C:
            return Normal(0), CloseAlert(state.alert_id)
        if temp_c > state.max_temp_c:
            return Alerting(state.alert_id, temp_c), RaiseMax(state.alert_id, temp_c)
        return state, None
    if temp_c <= OPEN_ABOVE_C:
        return Normal(0), None
    streak = state.streak + 1
    if streak >= OPEN_AFTER_READINGS:
        # alert_id is unknown until the row exists; the shell replaces it.
        return Alerting(0, temp_c), OpenAlert(temp_c)
    return Normal(streak), None

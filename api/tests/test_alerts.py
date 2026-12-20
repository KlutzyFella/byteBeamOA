import pytest

from app.alerts import Alerting, CloseAlert, Normal, OpenAlert, RaiseMax, step


def run(temps, state=Normal(0)):
    """Feed readings; return the effects emitted and the final state."""
    effects = []
    for t in temps:
        state, effect = step(state, t)
        effects.append(effect)
    return effects, state


@pytest.mark.parametrize("state,temp,next_state,effect", [
    (Normal(0), 56, Normal(1), None),
    (Normal(1), 56, Normal(2), None),
    (Normal(2), 56, Alerting(56), OpenAlert(56)),
    (Normal(2), 55, Normal(0), None),
    (Normal(2), 55.0001, Alerting(55.0001), OpenAlert(55.0001)),
    (Normal(1), 40, Normal(0), None),
    (Alerting(58), 49.9, Normal(0), CloseAlert()),
    (Alerting(58), 50, Alerting(58), None),
    (Alerting(58), 59, Alerting(59), RaiseMax(59)),
    (Alerting(58), 52, Alerting(58), None),
])
def test_step_table(state, temp, next_state, effect):
    assert step(state, temp) == (next_state, effect)


def test_brief_example_opens_at_third_hot_reading():
    effects, _ = run([54, 56, 57, 58])
    assert effects == [None, None, None, OpenAlert(58)]


def test_brief_example_stays_open_then_closes():
    _, state = run([54, 56, 57, 58])
    effects, state = run([56, 52, 53], state)
    assert not any(isinstance(e, CloseAlert) for e in effects)
    assert isinstance(state, Alerting)
    effects, state = run([49], state)
    assert effects == [CloseAlert()]
    assert state == Normal(0)


def test_single_glitch_gives_no_alert():
    effects, _ = run([40, 60, 41, 60, 42])
    assert all(e is None for e in effects)


def test_hovering_between_51_and_57_while_open_never_flaps():
    _, state = run([56, 57, 58])
    effects, state = run([51, 57, 52, 56, 51, 57] * 5, state)
    assert not any(isinstance(e, (CloseAlert, OpenAlert)) for e in effects)
    assert isinstance(state, Alerting)


def test_an_hour_of_heat_is_one_alert():
    effects, _ = run([60] * 3600)
    assert sum(isinstance(e, OpenAlert) for e in effects) == 1

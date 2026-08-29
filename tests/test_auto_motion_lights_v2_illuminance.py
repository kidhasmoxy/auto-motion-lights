"""Pure illuminance-threshold contracts for Auto Motion Lights v2."""

from __future__ import annotations

import pytest
from homeassistant.core import Context

from custom_components.auto_motion_lights import const
from custom_components.auto_motion_lights.engine import (
    AdvanceClock,
    CanonicalAttributes,
    CanonicalStateEvent,
    EffectKind,
    Operation,
    ShadowRuntimeState,
    TimerName,
    reduce_shadow_rule,
)
from custom_components.auto_motion_lights.provenance import OriginClass, classify_origin

EXTERNAL = classify_origin(Context(), explicit_origin=OriginClass.PHYSICAL)


def _config(**updates: object) -> dict[str, object]:
    config: dict[str, object] = {
        const.CONF_NAME: "Room",
        const.CONF_CONTROLLED_ENTITIES: ["light.room"],
        const.CONF_ACTIVATE_ENTITIES: ["light.room"],
        const.CONF_OFF_ENTITIES: ["light.room"],
        const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES: ["sensor.lux"],
        const.CONF_ACTIVATION_ILLUMINANCE_BELOW: 50,
        const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES: ["sensor.lux"],
        const.CONF_TURN_OFF_ILLUMINANCE_ABOVE: 80,
        const.CONF_TURN_OFF_DELAY: {},
    }
    config.update(updates)
    return config


def _lux(value: float, at: float, *, reported: bool = False) -> CanonicalStateEvent:
    return CanonicalStateEvent(
        "sensor.lux",
        str(value),
        str(value),
        EXTERNAL,
        event_kind="state_reported" if reported else "state_changed",
        at=at,
        old_attributes=CanonicalAttributes(illuminance_lux=value),
        new_attributes=CanonicalAttributes(illuminance_lux=value),
    )


def _operations(transition) -> list[Operation]:
    return [
        effect.operation
        for effect in transition.effects
        if effect.kind is EffectKind.OPERATION
    ]


def test_changed_and_repeated_lux_sequence_is_independently_evaluated() -> None:
    state = ShadowRuntimeState()
    transitions = []
    for at, value, reported in (
        (0, 49, False),
        (1, 49, True),
        (2, 49, True),
        (3, 60, False),
        (4, 81, False),
        (5, 81, True),
    ):
        transition = reduce_shadow_rule(
            _config(), state, _lux(value, at, reported=reported)
        )
        state = transition.state
        transitions.append(transition)

    assert _operations(transitions[0]) == [Operation.ACTIVATE]
    assert transitions[0].decisions[-1].matched_means == ("illuminance_low",)
    assert _operations(transitions[1]) == []
    assert transitions[1].decisions[-1].reason == (
        "accepted activation; already logically active"
    )
    assert _operations(transitions[2]) == []
    assert transitions[3].decisions[-1].operation is Operation.NONE
    assert _operations(transitions[4]) == [Operation.TURN_OFF]
    assert transitions[4].decisions[-1].matched_means == ("illuminance_high",)
    assert _operations(transitions[5]) == []
    assert transitions[5].decisions[-1].reason == (
        "Turn Off ignored because the rule is already logically inactive"
    )
    for index in (1, 2, 5):
        assert any(
            effect.kind is EffectKind.PROVISIONAL_POLICY
            and "repeated illuminance" in effect.reason
            for effect in transitions[index].effects
        )


@pytest.mark.parametrize("value", [50, 80])
def test_exact_threshold_equality_is_inert_and_provisional(value: float) -> None:
    transition = reduce_shadow_rule(_config(), ShadowRuntimeState(), _lux(value, 0))

    assert _operations(transition) == []
    assert transition.decisions[-1].operation is Operation.NONE
    assert any(
        effect.kind is EffectKind.PROVISIONAL_POLICY and "equality" in effect.reason
        for effect in transition.effects
    )


def test_dual_role_sensor_cannot_conflict_with_valid_threshold_order() -> None:
    for value in (0, 50, 60, 80, 100):
        transition = reduce_shadow_rule(
            _config(), ShadowRuntimeState(logical_active=True), _lux(value, value)
        )
        assert all(
            decision.operation is not Operation.CONFLICT
            for decision in transition.decisions
        )


def test_illuminance_activation_and_off_delays_preserve_typed_means() -> None:
    config = _config(activation_delay={"seconds": 5}, turn_off_delay={"seconds": 3})
    activation = reduce_shadow_rule(config, ShadowRuntimeState(), _lux(49, 0))
    activation_timer = activation.state.timers[TimerName.ACTIVATION_DELAY.value]
    assert activation_timer.payload == {"means": ["illuminance_low"]}

    activated = reduce_shadow_rule(config, activation.state, AdvanceClock(5))
    assert _operations(activated) == [Operation.ACTIVATE]
    off = reduce_shadow_rule(config, activated.state, _lux(81, 6))
    off_timer = off.state.timers[TimerName.OFF_DELAY.value]
    assert off_timer.source == "illuminance_high"
    assert off_timer.payload == {"means": ["illuminance_high"]}

    finished = reduce_shadow_rule(config, off.state, AdvanceClock(9))
    assert _operations(finished) == [Operation.TURN_OFF]

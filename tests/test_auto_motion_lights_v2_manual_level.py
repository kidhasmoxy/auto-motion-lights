"""Pure GM-P0-23 manual-level override reducer contracts."""

from __future__ import annotations

import json
from dataclasses import asdict
from math import nan
from typing import Any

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
    ShadowTimer,
    TimerName,
    reduce_shadow_rule,
)
from custom_components.auto_motion_lights.provenance import (
    OriginClass,
    classify_origin,
)

PHYSICAL = classify_origin(Context(), explicit_origin=OriginClass.PHYSICAL)
DASHBOARD = classify_origin(Context(user_id="dashboard"))
INTERNAL = classify_origin(Context(), internal_controller=True)


def _rule(**updates: object) -> dict[str, object]:
    rule: dict[str, object] = {
        const.CONF_CONTROLLED_ENTITIES: ["light.room"],
        const.CONF_ACTIVATE_ENTITIES: ["light.room"],
        const.CONF_OFF_ENTITIES: ["light.room"],
        const.CONF_MANUAL_LEVEL_OVERRIDE: True,
        const.CONF_MANUAL_LEVEL_ORIGIN: const.ORIGIN_POLICY_ANY_EXTERNAL,
        const.CONF_ACTIVATION_LEVELS: {"light.room": 40},
        const.CONF_TURN_OFF_DELAY: {},
    }
    rule.update(updates)
    return rule


def _event(
    entity_id: str,
    old_state: str | None,
    new_state: str | None,
    at: float,
    *,
    old_level: Any = None,
    new_level: Any = None,
    origin=PHYSICAL,
) -> CanonicalStateEvent:
    return CanonicalStateEvent(
        entity_id,
        old_state,
        new_state,
        origin,
        at=at,
        old_attributes=CanonicalAttributes(level_pct=old_level),
        new_attributes=CanonicalAttributes(level_pct=new_level),
    )


def _operations(result) -> list[Operation]:
    return [
        effect.operation
        for effect in result.effects
        if effect.kind is EffectKind.OPERATION
    ]


def test_attributes_and_runtime_latch_are_compatible_and_serializable() -> None:
    event = CanonicalStateEvent("light.room", "on", "on", PHYSICAL)
    state = ShadowRuntimeState(manual_level_override_latched=True)

    assert event.old_attributes == CanonicalAttributes()
    assert event.new_attributes == CanonicalAttributes()
    assert state.copy().manual_level_override_latched is True
    payload = json.loads(json.dumps(asdict(state)))
    assert payload["manual_level_override_latched"] is True


def test_qualifying_external_act_light_level_change_latches_with_provenance() -> None:
    result = reduce_shadow_rule(
        _rule(),
        ShadowRuntimeState(logical_active=True),
        _event("light.room", "on", "on", 1, old_level=40, new_level=70),
    )

    assert result.state.manual_level_override_latched is True
    latch = next(
        effect for effect in result.effects if effect.kind is EffectKind.LATCH_STATE
    )
    assert (
        latch.latch_name,
        latch.old_value,
        latch.new_value,
        latch.source,
        latch.origin_class,
    ) == ("manual_level_override_latched", False, True, "state_event", "physical")
    assert _operations(result) == []


@pytest.mark.parametrize(
    ("config_updates", "state", "event"),
    [
        (
            {"manual_level_override": False},
            ShadowRuntimeState(logical_active=True),
            _event("light.room", "on", "on", 1, old_level=40, new_level=70),
        ),
        (
            {},
            ShadowRuntimeState(logical_active=False),
            _event("light.room", "on", "on", 1, old_level=40, new_level=70),
        ),
        (
            {"activation_levels": {}},
            ShadowRuntimeState(logical_active=True),
            _event("light.room", "on", "on", 1, old_level=40, new_level=70),
        ),
        (
            {"activate_entities": []},
            ShadowRuntimeState(logical_active=True),
            _event("light.room", "on", "on", 1, old_level=40, new_level=70),
        ),
        (
            {},
            ShadowRuntimeState(logical_active=True),
            _event(
                "light.room",
                "on",
                "on",
                1,
                old_level=40,
                new_level=70,
                origin=INTERNAL,
            ),
        ),
        (
            {},
            ShadowRuntimeState(logical_active=True),
            _event("light.room", "unknown", "on", 1, old_level=40, new_level=70),
        ),
    ],
)
def test_nonqualifying_events_fail_closed(
    config_updates: dict[str, object],
    state: ShadowRuntimeState,
    event: CanonicalStateEvent,
) -> None:
    result = reduce_shadow_rule(_rule(**config_updates), state, event)

    assert result.state.manual_level_override_latched is False
    assert not any(effect.kind is EffectKind.LATCH_STATE for effect in result.effects)


@pytest.mark.parametrize(
    ("old_level", "new_level"),
    [(None, 70), (40, None), (40, nan), (40, 101), (40, True), ("40", 70)],
)
def test_malformed_or_unknown_levels_fail_closed(
    old_level: Any, new_level: Any
) -> None:
    result = reduce_shadow_rule(
        _rule(),
        ShadowRuntimeState(logical_active=True),
        _event(
            "light.room",
            "on",
            "on",
            1,
            old_level=old_level,
            new_level=new_level,
        ),
    )

    assert result.state.manual_level_override_latched is False


def test_origin_policy_and_target_tolerance_are_fail_closed() -> None:
    physical = reduce_shadow_rule(
        _rule(manual_level_origin=const.ORIGIN_POLICY_PHYSICAL_ONLY),
        ShadowRuntimeState(logical_active=True),
        _event("light.room", "on", "on", 1, old_level=40, new_level=70),
    )
    dashboard = reduce_shadow_rule(
        _rule(manual_level_origin=const.ORIGIN_POLICY_PHYSICAL_ONLY),
        ShadowRuntimeState(logical_active=True),
        _event(
            "light.room",
            "on",
            "on",
            1,
            old_level=40,
            new_level=70,
            origin=DASHBOARD,
        ),
    )
    tolerance = reduce_shadow_rule(
        _rule(),
        ShadowRuntimeState(logical_active=True),
        _event("light.room", "on", "on", 1, old_level=70, new_level=42),
    )

    assert physical.state.manual_level_override_latched is True
    assert dashboard.state.manual_level_override_latched is False
    assert any(effect.kind is EffectKind.BLOCKED for effect in dashboard.effects)
    assert tolerance.state.manual_level_override_latched is False


def test_return_to_target_never_clears_an_existing_override() -> None:
    result = reduce_shadow_rule(
        _rule(),
        ShadowRuntimeState(logical_active=True, manual_level_override_latched=True),
        _event("light.room", "on", "on", 1, old_level=70, new_level=40),
    )

    assert result.state.manual_level_override_latched is True
    assert not any(effect.kind is EffectKind.LATCH_STATE for effect in result.effects)


def test_full_means_motion_match_blocks_before_timer_mutation() -> None:
    config = _rule(
        turn_off_motion_entities=["light.room"],
        turn_off_switch_off_entities=["light.room"],
        turn_off_delay={"seconds": 30},
    )
    result = reduce_shadow_rule(
        config,
        ShadowRuntimeState(logical_active=True, manual_level_override_latched=True),
        _event("light.room", "on", "off", 1),
    )

    assert _operations(result) == []
    assert result.state.timers == {}
    assert result.decisions[-1].matched_means == ("motion_inactive", "switch_off")
    kinds = [effect.kind for effect in result.effects]
    assert kinds[-2:] == [EffectKind.PROVISIONAL_POLICY, EffectKind.BLOCKED]


@pytest.mark.parametrize(
    ("updates", "event"),
    [
        (
            {"turn_off_contact_closed_entities": ["binary_sensor.contact"]},
            _event("binary_sensor.contact", "on", "off", 1),
        ),
        (
            {"turn_off_presence_entities": ["person.alex"]},
            _event("person.alex", "home", "not_home", 1),
        ),
        (
            {"turn_off_switch_off_entities": ["switch.wall"]},
            _event("switch.wall", "on", "off", 1),
        ),
    ],
)
def test_nonmotion_turn_off_means_remain_allowed_and_clear_latch(
    updates: dict[str, object], event: CanonicalStateEvent
) -> None:
    result = reduce_shadow_rule(
        _rule(**updates),
        ShadowRuntimeState(
            logical_active=True,
            manual_off_latched=True,
            manual_level_override_latched=True,
        ),
        event,
    )

    assert _operations(result) == [Operation.TURN_OFF]
    assert result.state.manual_level_override_latched is False
    assert result.state.manual_off_latched is True
    cleared = next(
        effect for effect in result.effects if effect.kind is EffectKind.LATCH_STATE
    )
    assert (cleared.latch_name, cleared.source) == (
        "manual_level_override_latched",
        "terminal_turn_off",
    )


def test_motion_off_delay_preserves_full_means_and_rechecks_latch() -> None:
    config = _rule(
        turn_off_motion_entities=["binary_sensor.motion"],
        turn_off_switch_off_entities=["binary_sensor.motion"],
        turn_off_delay={"seconds": 10},
    )
    scheduled = reduce_shadow_rule(
        config,
        ShadowRuntimeState(logical_active=True),
        _event("binary_sensor.motion", "on", "off", 0),
    )
    timer = scheduled.state.timers[TimerName.OFF_DELAY.value]
    assert timer.payload["means"] == ["motion_inactive", "switch_off"]

    latched = reduce_shadow_rule(
        config,
        scheduled.state,
        _event("light.room", "on", "on", 5, old_level=40, new_level=70),
    )
    due = reduce_shadow_rule(config, latched.state, AdvanceClock(10))

    assert _operations(due) == []
    assert TimerName.OFF_DELAY.value not in due.state.timers
    assert due.decisions[-1].matched_means == ("motion_inactive", "switch_off")
    assert [effect.kind for effect in due.effects][-2:] == [
        EffectKind.PROVISIONAL_POLICY,
        EffectKind.BLOCKED,
    ]


def test_motion_stay_is_blocked_but_elapsed_is_allowed() -> None:
    stay_config = _rule(
        all_motion_stay_entities=["binary_sensor.motion"], motion_stay={}
    )
    stay = reduce_shadow_rule(
        stay_config,
        ShadowRuntimeState(
            logical_active=True,
            manual_level_override_latched=True,
            entity_states={"binary_sensor.motion": "on"},
        ),
        _event("binary_sensor.motion", "on", "off", 0),
    )
    assert _operations(stay) == []
    assert any(
        effect.kind is EffectKind.BLOCKED and "motion-derived" in effect.reason
        for effect in stay.effects
    )

    elapsed_timer = ShadowTimer(TimerName.ELAPSED_OFF, 1, 10, "elapsed")
    elapsed = reduce_shadow_rule(
        _rule(),
        ShadowRuntimeState(
            logical_active=True,
            manual_level_override_latched=True,
            timers={TimerName.ELAPSED_OFF.value: elapsed_timer},
            timer_generations={TimerName.ELAPSED_OFF.value: 1},
        ),
        AdvanceClock(10),
    )
    assert _operations(elapsed) == [Operation.TURN_OFF]
    assert elapsed.state.manual_level_override_latched is False


def test_internal_all_off_reconciliation_clears_only_manual_level_latch() -> None:
    config = _rule(all_off_entities=["light.a", "light.b"])
    state = ShadowRuntimeState(
        logical_active=True,
        manual_off_latched=True,
        manual_level_override_latched=True,
        entity_states={"light.a": "off", "light.b": "on"},
    )
    result = reduce_shadow_rule(
        config,
        state,
        _event("light.b", "on", "off", 1, origin=INTERNAL),
    )

    assert result.state.logical_active is False
    assert result.state.manual_level_override_latched is False
    assert result.state.manual_off_latched is True
    assert [effect.kind for effect in result.effects] == [
        EffectKind.LATCH_STATE,
        EffectKind.STATE_RECONCILE,
    ]
    assert result.effects[0].source == "all_off_reconciliation"
    assert _operations(result) == []


def test_unknown_all_off_truth_does_not_clear_override() -> None:
    result = reduce_shadow_rule(
        _rule(all_off_entities=["light.all_off"]),
        ShadowRuntimeState(
            logical_active=True,
            manual_level_override_latched=True,
            entity_states={"light.all_off": "on"},
        ),
        _event("light.all_off", "on", "unknown", 1),
    )

    assert result.state.manual_level_override_latched is True
    assert result.state.logical_active is True
    assert not any(effect.kind is EffectKind.LATCH_STATE for effect in result.effects)

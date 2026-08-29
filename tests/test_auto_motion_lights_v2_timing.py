"""Virtual-clock contracts for the v2 shadow timing reducer."""

from __future__ import annotations

import json
from dataclasses import asdict

import pytest
from homeassistant.core import Context

from custom_components.auto_motion_lights import const
from custom_components.auto_motion_lights.engine import (
    AdvanceClock,
    CanonicalStateEvent,
    ControlFlag,
    EffectKind,
    Operation,
    SetControlFlag,
    ShadowRuntimeState,
    ShadowTimer,
    TimerName,
    duration_seconds,
    reduce_shadow_rule,
)
from custom_components.auto_motion_lights.provenance import (
    OriginClass,
    classify_origin,
)

EXTERNAL = classify_origin(Context(), explicit_origin=OriginClass.PHYSICAL)
INTERNAL = classify_origin(Context(), internal_controller=True)


def _rule(**updates: object) -> dict[str, object]:
    rule: dict[str, object] = {
        const.CONF_CONTROLLED_ENTITIES: ["light.room"],
        const.CONF_ACTIVATE_ENTITIES: ["light.room"],
        const.CONF_OFF_ENTITIES: ["light.room"],
        const.CONF_TURN_OFF_DELAY: {},
    }
    rule.update(updates)
    return rule


def _event(
    entity_id: str,
    old_state: str,
    new_state: str,
    at: float,
    *,
    internal: bool = False,
) -> CanonicalStateEvent:
    return CanonicalStateEvent(
        entity_id,
        old_state,
        new_state,
        INTERNAL if internal else EXTERNAL,
        at=at,
    )


def _operations(result) -> list[Operation]:
    return [
        effect.operation
        for effect in result.effects
        if effect.kind is EffectKind.OPERATION
    ]


def test_runtime_control_flags_copy_and_serialize() -> None:
    state = ShadowRuntimeState(
        paused=True,
        activation_disabled=True,
        off_disabled=True,
        manual_off_latched=True,
    )
    copied = state.copy()
    payload = asdict(copied)

    assert copied is not state
    assert payload["paused"] is True
    assert payload["activation_disabled"] is True
    assert payload["off_disabled"] is True
    assert payload["manual_off_latched"] is True
    assert json.loads(json.dumps(payload))["paused"] is True


def test_manual_off_known_physical_edge_latches_with_provenance() -> None:
    config = _rule(manual_off_lockout=True)
    state = ShadowRuntimeState(entity_states={"light.room": "on"}, logical_active=True)

    result = reduce_shadow_rule(config, state, _event("light.room", "on", "off", 1))

    assert result.state.manual_off_latched is True
    latch = next(
        effect for effect in result.effects if effect.kind is EffectKind.LATCH_STATE
    )
    assert (
        latch.latch_name,
        latch.old_value,
        latch.new_value,
        latch.origin_class,
    ) == ("manual_off_latched", False, True, "physical")
    assert _operations(result) == []
    assert "latched from physical" in result.decisions[-1].reason


@pytest.mark.parametrize(
    ("policy", "origin_class", "expected"),
    [
        ("any_external", OriginClass.PHYSICAL, True),
        ("any_external", OriginClass.DASHBOARD, True),
        ("any_external", OriginClass.VOICE, True),
        ("any_external", OriginClass.AUTOMATION, True),
        ("physical_only", OriginClass.PHYSICAL, True),
        ("physical_only", OriginClass.DASHBOARD, False),
        ("physical_only", OriginClass.VOICE, False),
        ("physical_only", OriginClass.AUTOMATION, False),
    ],
)
def test_manual_off_origin_policy_vector(
    policy: str, origin_class: OriginClass, expected: bool
) -> None:
    origin = classify_origin(Context(), explicit_origin=origin_class)
    config = _rule(manual_off_lockout=True, manual_off_origin=policy)
    result = reduce_shadow_rule(
        config,
        ShadowRuntimeState(logical_active=True),
        CanonicalStateEvent("light.room", "on", "off", origin, at=0),
    )

    assert result.state.manual_off_latched is expected
    if expected:
        assert any(effect.kind is EffectKind.LATCH_STATE for effect in result.effects)
    else:
        assert result.decisions[0].reason.endswith("event-origin policy")
        assert any(effect.kind is EffectKind.BLOCKED for effect in result.effects)


@pytest.mark.parametrize(
    "policy, expected", [("any_external", True), ("physical_only", False)]
)
def test_manual_off_unknown_origin_follows_existing_origin_policy_contract(
    policy: str, expected: bool
) -> None:
    unknown = classify_origin(Context())
    result = reduce_shadow_rule(
        _rule(manual_off_lockout=True, manual_off_origin=policy),
        ShadowRuntimeState(logical_active=True),
        CanonicalStateEvent("light.room", "on", "off", unknown, at=0),
    )

    assert result.state.manual_off_latched is expected


@pytest.mark.parametrize(
    ("old_state", "new_state", "logical_active"),
    [
        ("on", "on", True),
        ("on", "unknown", True),
        ("on", "unavailable", True),
        ("unknown", "off", True),
        ("unavailable", "off", True),
        ("on", "off", False),
    ],
)
def test_manual_off_requires_known_edge_while_logically_active(
    old_state: str, new_state: str, logical_active: bool
) -> None:
    result = reduce_shadow_rule(
        _rule(manual_off_lockout=True),
        ShadowRuntimeState(logical_active=logical_active),
        _event("light.room", old_state, new_state, 0),
    )

    assert result.state.manual_off_latched is False
    assert all(effect.kind is not EffectKind.LATCH_STATE for effect in result.effects)


@pytest.mark.parametrize(
    "origin", [INTERNAL, classify_origin(Context(), activator=True)]
)
def test_manual_off_internal_origins_never_latch(origin) -> None:
    result = reduce_shadow_rule(
        _rule(manual_off_lockout=True),
        ShadowRuntimeState(logical_active=True),
        CanonicalStateEvent("light.room", "on", "off", origin, at=0),
    )

    assert result.state.manual_off_latched is False
    assert all(effect.kind is not EffectKind.LATCH_STATE for effect in result.effects)
    assert "recursively" in result.decisions[-1].reason


def test_manual_on_reset_precedes_same_event_activation() -> None:
    config = _rule(
        manual_off_lockout=True,
        activation_switch_on_entities=["light.room"],
    )
    state = ShadowRuntimeState(
        entity_states={"light.room": "off"}, manual_off_latched=True
    )

    result = reduce_shadow_rule(config, state, _event("light.room", "off", "on", 1))

    assert result.state.manual_off_latched is False
    assert result.state.logical_active is True
    assert _operations(result) == [Operation.ACTIVATE]
    latch = next(
        effect for effect in result.effects if effect.kind is EffectKind.LATCH_STATE
    )
    operation = next(
        effect for effect in result.effects if effect.kind is EffectKind.OPERATION
    )
    assert latch.order < operation.order


def test_manual_off_lockout_blocks_fresh_and_due_activation_without_replay() -> None:
    config = _rule(
        manual_off_lockout=True,
        activation_motion_entities=["binary_sensor.motion"],
        activation_delay={"seconds": 5},
        elapsed_turn_off={"seconds": 30},
    )
    elapsed = ShadowTimer(TimerName.ELAPSED_OFF, 1, 40, "elapsed")
    blocked = reduce_shadow_rule(
        config,
        ShadowRuntimeState(
            timers={TimerName.ELAPSED_OFF.value: elapsed},
            timer_generations={TimerName.ELAPSED_OFF.value: 1},
            manual_off_latched=True,
        ),
        _event("binary_sensor.motion", "off", "on", 0),
    )
    assert blocked.decisions[-1].operation is Operation.NONE
    assert "manual-off" in blocked.decisions[-1].reason
    assert blocked.state.timers == {TimerName.ELAPSED_OFF.value: elapsed}

    activation = ShadowTimer(
        TimerName.ACTIVATION_DELAY,
        1,
        5,
        "activation",
        {"means": ["motion_active"]},
    )
    due = reduce_shadow_rule(
        config,
        ShadowRuntimeState(
            timers={TimerName.ACTIVATION_DELAY.value: activation},
            timer_generations={TimerName.ACTIVATION_DELAY.value: 1},
            manual_off_latched=True,
        ),
        AdvanceClock(5),
    )
    assert TimerName.ACTIVATION_DELAY.value not in due.state.timers
    assert _operations(due) == []
    assert "manual-off" in due.decisions[-1].reason
    resumed = reduce_shadow_rule(config, due.state, AdvanceClock(50))
    assert _operations(resumed) == []


def test_manual_off_latches_before_all_off_reconciliation_and_is_not_cleared() -> None:
    config = _rule(manual_off_lockout=True, all_off_entities=["light.room"])
    state = ShadowRuntimeState(entity_states={"light.room": "on"}, logical_active=True)

    result = reduce_shadow_rule(config, state, _event("light.room", "on", "off", 1))

    assert result.state.manual_off_latched is True
    assert result.state.logical_active is False
    assert [effect.kind for effect in result.effects] == [
        EffectKind.LATCH_STATE,
        EffectKind.STATE_RECONCILE,
    ]
    assert _operations(result) == []


def test_control_set_is_idempotent_inert_and_preserves_timers() -> None:
    timer = ShadowTimer(TimerName.ELAPSED_OFF, 1, 30, "elapsed")
    state = ShadowRuntimeState(
        timers={TimerName.ELAPSED_OFF.value: timer},
        timer_generations={TimerName.ELAPSED_OFF.value: 1},
        logical_active=True,
    )
    first = reduce_shadow_rule(
        _rule(),
        state,
        SetControlFlag(0, ControlFlag.PAUSED, True, source="test-control"),
    )
    assert first.state.timers == state.timers
    assert _operations(first) == []
    control = next(
        effect for effect in first.effects if effect.kind is EffectKind.CONTROL_STATE
    )
    assert (
        control.control_flag,
        control.old_value,
        control.new_value,
        control.source,
    ) == ("paused", False, True, "test-control")
    assert any(effect.provisional for effect in first.effects)

    repeated = reduce_shadow_rule(
        _rule(),
        first.state,
        SetControlFlag(0, ControlFlag.PAUSED, True),
    )
    assert repeated.state.timers == first.state.timers
    assert [effect.kind for effect in repeated.effects] == [EffectKind.CONTROL_STATE]
    assert repeated.effects[0].old_value is True
    assert repeated.effects[0].new_value is True


@pytest.mark.parametrize(
    ("flags", "activation", "turn_off"),
    [
        ({}, Operation.ACTIVATE, Operation.TURN_OFF),
        ({"paused": True}, Operation.NONE, Operation.NONE),
        ({"activation_disabled": True}, Operation.NONE, Operation.TURN_OFF),
        ({"off_disabled": True}, Operation.ACTIVATE, Operation.NONE),
        (
            {"activation_disabled": True, "off_disabled": True},
            Operation.NONE,
            Operation.NONE,
        ),
    ],
)
def test_runtime_gate_independence_vector(
    flags: dict[str, bool], activation: Operation, turn_off: Operation
) -> None:
    config = _rule(
        activation_motion_entities=["binary_sensor.motion"],
        turn_off_switch_off_entities=["switch.wall"],
    )
    activation_result = reduce_shadow_rule(
        config,
        ShadowRuntimeState(**flags),
        _event("binary_sensor.motion", "off", "on", 0),
    )
    turn_off_result = reduce_shadow_rule(
        config,
        ShadowRuntimeState(
            entity_states={"switch.wall": "on"},
            logical_active=True,
            **flags,
        ),
        _event("switch.wall", "on", "off", 0),
    )
    assert activation_result.decisions[-1].operation is activation
    assert turn_off_result.decisions[-1].operation is turn_off


def test_rejected_activation_preserves_elapsed_and_all_pending_off_work() -> None:
    config = _rule(
        activation_motion_entities=["binary_sensor.motion"],
        elapsed_turn_off={"seconds": 30},
    )
    timers = {
        name.value: ShadowTimer(name, 1, deadline, name.value)
        for name, deadline in (
            (TimerName.OFF_DELAY, 20),
            (TimerName.GRACE_OFF, 25),
            (TimerName.STAY_MOTION, 30),
            (TimerName.ELAPSED_OFF, 35),
        )
    }
    state = ShadowRuntimeState(
        timers=timers,
        timer_generations={name: 1 for name in timers},
        paused=True,
    )
    result = reduce_shadow_rule(
        config, state, _event("binary_sensor.motion", "off", "on", 1)
    )

    assert result.state.timers == state.timers
    assert result.state.timer_generations == state.timer_generations
    assert [effect.kind for effect in result.effects] == [EffectKind.BLOCKED]
    assert result.decisions[-1].operation is Operation.NONE


@pytest.mark.parametrize(
    ("flag", "reason_fragment"),
    [
        (ControlFlag.PAUSED, "paused"),
        (ControlFlag.ACTIVATION_DISABLED, "Activation-disabled"),
    ],
)
def test_due_activation_is_consumed_and_blocked_without_replay(
    flag: ControlFlag, reason_fragment: str
) -> None:
    timer = ShadowTimer(
        TimerName.ACTIVATION_DELAY,
        1,
        5,
        "motion",
        {"means": ["motion_active"]},
    )
    state = ShadowRuntimeState(
        timers={TimerName.ACTIVATION_DELAY.value: timer},
        timer_generations={TimerName.ACTIVATION_DELAY.value: 1},
        **{flag.value: True},
    )
    result = reduce_shadow_rule(_rule(), state, AdvanceClock(5))

    assert TimerName.ACTIVATION_DELAY.value not in result.state.timers
    assert _operations(result) == []
    assert [effect.kind for effect in result.effects] == [
        EffectKind.TIMER_CONSUME,
        EffectKind.PROVISIONAL_POLICY,
        EffectKind.BLOCKED,
    ]
    assert reason_fragment in result.decisions[-1].reason


def test_due_activation_rechecks_do_not_activate_configuration_gate() -> None:
    timer = ShadowTimer(
        TimerName.ACTIVATION_DELAY,
        1,
        5,
        "motion",
        {"means": ["motion_active"]},
    )
    state = ShadowRuntimeState(
        timers={TimerName.ACTIVATION_DELAY.value: timer},
        timer_generations={TimerName.ACTIVATION_DELAY.value: 1},
    )
    result = reduce_shadow_rule(_rule(do_not_activate=True), state, AdvanceClock(5))

    assert _operations(result) == []
    assert [effect.kind for effect in result.effects] == [
        EffectKind.TIMER_CONSUME,
        EffectKind.PROVISIONAL_POLICY,
        EffectKind.BLOCKED,
    ]
    assert "configuration" in result.decisions[-1].reason


def test_due_activation_optimizes_out_when_already_logically_active() -> None:
    timer = ShadowTimer(
        TimerName.ACTIVATION_DELAY,
        1,
        5,
        "motion",
        {"means": ["motion_active"]},
    )
    state = ShadowRuntimeState(
        timers={TimerName.ACTIVATION_DELAY.value: timer},
        timer_generations={TimerName.ACTIVATION_DELAY.value: 1},
        logical_active=True,
    )
    result = reduce_shadow_rule(_rule(), state, AdvanceClock(5))

    assert _operations(result) == []
    assert [effect.kind for effect in result.effects] == [EffectKind.TIMER_CONSUME]
    assert result.decisions[-1].operation is Operation.NONE
    assert "already logically active" in result.decisions[-1].reason


@pytest.mark.parametrize(
    "timer_name",
    [TimerName.OFF_DELAY, TimerName.ELAPSED_OFF, TimerName.STAY_MOTION],
)
@pytest.mark.parametrize("flag", [ControlFlag.PAUSED, ControlFlag.OFF_DISABLED])
def test_each_due_turn_off_timer_is_consumed_under_runtime_gate(
    timer_name: TimerName, flag: ControlFlag
) -> None:
    payload = {"means": ["switch_off"]} if timer_name is TimerName.OFF_DELAY else {}
    timer = ShadowTimer(timer_name, 1, 5, timer_name.value, payload)
    config = _rule(
        all_motion_stay_entities=["binary_sensor.motion"], motion_stay={"seconds": 5}
    )
    state = ShadowRuntimeState(
        entity_states={"binary_sensor.motion": "off"},
        timers={timer_name.value: timer},
        timer_generations={timer_name.value: 1},
        logical_active=True,
        motion_stay_started_at=0 if timer_name is TimerName.STAY_MOTION else None,
        **{flag.value: True},
    )
    result = reduce_shadow_rule(config, state, AdvanceClock(5))

    assert timer_name.value not in result.state.timers
    assert _operations(result) == []
    assert [effect.kind for effect in result.effects] == [
        EffectKind.TIMER_CONSUME,
        EffectKind.PROVISIONAL_POLICY,
        EffectKind.BLOCKED,
    ]


def test_resume_does_not_replay_consumed_activation_and_fresh_means_works() -> None:
    config = _rule(activation_motion_entities=["binary_sensor.motion"])
    timer = ShadowTimer(
        TimerName.ACTIVATION_DELAY,
        1,
        5,
        "motion",
        {"means": ["motion_active"]},
    )
    state = ShadowRuntimeState(
        entity_states={"binary_sensor.motion": "off"},
        timers={TimerName.ACTIVATION_DELAY.value: timer},
        timer_generations={TimerName.ACTIVATION_DELAY.value: 1},
        paused=True,
    )
    due = reduce_shadow_rule(config, state, AdvanceClock(5))
    resumed = reduce_shadow_rule(
        config, due.state, SetControlFlag(6, ControlFlag.PAUSED, False)
    )
    quiet = reduce_shadow_rule(config, resumed.state, AdvanceClock(10))

    assert [effect.kind for effect in resumed.effects] == [EffectKind.CONTROL_STATE]
    assert _operations(resumed) == []
    assert _operations(quiet) == []

    fresh = reduce_shadow_rule(
        config,
        quiet.state,
        _event("binary_sensor.motion", "off", "on", 11),
    )
    assert _operations(fresh) == [Operation.ACTIVATE]


def test_reenable_off_does_not_replay_and_fresh_turn_off_works() -> None:
    config = _rule(turn_off_switch_off_entities=["switch.wall"])
    timer = ShadowTimer(
        TimerName.OFF_DELAY,
        1,
        5,
        "switch_off",
        {"means": ["switch_off"]},
    )
    state = ShadowRuntimeState(
        entity_states={"switch.wall": "off"},
        timers={TimerName.OFF_DELAY.value: timer},
        timer_generations={TimerName.OFF_DELAY.value: 1},
        logical_active=True,
        off_disabled=True,
    )
    due = reduce_shadow_rule(config, state, AdvanceClock(5))
    enabled = reduce_shadow_rule(
        config,
        due.state,
        SetControlFlag(6, ControlFlag.OFF_DISABLED, False),
    )
    quiet = reduce_shadow_rule(config, enabled.state, AdvanceClock(10))
    assert _operations(enabled) == []
    assert _operations(quiet) == []

    reset = reduce_shadow_rule(
        config, quiet.state, _event("switch.wall", "off", "on", 11)
    )
    fresh = reduce_shadow_rule(
        config, reset.state, _event("switch.wall", "on", "off", 12)
    )
    assert _operations(fresh) == [Operation.TURN_OFF]


def test_control_at_exact_deadline_is_timer_first_and_provisional() -> None:
    config = _rule()
    timer = ShadowTimer(
        TimerName.ACTIVATION_DELAY,
        1,
        5,
        "motion",
        {"means": ["motion_active"]},
    )
    state = ShadowRuntimeState(
        timers={TimerName.ACTIVATION_DELAY.value: timer},
        timer_generations={TimerName.ACTIVATION_DELAY.value: 1},
    )
    result = reduce_shadow_rule(
        config, state, SetControlFlag(5, ControlFlag.PAUSED, True)
    )

    assert [effect.kind for effect in result.effects] == [
        EffectKind.PROVISIONAL_POLICY,
        EffectKind.TIMER_CONSUME,
        EffectKind.OPERATION,
        EffectKind.CONTROL_STATE,
    ]
    assert result.state.logical_active is True
    assert result.state.paused is True
    assert _operations(result) == [Operation.ACTIVATE]


def test_elapsed_first_preserves_and_last_refreshes_named_deadline() -> None:
    base = _rule(
        activation_motion_entities=["binary_sensor.a", "binary_sensor.b"],
        elapsed_turn_off={"seconds": 30},
    )

    first = dict(base, elapsed_from=const.ELAPSED_FROM_FIRST)
    state = reduce_shadow_rule(
        first,
        ShadowRuntimeState(),
        _event("binary_sensor.a", "off", "on", 0),
    ).state
    original = state.timers[TimerName.ELAPSED_OFF.value]
    preserved = reduce_shadow_rule(
        first, state, _event("binary_sensor.b", "off", "on", 10)
    )
    assert preserved.state.timers[TimerName.ELAPSED_OFF.value] == original
    assert all(
        effect.timer_name != TimerName.ELAPSED_OFF.value for effect in preserved.effects
    )

    last = dict(base, elapsed_from=const.ELAPSED_FROM_LAST)
    state = reduce_shadow_rule(
        last,
        ShadowRuntimeState(),
        _event("binary_sensor.a", "off", "on", 0),
    ).state
    refreshed = reduce_shadow_rule(
        last, state, _event("binary_sensor.b", "off", "on", 10)
    )
    timer = refreshed.state.timers[TimerName.ELAPSED_OFF.value]
    assert timer.deadline == 40
    assert timer.generation > state.timers[TimerName.ELAPSED_OFF.value].generation
    assert [
        effect.kind
        for effect in refreshed.effects
        if effect.timer_name == TimerName.ELAPSED_OFF.value
    ] == [EffectKind.TIMER_CANCEL, EffectKind.TIMER_SCHEDULE]


def test_elapsed_deadline_proposes_turn_off_without_commands() -> None:
    config = _rule(
        activation_motion_entities=["binary_sensor.motion"],
        elapsed_turn_off={"seconds": 30},
    )
    activated = reduce_shadow_rule(
        config,
        ShadowRuntimeState(),
        _event("binary_sensor.motion", "off", "on", 0),
    )
    due = reduce_shadow_rule(config, activated.state, AdvanceClock(30))

    assert _operations(due) == [Operation.TURN_OFF]
    assert due.state.logical_active is False
    assert due.effects_suppressed is True
    assert due.commands_enabled is False
    assert all(effect.order == index for index, effect in enumerate(due.effects))


def test_delayed_activation_survives_source_becoming_inactive() -> None:
    config = _rule(
        activation_motion_entities=["binary_sensor.motion"],
        activation_delay={"seconds": 5},
    )
    accepted = reduce_shadow_rule(
        config,
        ShadowRuntimeState(),
        _event("binary_sensor.motion", "off", "on", 0),
    )
    inactive = reduce_shadow_rule(
        config,
        accepted.state,
        _event("binary_sensor.motion", "on", "off", 1),
    )
    assert TimerName.ACTIVATION_DELAY.value in inactive.state.timers

    due = reduce_shadow_rule(config, inactive.state, AdvanceClock(5))
    assert _operations(due) == [Operation.ACTIVATE]
    assert "without rechecking its source" in due.decisions[-1].reason


def test_all_motion_stay_waits_for_aggregate_and_reactivation_cancels() -> None:
    config = _rule(
        all_motion_stay_entities=["binary_sensor.a", "binary_sensor.b"],
        motion_stay={"seconds": 5},
    )
    state = ShadowRuntimeState(
        entity_states={"binary_sensor.a": "on", "binary_sensor.b": "on"},
        logical_active=True,
    )
    first = reduce_shadow_rule(config, state, _event("binary_sensor.a", "on", "off", 0))
    assert TimerName.STAY_MOTION.value not in first.state.timers

    aggregate = reduce_shadow_rule(
        config, first.state, _event("binary_sensor.b", "on", "off", 3)
    )
    assert aggregate.state.timers[TimerName.STAY_MOTION.value].deadline == 8

    active = reduce_shadow_rule(
        config, aggregate.state, _event("binary_sensor.a", "off", "on", 6)
    )
    assert TimerName.STAY_MOTION.value not in active.state.timers
    assert EffectKind.TIMER_CANCEL in [effect.kind for effect in active.effects]

    again = reduce_shadow_rule(
        config, active.state, _event("binary_sensor.a", "on", "off", 8)
    )
    assert again.state.timers[TimerName.STAY_MOTION.value].deadline == 13
    due = reduce_shadow_rule(config, again.state, AdvanceClock(13))
    assert _operations(due) == [Operation.TURN_OFF]


def test_any_motion_inactive_does_not_wait_for_other_motion() -> None:
    config = _rule(turn_off_motion_entities=["binary_sensor.a", "binary_sensor.b"])
    state = ShadowRuntimeState(
        entity_states={"binary_sensor.a": "on", "binary_sensor.b": "on"},
        logical_active=True,
    )
    result = reduce_shadow_rule(
        config, state, _event("binary_sensor.a", "on", "off", 0)
    )
    assert _operations(result) == [Operation.TURN_OFF]
    assert result.state.entity_states["binary_sensor.b"] == "on"


def test_pending_stay_blocks_unrelated_source_but_not_own_completion() -> None:
    config = _rule(
        all_motion_stay_entities=["binary_sensor.motion"],
        motion_stay={"seconds": 10},
        turn_off_switch_off_entities=["switch.wall"],
        block_while_stays_pending=True,
    )
    state = ShadowRuntimeState(
        entity_states={"binary_sensor.motion": "on", "switch.wall": "on"},
        logical_active=True,
    )
    stay = reduce_shadow_rule(
        config, state, _event("binary_sensor.motion", "on", "off", 0)
    )
    blocked = reduce_shadow_rule(
        config, stay.state, _event("switch.wall", "on", "off", 5)
    )
    assert _operations(blocked) == []
    assert blocked.effects[-1].kind is EffectKind.BLOCKED
    assert TimerName.STAY_MOTION.value in blocked.state.timers

    due = reduce_shadow_rule(config, blocked.state, AdvanceClock(10))
    assert _operations(due) == [Operation.TURN_OFF]


def test_active_motion_and_unknown_motion_block_unrelated_turn_off() -> None:
    config = _rule(
        turn_off_switch_off_entities=["switch.wall"],
        block_while_motion_active=True,
        blocking_motion_entities=["binary_sensor.motion"],
    )
    active = ShadowRuntimeState(
        entity_states={"binary_sensor.motion": "on"}, logical_active=True
    )
    blocked = reduce_shadow_rule(config, active, _event("switch.wall", "on", "off", 0))
    assert blocked.effects[-1].kind is EffectKind.BLOCKED
    assert "active" in blocked.effects[-1].reason

    unknown = ShadowRuntimeState(logical_active=True)
    failed_closed = reduce_shadow_rule(
        config, unknown, _event("switch.wall", "on", "off", 0)
    )
    assert failed_closed.effects[-1].kind is EffectKind.BLOCKED
    assert "unknown" in failed_closed.effects[-1].reason


def test_fresh_activation_cancels_applicable_pending_off_work() -> None:
    config = _rule(
        activation_switch_on_entities=["switch.activate"],
        all_motion_stay_entities=["binary_sensor.motion"],
        motion_stay={"seconds": 20},
        elapsed_turn_off={"seconds": 30},
    )
    state = ShadowRuntimeState(
        entity_states={"binary_sensor.motion": "on"}, logical_active=True
    )
    stay = reduce_shadow_rule(
        config, state, _event("binary_sensor.motion", "on", "off", 0)
    )
    activated = reduce_shadow_rule(
        config, stay.state, _event("switch.activate", "off", "on", 5)
    )

    assert TimerName.STAY_MOTION.value not in activated.state.timers
    assert activated.state.timers[TimerName.ELAPSED_OFF.value].deadline == 35
    assert [
        effect.timer_name
        for effect in activated.effects
        if effect.kind is EffectKind.TIMER_CANCEL
    ] == [TimerName.STAY_MOTION.value]


def test_accepted_turn_off_cancels_activation_before_scheduling_off_delay() -> None:
    config = _rule(
        turn_off_switch_off_entities=["switch.wall"],
        turn_off_delay={"seconds": 5},
    )
    activation = ShadowTimer(
        TimerName.ACTIVATION_DELAY,
        1,
        20,
        "motion",
        {"means": ["motion_active"]},
    )
    state = ShadowRuntimeState(
        entity_states={"switch.wall": "on"},
        timers={TimerName.ACTIVATION_DELAY.value: activation},
        timer_generations={TimerName.ACTIVATION_DELAY.value: 1},
        logical_active=True,
    )

    result = reduce_shadow_rule(config, state, _event("switch.wall", "on", "off", 1))

    assert TimerName.ACTIVATION_DELAY.value not in result.state.timers
    assert result.state.timers[TimerName.OFF_DELAY.value].deadline == 6
    assert [
        (effect.kind, effect.timer_name)
        for effect in result.effects
        if effect.kind in {EffectKind.TIMER_CANCEL, EffectKind.TIMER_SCHEDULE}
    ] == [
        (EffectKind.TIMER_CANCEL, TimerName.ACTIVATION_DELAY.value),
        (EffectKind.TIMER_SCHEDULE, TimerName.OFF_DELAY.value),
    ]


def test_terminal_turn_off_cancels_all_applicable_named_work() -> None:
    config = _rule(turn_off_switch_off_entities=["switch.wall"])
    timers = {
        name.value: ShadowTimer(name, 1, deadline, name.value)
        for name, deadline in (
            (TimerName.OFF_DELAY, 20),
            (TimerName.ELAPSED_OFF, 30),
            (TimerName.ACTIVATION_DELAY, 40),
        )
    }
    state = ShadowRuntimeState(
        entity_states={"switch.wall": "on"},
        timers=timers,
        timer_generations={name: 1 for name in timers},
        logical_active=True,
    )

    result = reduce_shadow_rule(config, state, _event("switch.wall", "on", "off", 1))

    assert result.state.timers == {}
    assert _operations(result) == [Operation.TURN_OFF]
    assert [
        effect.timer_name
        for effect in result.effects
        if effect.kind is EffectKind.TIMER_CANCEL
    ] == [
        TimerName.ACTIVATION_DELAY.value,
        TimerName.OFF_DELAY.value,
        TimerName.ELAPSED_OFF.value,
    ]
    later = reduce_shadow_rule(config, result.state, AdvanceClock(50))
    assert _operations(later) == []


def test_already_active_activation_refreshes_off_work_without_delayed_job() -> None:
    config = _rule(
        activation_switch_on_entities=["switch.activity"],
        activation_delay={"seconds": 5},
        elapsed_turn_off={"seconds": 30},
    )
    timers = {
        name.value: ShadowTimer(name, 1, deadline, name.value)
        for name, deadline in (
            (TimerName.OFF_DELAY, 20),
            (TimerName.GRACE_OFF, 25),
            (TimerName.STAY_MOTION, 30),
        )
    }
    state = ShadowRuntimeState(
        entity_states={"switch.activity": "off"},
        timers=timers,
        timer_generations={name: 1 for name in timers},
        logical_active=True,
        motion_stay_started_at=0,
    )

    result = reduce_shadow_rule(
        config, state, _event("switch.activity", "off", "on", 2)
    )

    assert set(result.state.timers) == {TimerName.ELAPSED_OFF.value}
    assert result.state.timers[TimerName.ELAPSED_OFF.value].deadline == 32
    assert TimerName.ACTIVATION_DELAY.value not in result.state.timers
    assert _operations(result) == []
    assert result.decisions[-1].operation is Operation.NONE
    assert "already logically active" in result.decisions[-1].reason


def test_already_off_turn_off_fails_closed_and_preserves_pending_work() -> None:
    config = _rule(turn_off_switch_off_entities=["switch.wall"])
    timers = {
        name.value: ShadowTimer(name, 1, deadline, name.value)
        for name, deadline in (
            (TimerName.ACTIVATION_DELAY, 20),
            (TimerName.ELAPSED_OFF, 30),
        )
    }
    state = ShadowRuntimeState(
        entity_states={"switch.wall": "on"},
        timers=timers,
        timer_generations={name: 1 for name in timers},
        logical_active=False,
    )

    result = reduce_shadow_rule(config, state, _event("switch.wall", "on", "off", 1))

    assert result.state.timers == state.timers
    assert result.state.timer_generations == state.timer_generations
    assert _operations(result) == []
    assert [effect.kind for effect in result.effects] == [EffectKind.BLOCKED]
    assert result.decisions[-1].operation is Operation.NONE
    assert "already logically inactive" in result.decisions[-1].reason


def test_do_not_activate_preserves_timers_while_motion_stay_can_form() -> None:
    config = _rule(
        do_not_activate=True,
        activation_switch_on_entities=["switch.activity"],
        all_motion_stay_entities=["binary_sensor.motion"],
        motion_stay={"seconds": 10},
        elapsed_turn_off={"seconds": 30},
        activation_delay={"seconds": 5},
    )
    state = ShadowRuntimeState(
        entity_states={"binary_sensor.motion": "on", "switch.activity": "off"}
    )
    stay = reduce_shadow_rule(
        config, state, _event("binary_sensor.motion", "on", "off", 0)
    )
    pending = stay.state.timers[TimerName.STAY_MOTION.value]

    rejected = reduce_shadow_rule(
        config, stay.state, _event("switch.activity", "off", "on", 1)
    )

    assert rejected.state.timers == {TimerName.STAY_MOTION.value: pending}
    assert TimerName.ELAPSED_OFF.value not in rejected.state.timers
    assert TimerName.ACTIVATION_DELAY.value not in rejected.state.timers
    assert rejected.effects[-1].kind is EffectKind.BLOCKED
    assert "disabled by configuration" in rejected.decisions[-1].reason


def test_inactive_vacancy_cleanup_targets_only_known_on_off_participants() -> None:
    config = _rule(
        controlled_entities=["light.a", "light.b"],
        off_entities=["light.a", "light.b"],
        turn_off_switch_off_entities=["switch.wall"],
        turn_off_even_if_partial=True,
    )
    state = ShadowRuntimeState(
        entity_states={
            "light.a": "on",
            "light.b": "off",
            "switch.wall": "on",
        }
    )
    result = reduce_shadow_rule(config, state, _event("switch.wall", "on", "off", 0))

    assert _operations(result) == [Operation.TURN_OFF]
    operation = next(
        effect for effect in result.effects if effect.kind is EffectKind.OPERATION
    )
    assert operation.targets == ("light.a",)
    assert "vacancy cleanup" in operation.reason


def test_vacancy_cleanup_fails_closed_for_unknown_or_no_known_on_target() -> None:
    config = _rule(
        controlled_entities=["light.a", "light.b"],
        off_entities=["light.a", "light.b"],
        turn_off_switch_off_entities=["switch.wall"],
        turn_off_even_if_partial=True,
    )
    unknown = ShadowRuntimeState(entity_states={"light.a": "on", "switch.wall": "on"})
    failed = reduce_shadow_rule(config, unknown, _event("switch.wall", "on", "off", 0))
    assert _operations(failed) == []
    assert failed.effects[-1].kind is EffectKind.BLOCKED
    assert "light.b" in failed.effects[-1].reason

    all_off = ShadowRuntimeState(
        entity_states={
            "light.a": "off",
            "light.b": "off",
            "switch.wall": "on",
        }
    )
    noop = reduce_shadow_rule(config, all_off, _event("switch.wall", "on", "off", 0))
    assert _operations(noop) == []
    assert "no known-on" in noop.effects[-1].reason


def test_turn_off_blocker_clear_does_not_replay_and_fresh_means_works() -> None:
    config = _rule(
        turn_off_switch_off_entities=["switch.wall"],
        turn_off_block_on_entities=["input_boolean.block"],
    )
    state = ShadowRuntimeState(
        entity_states={"switch.wall": "on", "input_boolean.block": "on"},
        logical_active=True,
    )
    blocked = reduce_shadow_rule(config, state, _event("switch.wall", "on", "off", 0))
    assert blocked.effects[-1].kind is EffectKind.BLOCKED
    assert TimerName.OFF_DELAY.value not in blocked.state.timers

    cleared = reduce_shadow_rule(
        config,
        blocked.state,
        _event("input_boolean.block", "on", "off", 1),
    )
    assert _operations(cleared) == []
    assert cleared.state.timers == {}

    reset = reduce_shadow_rule(
        config, cleared.state, _event("switch.wall", "off", "on", 2)
    )
    fresh = reduce_shadow_rule(
        config, reset.state, _event("switch.wall", "on", "off", 3)
    )
    assert _operations(fresh) == [Operation.TURN_OFF]


def test_missing_turn_off_blocker_fails_closed_before_delay_schedule() -> None:
    config = _rule(
        turn_off_switch_off_entities=["switch.wall"],
        turn_off_block_on_entities=["input_boolean.block"],
        turn_off_delay={"seconds": 5},
    )
    state = ShadowRuntimeState(entity_states={"switch.wall": "on"}, logical_active=True)
    result = reduce_shadow_rule(config, state, _event("switch.wall", "on", "off", 0))
    assert result.effects[-1].kind is EffectKind.BLOCKED
    assert "unknown" in result.effects[-1].reason
    assert TimerName.OFF_DELAY.value not in result.state.timers


def test_off_delay_rechecks_blocker_and_is_consumed_without_replay() -> None:
    config = _rule(
        turn_off_switch_off_entities=["switch.wall"],
        turn_off_block_on_entities=["input_boolean.block"],
        turn_off_delay={"seconds": 5},
    )
    state = ShadowRuntimeState(
        entity_states={"switch.wall": "on", "input_boolean.block": "off"},
        logical_active=True,
    )
    scheduled = reduce_shadow_rule(config, state, _event("switch.wall", "on", "off", 0))
    blocked = reduce_shadow_rule(
        config,
        scheduled.state,
        _event("input_boolean.block", "off", "on", 4),
    )
    due = reduce_shadow_rule(config, blocked.state, AdvanceClock(5))
    assert [effect.kind for effect in due.effects] == [
        EffectKind.TIMER_CONSUME,
        EffectKind.BLOCKED,
    ]
    assert TimerName.OFF_DELAY.value not in due.state.timers

    cleared = reduce_shadow_rule(
        config, due.state, _event("input_boolean.block", "on", "off", 6)
    )
    later = reduce_shadow_rule(config, cleared.state, AdvanceClock(20))
    assert _operations(later) == []

    reset = reduce_shadow_rule(
        config, later.state, _event("switch.wall", "off", "on", 21)
    )
    fresh = reduce_shadow_rule(
        dict(config, turn_off_delay={}),
        reset.state,
        _event("switch.wall", "on", "off", 22),
    )
    assert _operations(fresh) == [Operation.TURN_OFF]


def test_repeated_activation_delay_is_generation_guarded_and_provisional() -> None:
    config = _rule(
        activation_motion_entities=["binary_sensor.a", "binary_sensor.b"],
        activation_delay={"seconds": 5},
    )
    first = reduce_shadow_rule(
        config,
        ShadowRuntimeState(),
        _event("binary_sensor.a", "off", "on", 0),
    )
    old_generation = first.state.timers[TimerName.ACTIVATION_DELAY.value].generation
    replaced = reduce_shadow_rule(
        config, first.state, _event("binary_sensor.b", "off", "on", 1)
    )
    timer = replaced.state.timers[TimerName.ACTIVATION_DELAY.value]
    assert timer.deadline == 6
    assert timer.generation == old_generation + 1
    cancellation = next(
        effect
        for effect in replaced.effects
        if effect.kind is EffectKind.TIMER_CANCEL
        and effect.timer_name == TimerName.ACTIVATION_DELAY.value
    )
    assert cancellation.generation == old_generation
    timer_effects = [
        effect.kind
        for effect in replaced.effects
        if effect.timer_name == TimerName.ACTIVATION_DELAY.value
    ]
    assert timer_effects == [
        EffectKind.PROVISIONAL_POLICY,
        EffectKind.TIMER_CANCEL,
        EffectKind.TIMER_SCHEDULE,
    ]

    old_deadline = reduce_shadow_rule(config, replaced.state, AdvanceClock(5))
    assert _operations(old_deadline) == []
    new_deadline = reduce_shadow_rule(config, old_deadline.state, AdvanceClock(6))
    assert _operations(new_deadline) == [Operation.ACTIVATE]


def test_equal_time_policy_is_explicitly_provisional_and_timer_first() -> None:
    config = _rule(
        activation_motion_entities=["binary_sensor.motion"],
        activation_delay={"seconds": 5},
    )
    accepted = reduce_shadow_rule(
        config,
        ShadowRuntimeState(),
        _event("binary_sensor.motion", "off", "on", 0),
    )
    collision = reduce_shadow_rule(
        config,
        accepted.state,
        _event("binary_sensor.motion", "on", "off", 5),
    )
    assert collision.effects[0].kind is EffectKind.PROVISIONAL_POLICY
    assert _operations(collision) == [Operation.ACTIVATE]
    assert collision.state.entity_states["binary_sensor.motion"] == "off"


def test_internal_events_do_not_mutate_and_selected_unknown_is_recorded() -> None:
    config = _rule(activation_motion_entities=["binary_sensor.motion"])
    state = ShadowRuntimeState(entity_states={"binary_sensor.motion": "off"})
    internal = reduce_shadow_rule(
        config,
        state,
        _event("binary_sensor.motion", "off", "on", 0, internal=True),
    )
    assert internal.state.entity_states == state.entity_states
    assert _operations(internal) == []

    unknown = reduce_shadow_rule(
        config,
        state,
        CanonicalStateEvent("binary_sensor.motion", "off", "unknown", EXTERNAL, at=0),
    )
    assert unknown.state.entity_states == {"binary_sensor.motion": "unknown"}
    assert _operations(unknown) == []

    unrelated = reduce_shadow_rule(
        config,
        state,
        CanonicalStateEvent("switch.other", "on", "unknown", EXTERNAL, at=0),
    )
    assert unrelated.state.entity_states == state.entity_states


def test_unknown_selected_motion_cancels_stay_and_known_recovery_is_safe() -> None:
    config = _rule(
        activation_motion_entities=["binary_sensor.a"],
        all_motion_stay_entities=["binary_sensor.a", "binary_sensor.b"],
        motion_stay={"seconds": 5},
    )
    state = ShadowRuntimeState(
        entity_states={"binary_sensor.a": "off", "binary_sensor.b": "on"},
        logical_active=True,
    )
    pending = reduce_shadow_rule(
        config, state, _event("binary_sensor.b", "on", "off", 0)
    )
    assert TimerName.STAY_MOTION.value in pending.state.timers

    unavailable = reduce_shadow_rule(
        config,
        pending.state,
        CanonicalStateEvent("binary_sensor.a", "off", "unavailable", EXTERNAL, at=1),
    )
    assert unavailable.state.entity_states["binary_sensor.a"] == "unavailable"
    assert TimerName.STAY_MOTION.value not in unavailable.state.timers
    assert unavailable.state.motion_stay_started_at is None
    assert [effect.kind for effect in unavailable.effects] == [EffectKind.TIMER_CANCEL]
    assert _operations(unavailable) == []

    recovered = reduce_shadow_rule(
        config,
        unavailable.state,
        CanonicalStateEvent("binary_sensor.a", "unavailable", "off", EXTERNAL, at=2),
    )
    assert recovered.state.timers[TimerName.STAY_MOTION.value].deadline == 7
    assert _operations(recovered) == []
    assert all(
        decision.operation is not Operation.ACTIVATE for decision in recovered.decisions
    )


def test_unknown_motion_cannot_be_hidden_by_another_sensor_event() -> None:
    config = _rule(
        all_motion_stay_entities=["binary_sensor.a", "binary_sensor.b"],
        motion_stay={"seconds": 5},
    )
    state = ShadowRuntimeState(
        entity_states={"binary_sensor.a": "off", "binary_sensor.b": "on"},
        logical_active=True,
    )
    unknown = reduce_shadow_rule(
        config,
        state,
        CanonicalStateEvent("binary_sensor.a", "off", "unknown", EXTERNAL, at=0),
    )
    other_inactive = reduce_shadow_rule(
        config, unknown.state, _event("binary_sensor.b", "on", "off", 1)
    )
    assert TimerName.STAY_MOTION.value not in other_inactive.state.timers
    assert _operations(other_inactive) == []


def test_duration_supports_milliseconds_and_rejects_non_finite_values() -> None:
    assert duration_seconds({"milliseconds": 250}) == 0.25
    assert duration_seconds({"seconds": 1, "milliseconds": 5}) == 1.005
    assert duration_seconds({"milliseconds": -1}) == 0
    assert duration_seconds({"milliseconds": float("inf")}) == 0

    config = _rule(
        activation_motion_entities=["binary_sensor.motion"],
        activation_delay={"milliseconds": 125},
    )
    accepted = reduce_shadow_rule(
        config,
        ShadowRuntimeState(),
        _event("binary_sensor.motion", "off", "on", 10),
    )
    assert accepted.state.timers[TimerName.ACTIVATION_DELAY.value].deadline == 10.125
    early = reduce_shadow_rule(config, accepted.state, AdvanceClock(10.124))
    assert _operations(early) == []
    due = reduce_shadow_rule(config, early.state, AdvanceClock(10.125))
    assert _operations(due) == [Operation.ACTIVATE]


def test_same_deadline_timer_order_is_stable_and_marked_provisional() -> None:
    config = _rule()
    state = ShadowRuntimeState(
        timers={
            TimerName.OFF_DELAY.value: ShadowTimer(
                TimerName.OFF_DELAY,
                1,
                5,
                "switch_off",
                {"means": ["switch_off"]},
            ),
            TimerName.ACTIVATION_DELAY.value: ShadowTimer(
                TimerName.ACTIVATION_DELAY,
                1,
                5,
                "activation",
                {"means": ["motion_active"]},
            ),
        },
        timer_generations={
            TimerName.OFF_DELAY.value: 1,
            TimerName.ACTIVATION_DELAY.value: 1,
        },
    )
    result = reduce_shadow_rule(config, state, AdvanceClock(5))

    assert result.effects[0].kind is EffectKind.PROVISIONAL_POLICY
    consumed = [
        effect.timer_name
        for effect in result.effects
        if effect.kind is EffectKind.TIMER_CONSUME
    ]
    assert consumed == [
        TimerName.ACTIVATION_DELAY.value,
        TimerName.OFF_DELAY.value,
    ]
    assert [effect.order for effect in result.effects] == list(
        range(len(result.effects))
    )


def _reconcile_state() -> ShadowRuntimeState:
    elapsed = ShadowTimer(TimerName.ELAPSED_OFF, 1, 30, "elapsed")
    return ShadowRuntimeState(
        entity_states={"light.a": "on", "light.b": "on"},
        timers={TimerName.ELAPSED_OFF.value: elapsed},
        timer_generations={TimerName.ELAPSED_OFF.value: 1},
        logical_active=True,
    )


def test_all_off_reconciles_at_final_member_in_either_order() -> None:
    config = _rule(all_off_entities=["light.a", "light.b"])
    for first_id, second_id in (
        ("light.a", "light.b"),
        ("light.b", "light.a"),
    ):
        first = reduce_shadow_rule(
            config, _reconcile_state(), _event(first_id, "on", "off", 0)
        )
        assert first.state.logical_active is True
        assert TimerName.ELAPSED_OFF.value in first.state.timers
        assert all(
            effect.kind is not EffectKind.STATE_RECONCILE for effect in first.effects
        )

        second = reduce_shadow_rule(
            config, first.state, _event(second_id, "on", "off", 1)
        )
        assert second.state.logical_active is False
        assert TimerName.ELAPSED_OFF.value not in second.state.timers
        assert [effect.kind for effect in second.effects] == [
            EffectKind.TIMER_CANCEL,
            EffectKind.STATE_RECONCILE,
        ]
        assert _operations(second) == []
        reconcile = second.effects[-1]
        assert reconcile.targets == ()
        assert reconcile.operation is None


def test_internal_all_off_report_reconciles_before_recursion_suppression() -> None:
    config = _rule(all_off_entities=["light.a", "light.b"])
    state = _reconcile_state()
    state.entity_states["light.a"] = "off"
    result = reduce_shadow_rule(
        config,
        state,
        _event("light.b", "on", "off", 1, internal=True),
    )

    assert result.state.logical_active is False
    assert [effect.kind for effect in result.effects] == [
        EffectKind.TIMER_CANCEL,
        EffectKind.STATE_RECONCILE,
    ]
    assert _operations(result) == []
    assert "recursively" in result.decisions[-1].reason


def test_completed_all_off_reconciliation_cannot_also_activate() -> None:
    config = _rule(
        all_off_entities=["light.a", "light.b"],
        activation_switch_off_entities=["light.b"],
    )
    state = _reconcile_state()
    state.entity_states["light.a"] = "off"
    result = reduce_shadow_rule(config, state, _event("light.b", "on", "off", 1))

    assert result.state.logical_active is False
    assert _operations(result) == []
    assert result.effects[-1].kind is EffectKind.STATE_RECONCILE
    assert result.decisions[-1].operation is Operation.NONE


def test_all_off_unknown_or_incomplete_truth_fails_closed() -> None:
    config = _rule(all_off_entities=["light.a", "light.b"])
    state = _reconcile_state()
    state.entity_states["light.a"] = "off"
    unknown = reduce_shadow_rule(
        config,
        state,
        CanonicalStateEvent("light.b", "on", "unknown", EXTERNAL, at=1),
    )
    assert unknown.state.logical_active is True
    assert TimerName.ELAPSED_OFF.value in unknown.state.timers
    assert all(
        effect.kind is not EffectKind.STATE_RECONCILE for effect in unknown.effects
    )

    incomplete = _reconcile_state()
    incomplete.entity_states = {"light.a": "off"}
    missing = reduce_shadow_rule(
        config, incomplete, _event("sensor.unrelated", "off", "on", 1)
    )
    assert missing.state.logical_active is True
    assert TimerName.ELAPSED_OFF.value in missing.state.timers


def test_all_off_does_not_reconcile_while_activation_delay_is_pending() -> None:
    config = _rule(all_off_entities=["light.a", "light.b"])
    state = _reconcile_state()
    state.entity_states["light.a"] = "off"
    activation = ShadowTimer(TimerName.ACTIVATION_DELAY, 1, 10, "motion")
    state.timers[TimerName.ACTIVATION_DELAY.value] = activation
    state.timer_generations[TimerName.ACTIVATION_DELAY.value] = 1

    result = reduce_shadow_rule(config, state, _event("light.b", "on", "off", 1))
    assert result.state.logical_active is True
    assert TimerName.ELAPSED_OFF.value in result.state.timers
    assert TimerName.ACTIVATION_DELAY.value in result.state.timers
    assert all(
        effect.kind is not EffectKind.STATE_RECONCILE for effect in result.effects
    )

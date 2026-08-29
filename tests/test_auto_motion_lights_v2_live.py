"""Live passive-runtime contracts for Auto Motion Lights v2."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, Event, HomeAssistant, State
from homeassistant.exceptions import UnsupportedStorageVersionError

import custom_components.auto_motion_lights as integration
import custom_components.auto_motion_lights.runtime as runtime_module
from custom_components.auto_motion_lights import const
from custom_components.auto_motion_lights.commands import ArmValidationError
from custom_components.auto_motion_lights.drafts import config_revision
from custom_components.auto_motion_lights.engine import (
    CanonicalStateEvent,
    EffectKind,
    Operation,
    ShadowRuntimeState,
    ShadowTimer,
    TimerName,
)
from custom_components.auto_motion_lights.model import normalize_rule
from custom_components.auto_motion_lights.provenance import (
    OriginClass,
    classify_origin,
)
from custom_components.auto_motion_lights.runtime import (
    AutoMotionLightsRuntime,
    LiveShadowClock,
    LiveShadowRule,
    ShadowRule,
    canonical_attributes_from_state,
    canonical_event_from_ha,
    live_input_entities,
    live_report_entities,
)
from custom_components.auto_motion_lights.sensor import AutoMotionLightsShadowSensor
from tests.config_entry_helpers import install_config_entries

WALL_NOW = datetime(2026, 8, 29, 12, 30, tzinfo=UTC)
EXTERNAL = classify_origin(Context(), explicit_origin=OriginClass.PHYSICAL)


class _StoreStub:
    def __init__(self, loaded: object = None) -> None:
        self.loaded = loaded
        self.delayed: list[tuple[object, float]] = []
        self.saved: list[dict[str, object]] = []

    async def async_load(self):
        return self.loaded

    def async_delay_save(self, data_func, delay=0):
        self.delayed.append((data_func, delay))

    async def async_save(self, data):
        self.saved.append(data)


def _config(name: str, light: str, **updates: object) -> dict[str, object]:
    config: dict[str, object] = {
        const.CONF_NAME: name,
        const.CONF_CONTROLLED_ENTITIES: [light],
        const.CONF_ACTIVATE_ENTITIES: [light],
        const.CONF_OFF_ENTITIES: [light],
        const.CONF_TURN_OFF_DELAY: {},
    }
    config.update(updates)
    return config


def _entry(*rules: tuple[str, dict[str, object]]) -> ConfigEntry:
    return ConfigEntry(
        data={const.CONF_SHADOW_ONLY: True, const.CONF_COMMANDS_ENABLED: False},
        discovery_keys=MappingProxyType({}),
        domain=const.DOMAIN,
        entry_id="live-root",
        minor_version=1,
        options={},
        source="user",
        subentries_data=[
            {
                "subentry_id": f"sub-{rule_id}",
                "data": config,
                "subentry_type": const.SUBENTRY_TYPE_RULE,
                "title": str(config[const.CONF_NAME]),
                "unique_id": rule_id,
            }
            for rule_id, config in rules
        ],
        title=const.NAME,
        unique_id=const.ROOT_UNIQUE_ID,
        version=1,
    )


def _state_event(
    entity_id: str,
    old_state: str,
    new_state: str,
    *,
    old_attributes: dict[str, object] | None = None,
    new_attributes: dict[str, object] | None = None,
    context: Context | None = None,
) -> Event:
    return Event(
        "state_changed",
        {
            "entity_id": entity_id,
            "old_state": State(entity_id, old_state, old_attributes or {}),
            "new_state": State(
                entity_id, new_state, new_attributes or {}, context=context
            ),
        },
        context=context,
    )


def _canonical(at: float) -> CanonicalStateEvent:
    return CanonicalStateEvent("light.room", "off", "on", EXTERNAL, at=at)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(0, 0.0), (128, 12800 / 255), (255, 100.0)],
)
def test_brightness_conversion_uses_one_canonical_percentage(
    raw: object, expected: float
) -> None:
    attributes = canonical_attributes_from_state(
        State("light.room", "on", {"brightness": raw})
    )
    assert attributes.level_pct == pytest.approx(expected)


@pytest.mark.parametrize("raw", [None, True, "128", -1, 256, float("nan")])
def test_malformed_brightness_fails_closed(raw: object) -> None:
    attributes = canonical_attributes_from_state(
        State("light.room", "on", {"brightness": raw})
    )
    assert attributes.level_pct is None


def test_live_event_conversion_is_typed_and_never_guesses_physical() -> None:
    unknown = canonical_event_from_ha(
        _state_event(
            "light.room",
            "on",
            "on",
            old_attributes={"brightness": 100},
            new_attributes={"brightness": 150},
        ),
        at=4.5,
    )
    user_context = canonical_event_from_ha(
        _state_event(
            "light.room",
            "on",
            "on",
            old_attributes={"brightness": 100},
            new_attributes={"brightness": 150},
            context=Context(user_id="dashboard-user"),
        ),
        at=5,
    )

    assert unknown is not None
    assert unknown.event_kind == "level_changed"
    assert unknown.at == 4.5
    assert unknown.origin.origin_class is OriginClass.UNKNOWN
    assert unknown.old_attributes.level_pct == pytest.approx(10000 / 255)
    assert user_context is not None
    assert user_context.origin.origin_class is OriginClass.UNKNOWN
    assert user_context.origin.confidence.value == "derived"
    assert user_context.origin.evidence == ("user context observed; source not proven",)


def test_non_state_or_malformed_events_are_not_canonicalized() -> None:
    assert canonical_event_from_ha(Event("other", {}), at=0) is None
    assert (
        canonical_event_from_ha(
            Event("state_changed", {"entity_id": "light.room", "new_state": {}}),
            at=0,
        )
        is None
    )


def test_reported_event_uses_current_event_context_not_stale_state_context() -> None:
    state = State("sensor.lux", "20", context=Context(user_id="stale-user"))
    canonical = canonical_event_from_ha(
        Event(
            "state_reported",
            {"entity_id": "sensor.lux", "new_state": state},
            context=Context(parent_id="current-parent"),
        ),
        at=1,
    )

    assert canonical is not None
    assert canonical.origin.origin_class is OriginClass.UNKNOWN
    assert canonical.origin.confidence.value == "derived"
    assert canonical.origin.evidence == ("parent context observed; source not proven",)


def test_changed_event_uses_event_context_not_conflicting_state_context() -> None:
    old = State("light.room", "off")
    new = State("light.room", "on", context=Context(user_id="stale-user"))
    canonical = canonical_event_from_ha(
        Event(
            "state_changed",
            {"entity_id": "light.room", "old_state": old, "new_state": new},
            context=Context(parent_id="current-parent"),
        ),
        at=1,
    )

    assert canonical is not None
    assert canonical.origin.origin_class is OriginClass.UNKNOWN
    assert canonical.origin.confidence.value == "derived"
    assert canonical.origin.evidence == ("parent context observed; source not proven",)


def test_live_entity_union_includes_illuminance_but_not_custom_triggers() -> None:
    config = _config(
        "Kitchen",
        "light.kitchen",
        activation_motion_entities=["binary_sensor.motion"],
        activation_illuminance_entities=["sensor.lux"],
        activation_triggers=[{"platform": "event", "event_type": "custom"}],
        turn_off_block_on_entities=["switch.blocker"],
        all_off_entities=["input_boolean.all_off"],
    )

    assert live_input_entities(config) == (
        "binary_sensor.motion",
        "input_boolean.all_off",
        "light.kitchen",
        "sensor.lux",
        "switch.blocker",
    )
    assert live_report_entities(config) == ("light.kitchen", "sensor.lux")


def test_illuminance_conversion_is_strict_and_typed() -> None:
    assert (
        canonical_attributes_from_state(State("sensor.lux", "12.5")).illuminance_lux
        == 12.5
    )
    for value in ("unknown", "unavailable", "nan", "-1", "not-a-number"):
        assert (
            canonical_attributes_from_state(State("sensor.lux", value)).illuminance_lux
            is None
        )


def test_clock_is_relative_finite_and_nondecreasing() -> None:
    current = [100.0]
    clock = LiveShadowClock(lambda: current[0], origin=100.0)

    current[0] = 104.25
    assert clock.now() == 4.25
    current[0] = 102.0
    assert clock.now() == 4.25
    current[0] = float("nan")
    assert clock.now() == 4.25


@pytest.mark.asyncio
async def test_startup_seeds_truth_and_registers_one_indexed_listener(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    hass.states.async_set("light.a", "on")
    hass.states.async_set("light.b", "off")
    hass.states.async_set("binary_sensor.shared", "off")
    entry = _entry(
        (
            "a",
            _config(
                "A",
                "light.a",
                activation_motion_entities=["binary_sensor.shared"],
            ),
        ),
        (
            "b",
            _config(
                "B",
                "light.b",
                turn_off_motion_entities=["binary_sensor.shared"],
            ),
        ),
    )
    await install_config_entries(hass, [entry])
    captured: list[tuple[list[str], object]] = []
    unsubscribe = Mock()

    def track(_hass, entities, listener):
        captured.append((list(entities), listener))
        return unsubscribe

    monkeypatch.setattr(runtime_module, "async_track_state_change_event", track)
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry)

    assert runtime.rules["a"].state.entity_states == {
        "binary_sensor.shared": "off",
        "light.a": "on",
    }
    assert runtime.rules["a"].state.logical_active is False
    assert runtime.rules["a"].recent_records(10) == []
    runtime.start()
    runtime.start()
    assert len(captured) == 1
    assert captured[0][0] == ["binary_sensor.shared", "light.a", "light.b"]
    runtime.stop()
    runtime.stop()
    unsubscribe.assert_called_once_with()


@pytest.mark.asyncio
async def test_state_report_subscription_is_filtered_and_cleanup_is_idempotent(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(
        (
            "room",
            _config(
                "Room",
                "light.room",
                activation_motion_entities=["binary_sensor.motion"],
                activation_illuminance_entities=["sensor.lux_a"],
                turn_off_illuminance_entities=["sensor.lux_b"],
            ),
        )
    )
    await install_config_entries(hass, [entry])
    state_calls: list[tuple[list[str], object]] = []
    report_calls: list[tuple[list[str], object]] = []
    unsubscribe_state = Mock()
    unsubscribe_report = Mock()

    def track_state(_hass, entities, action):
        state_calls.append((list(entities), action))
        return unsubscribe_state

    def track_report(_hass, entities, action):
        report_calls.append((list(entities), action))
        return unsubscribe_report

    monkeypatch.setattr(runtime_module, "async_track_state_change_event", track_state)
    monkeypatch.setattr(runtime_module, "async_track_state_report_event", track_report)
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry)
    runtime.start()
    runtime.start()

    assert state_calls[0][0] == [
        "binary_sensor.motion",
        "light.room",
        "sensor.lux_a",
        "sensor.lux_b",
    ]
    assert report_calls[0][0] == ["light.room", "sensor.lux_a", "sensor.lux_b"]
    runtime.stop()
    runtime.stop()
    unsubscribe_state.assert_called_once_with()
    unsubscribe_report.assert_called_once_with()


@pytest.mark.asyncio
async def test_same_value_illuminance_report_is_inert_and_conservative(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    lux = "sensor.lux"
    entry = _entry(
        (
            "room",
            _config(
                "Room",
                "light.room",
                activation_illuminance_entities=[lux],
            ),
        )
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    services = AsyncMock()
    monkeypatch.setattr(type(hass.services), "async_call", services)
    state = State(lux, "20")

    runtime._handle_state_reported(
        Event("state_reported", {"entity_id": lux, "new_state": state})
    )

    record = runtime.recent_records(1)[0]
    assert record["event"]["event_kind"] == "state_reported"
    assert record["event"]["old_state"] == "20"
    assert record["event"]["new_state"] == "20"
    assert record["event"]["old_illuminance_lux"] == 20
    assert record["event"]["new_illuminance_lux"] == 20
    assert record["event"]["origin"] == "unknown"
    assert record["decisions"][-1]["operation"] == Operation.NONE
    assert all(
        effect["kind"] == EffectKind.PROVISIONAL_POLICY for effect in record["effects"]
    )
    services.assert_not_awaited()


@pytest.mark.asyncio
async def test_pinned_ha_same_value_update_reaches_keyed_report_listener(
    hass: HomeAssistant,
) -> None:
    lux = "sensor.lux"
    hass.states.async_set(lux, "20")
    entry = _entry(
        (
            "room",
            _config(
                "Room",
                "light.room",
                activation_illuminance_entities=[lux],
            ),
        )
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    runtime.start()

    hass.states.async_set(lux, "20")
    await hass.async_block_till_done()

    records = runtime.recent_records(10)
    assert len(records) == 1
    assert records[0]["event"]["event_kind"] == "state_reported"
    assert all(
        effect["kind"] == EffectKind.PROVISIONAL_POLICY
        for effect in records[0]["effects"]
    )
    runtime.stop()


@pytest.mark.asyncio
async def test_reported_payloads_fail_closed_and_do_not_duplicate_effects(
    hass: HomeAssistant,
) -> None:
    lux = "sensor.lux"
    entry = _entry(
        (
            "room",
            _config(
                "Room",
                "light.room",
                activation_illuminance_entities=[lux],
            ),
        )
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)

    runtime._handle_state_reported(
        Event(
            "state_reported",
            {"entity_id": lux, "new_state": {"state": "20"}},
        )
    )
    runtime._handle_state_reported(
        Event(
            "state_reported",
            {
                "entity_id": "sensor.not_selected",
                "new_state": State("sensor.not_selected", "20"),
            },
        )
    )
    assert runtime.recent_records(10) == []

    runtime._handle_state_changed(
        Event(
            "state_changed",
            {
                "entity_id": lux,
                "old_state": State(lux, "20"),
                "new_state": State(lux, "30"),
            },
        )
    )
    runtime._handle_state_reported(
        Event(
            "state_reported",
            {"entity_id": lux, "new_state": State(lux, "30")},
        )
    )
    runtime._handle_state_reported(
        Event(
            "state_reported",
            {"entity_id": lux, "new_state": State(lux, "unknown")},
        )
    )

    records = runtime.recent_records(10)
    assert [record["event"]["event_kind"] for record in records] == [
        "state_changed",
        "state_reported",
        "state_reported",
    ]
    assert not any(
        effect["kind"] == EffectKind.OPERATION
        for record in records
        for effect in record["effects"]
    )
    assert records[-1]["decisions"][-1]["reason"] == (
        "unknown or unavailable reports fail closed"
    )


@pytest.mark.asyncio
async def test_live_lux_threshold_sequence_has_two_operations_and_no_services(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    lux = "sensor.lux"
    entry = _entry(
        (
            "room",
            _config(
                "Room",
                "light.room",
                activation_illuminance_entities=[lux],
                activation_illuminance_below=50,
                turn_off_illuminance_entities=[lux],
                turn_off_illuminance_above=80,
            ),
        )
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    services = AsyncMock()
    monkeypatch.setattr(type(hass.services), "async_call", services)

    runtime._handle_state_changed(
        Event(
            "state_changed",
            {
                "entity_id": lux,
                "old_state": State(lux, "20"),
                "new_state": State(lux, "49"),
            },
        )
    )
    for value in (49, 49):
        runtime._handle_state_reported(
            Event(
                "state_reported",
                {"entity_id": lux, "new_state": State(lux, str(value))},
            )
        )
    for old, new in ((49, 60), (60, 81)):
        runtime._handle_state_changed(
            Event(
                "state_changed",
                {
                    "entity_id": lux,
                    "old_state": State(lux, str(old)),
                    "new_state": State(lux, str(new)),
                },
            )
        )
    runtime._handle_state_reported(
        Event(
            "state_reported",
            {"entity_id": lux, "new_state": State(lux, "81")},
        )
    )

    records = runtime.recent_records(10)
    operations = [
        effect["operation"]
        for record in records
        for effect in record["effects"]
        if effect["kind"] == EffectKind.OPERATION
    ]
    assert operations == [Operation.ACTIVATE, Operation.TURN_OFF]
    assert [record["event"]["new_illuminance_lux"] for record in records] == [
        49,
        49,
        49,
        60,
        81,
        81,
    ]
    services.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_event_reduces_isolated_rules_and_never_calls_services(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    motion = "binary_sensor.shared"
    entry = _entry(
        ("a", _config("A", "light.a", activation_motion_entities=[motion])),
        ("b", _config("B", "light.b", activation_motion_entities=[motion])),
    )
    await install_config_entries(hass, [entry])
    current = [10.0]
    clock = LiveShadowClock(lambda: current[0], origin=10.0)
    runtime = AutoMotionLightsRuntime.from_entry(
        hass, entry, clock=clock, wall_now=lambda: WALL_NOW
    )
    services = AsyncMock()
    monkeypatch.setattr(type(hass.services), "async_call", services)

    runtime._handle_state_changed(_state_event(motion, "off", "on"))

    records = runtime.recent_records(10)
    assert [record["sequence"] for record in records] == [1, 2]
    assert records[0]["event_id"] == records[1]["event_id"]
    assert [record["rule_id"] for record in records] == ["a", "b"]
    assert all(
        record["effects_suppressed"] and not record["commands_enabled"]
        for record in records
    )
    assert all(
        record["effects"][-1]["operation"] == Operation.ACTIVATE for record in records
    )
    assert runtime.rules["a"].state is not runtime.rules["b"].state
    services.assert_not_awaited()


@pytest.mark.asyncio
async def test_registered_listener_observes_real_home_assistant_state_edges(
    hass: HomeAssistant,
) -> None:
    motion = "binary_sensor.motion"
    hass.states.async_set(motion, "off")
    entry = _entry(
        ("room", _config("Room", "light.room", activation_motion_entities=[motion]))
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry)
    runtime.start()

    hass.states.async_set(motion, "on")
    await hass.async_block_till_done()

    records = runtime.recent_records(10)
    assert len(records) == 1
    assert records[0]["event"]["entity_id"] == motion
    assert records[0]["decisions"][-1]["operation"] == Operation.ACTIVATE

    runtime.stop()
    hass.states.async_set(motion, "off")
    await hass.async_block_till_done()
    assert len(runtime.recent_records(10)) == 1


@pytest.mark.asyncio
async def test_later_event_can_consume_deadline_before_pending_callback_runs(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    motion = "binary_sensor.motion"
    entry = _entry(
        (
            "room",
            _config(
                "Room",
                "light.room",
                activation_motion_entities=[motion],
                activation_delay={"seconds": 5},
            ),
        )
    )
    await install_config_entries(hass, [entry])
    current = [50.0]
    clock = LiveShadowClock(lambda: current[0], origin=50.0)
    runtime = AutoMotionLightsRuntime.from_entry(
        hass, entry, clock=clock, wall_now=lambda: WALL_NOW
    )
    services = AsyncMock()
    monkeypatch.setattr(type(hass.services), "async_call", services)

    runtime._handle_state_changed(_state_event(motion, "off", "on"))
    first = runtime.recent_records(1)[0]
    assert first["runtime_state"]["pending_timers"][0]["deadline"] == 5
    assert runtime.summary_payload()["autonomous_timers"] is True

    current[0] = 60.0
    runtime._handle_state_changed(_state_event("light.room", "off", "off"))
    second = runtime.recent_records(1)[0]

    assert second["reducer_at"] == 10
    assert second["due_lateness"] == (
        {
            "timer_name": "activation_delay",
            "deadline": 5.0,
            "observed_late_by": 5.0,
        },
    )
    kinds = [effect["kind"] for effect in second["effects"]]
    assert EffectKind.TIMER_CONSUME in kinds
    assert EffectKind.OPERATION in kinds
    services.assert_not_awaited()


@pytest.mark.asyncio
async def test_autonomous_deadline_advances_shadow_reducer_without_services(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    motion = "binary_sensor.motion"
    entry = _entry(
        (
            "room",
            _config(
                "Room",
                "light.room",
                activation_motion_entities=[motion],
                activation_delay={"seconds": 5},
            ),
        )
    )
    await install_config_entries(hass, [entry])
    current = [50.0]
    runtime = AutoMotionLightsRuntime.from_entry(
        hass,
        entry,
        clock=LiveShadowClock(lambda: current[0], origin=50.0),
        wall_now=lambda: WALL_NOW,
    )
    scheduled: list[tuple[float, object, Mock]] = []

    def call_later(_hass, delay, action):
        cancel = Mock()
        scheduled.append((delay, action, cancel))
        return cancel

    monkeypatch.setattr(runtime_module, "async_call_later", call_later)
    services = AsyncMock()
    monkeypatch.setattr(type(hass.services), "async_call", services)

    runtime._handle_state_changed(_state_event(motion, "off", "on"))
    assert scheduled[0][0] == 5
    current[0] = 55.0
    scheduled[0][1](WALL_NOW)

    records = runtime.recent_records(10)
    assert [record["event"]["input_kind"] for record in records] == [
        "state_event",
        "timer_tick",
    ]
    timer_record = records[-1]
    assert timer_record["event_id"] == f"{entry.entry_id}:timer:1"
    assert timer_record["event"] == {
        "input_kind": "timer_tick",
        "at": 5.0,
        "entity_id": None,
        "old_state": None,
        "new_state": None,
        "event_kind": "timer_tick",
        "old_level_pct": None,
        "new_level_pct": None,
        "origin": "controller",
        "origin_confidence": "explicit",
        "origin_evidence": ["Auto Motion Lights shadow timer callback"],
        "timer_name": "activation_delay",
        "generation": 1,
        "deadline": 5.0,
    }
    assert timer_record["autonomous_timers"] is True
    assert timer_record["timer_mode"] == "autonomous_shadow"
    assert timer_record["effects"][-1]["operation"] == Operation.ACTIVATE
    assert runtime.rules["room"].state.timers == {}
    services.assert_not_awaited()


@pytest.mark.asyncio
async def test_replaced_timer_callback_is_stale_and_rule_schedules_are_isolated(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    motion = "binary_sensor.shared"
    entry = _entry(
        (
            "a",
            _config(
                "A",
                "light.a",
                activation_motion_entities=[motion],
                activation_delay={"seconds": 5},
            ),
        ),
        (
            "b",
            _config(
                "B",
                "light.b",
                activation_motion_entities=[motion],
                activation_delay={"seconds": 8},
            ),
        ),
    )
    await install_config_entries(hass, [entry])
    current = [10.0]
    runtime = AutoMotionLightsRuntime.from_entry(
        hass,
        entry,
        clock=LiveShadowClock(lambda: current[0], origin=10.0),
        wall_now=lambda: WALL_NOW,
    )
    scheduled: list[dict[str, object]] = []

    def call_later(_hass, delay, action):
        row = {"delay": delay, "action": action, "cancel": Mock()}
        scheduled.append(row)
        return row["cancel"]

    monkeypatch.setattr(runtime_module, "async_call_later", call_later)

    runtime._handle_state_changed(_state_event(motion, "off", "on"))
    assert [row["delay"] for row in scheduled] == [5, 8]

    current[0] = 15.0
    scheduled[0]["action"](WALL_NOW)
    assert len(runtime.rules["a"].recent_records(10)) == 2
    assert len(runtime.rules["b"].recent_records(10)) == 1
    assert "activation_delay" in runtime.rules["b"].state.timers

    runtime.stop()
    assert scheduled[1]["cancel"].call_count == 1
    before = len(runtime.recent_records(10))
    scheduled[1]["action"](WALL_NOW)
    assert len(runtime.recent_records(10)) == before


@pytest.mark.asyncio
async def test_named_timer_generation_replacement_cancels_and_guards_old_callback(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])
    current = [100.0]
    runtime = AutoMotionLightsRuntime.from_entry(
        hass,
        entry,
        clock=LiveShadowClock(lambda: current[0], origin=100.0),
        wall_now=lambda: WALL_NOW,
    )
    scheduled: list[tuple[object, Mock]] = []

    def call_later(_hass, _delay, action):
        cancel = Mock()
        scheduled.append((action, cancel))
        return cancel

    monkeypatch.setattr(runtime_module, "async_call_later", call_later)
    rule = runtime.rules["room"]
    rule.state.timers[TimerName.OFF_DELAY.value] = ShadowTimer(
        TimerName.OFF_DELAY, 1, 5, "motion", {"means": ["motion_inactive"]}
    )
    runtime._reschedule_rule(rule)
    old_action, old_cancel = scheduled[-1]

    rule.state.timers[TimerName.OFF_DELAY.value] = ShadowTimer(
        TimerName.OFF_DELAY, 2, 6, "motion", {"means": ["motion_inactive"]}
    )
    runtime._reschedule_rule(rule)
    new_action, _new_cancel = scheduled[-1]
    old_cancel.assert_called_once_with()

    old_action(WALL_NOW)
    assert rule.recent_records(10) == []
    current[0] = 106.0
    new_action(WALL_NOW)
    assert rule.recent_records(1)[0]["event"]["generation"] == 2


def test_rule_history_is_bounded_json_safe_and_observable() -> None:
    rule = ShadowRule("sub", "room", _config("Room", "light.room"))
    live = LiveShadowRule(rule, ShadowRuntimeState(), history_limit=2)
    observed = Mock()
    live.add_observer(observed)

    for sequence in range(1, 4):
        live.reduce(
            _canonical(float(sequence)),
            sequence=sequence,
            event_id=f"event-{sequence}",
            observed_at=WALL_NOW.isoformat(),
        )

    summary = live.summary_payload()
    records = live.recent_records(10)
    assert [record["sequence"] for record in records] == [2, 3]
    assert summary["total_records"] == 3
    assert summary["retained_records"] == 2
    assert summary["dropped_records"] == 1
    json.dumps(records)
    assert observed.call_count == 3

    live.stop()
    live.stop()
    assert (
        live.reduce(
            _canonical(4),
            sequence=4,
            event_id="event-4",
            observed_at=WALL_NOW.isoformat(),
        )
        is None
    )
    assert observed.call_count == 3


def test_live_sensor_exposes_only_bounded_runtime_summary() -> None:
    rule = ShadowRule("sub", "room", normalize_rule(_config("Room", "light.room")))
    live = LiveShadowRule(rule, ShadowRuntimeState())
    live.reduce(
        _canonical(1),
        sequence=1,
        event_id="event-1",
        observed_at=WALL_NOW.isoformat(),
    )
    sensor = AutoMotionLightsShadowSensor(live)

    attributes = sensor.extra_state_attributes
    assert sensor.native_value == "shadow_only"
    assert attributes["timer_mode"] == "autonomous_shadow"
    assert attributes["autonomous_timers"] is True
    assert attributes["last_event_id"] == "event-1"
    assert attributes["effects_suppressed"] is True
    assert attributes["commands_enabled"] is False
    assert attributes["command_pilot_armed"] is False
    assert "entity_states" not in attributes["runtime_state"]


def test_runtime_revision_matches_rule_api_revision() -> None:
    normalized = normalize_rule(_config("Room", "light.room"))
    assert runtime_module._config_revision(normalized) == config_revision(normalized)


@pytest.mark.asyncio
async def test_clean_reload_restores_allowlisted_state_and_absolute_timer(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set("light.room", "on")
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])
    first = AutoMotionLightsRuntime.from_entry(
        hass,
        entry,
        clock=LiveShadowClock(lambda: 100.0, origin=100.0),
        wall_now=lambda: WALL_NOW,
    )
    first.rules["room"].reduce(
        _canonical(1),
        sequence=1,
        event_id="event-1",
        observed_at=WALL_NOW.isoformat(),
    )
    state = first.rules["room"].state
    state.logical_active = True
    state.manual_off_latched = True
    state.manual_level_override_latched = True
    state.paused = True
    state.activation_disabled = True
    state.off_disabled = True
    state.timer_generations = {TimerName.OFF_DELAY.value: 4}
    state.timers = {
        TimerName.OFF_DELAY.value: ShadowTimer(
            TimerName.OFF_DELAY,
            4,
            10,
            "motion_inactive",
            {"means": ["motion_inactive"]},
        )
    }
    payload = first._storage_payload()
    assert set(payload) == {"runtime_schema", "saved_at", "rules"}
    assert "entity_states" not in repr(payload)
    assert "event_id" not in repr(payload)
    assert "origin" not in repr(payload)
    assert "history" not in repr(payload)

    second = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        clock=LiveShadowClock(lambda: 200.0, origin=200.0),
        wall_now=lambda: WALL_NOW + timedelta(seconds=2),
        store=_StoreStub(payload),  # type: ignore[arg-type]
    )

    assert second.rules["room"].state.entity_states["light.room"] == "on"
    assert second.rules["room"].state.logical_active is True
    assert second.rules["room"].state.manual_off_latched is True
    assert second.rules["room"].state.manual_level_override_latched is True
    assert second.rules["room"].state.paused is False
    assert second.rules["room"].state.activation_disabled is False
    assert second.rules["room"].state.off_disabled is False
    timer = second.rules["room"].state.timers[TimerName.OFF_DELAY.value]
    assert timer.deadline == 8
    assert timer.generation == 4
    assert second.rules["room"].recent_records(10) == []
    assert second.restore_status["rules"][0]["status"] == "restored"


@pytest.mark.asyncio
async def test_restore_mismatch_and_malformed_rule_fail_cold_independently(
    hass: HomeAssistant,
) -> None:
    entry = _entry(
        ("a", _config("A", "light.a")),
        ("b", _config("B", "light.b")),
        ("c", _config("C", "light.c")),
    )
    await install_config_entries(hass, [entry])
    first = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    for rule in first.rules.values():
        rule.state.logical_active = True
        rule.state.manual_off_latched = True
    payload = first._storage_payload()
    payload["rules"][1]["config_revision"] = "0" * 64
    payload["rules"][2]["timers"] = [
        {
            "name": "off_delay",
            "generation": 1,
            "deadline": WALL_NOW.isoformat(),
            "source": "motion_inactive",
            "payload": {"means": ["not_a_reducer_mean"]},
        }
    ]

    restored = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=_StoreStub(payload),  # type: ignore[arg-type]
    )

    assert restored.rules["a"].state.logical_active is True
    assert restored.rules["b"].state.logical_active is False
    assert restored.rules["c"].state.logical_active is False
    assert [row["status"] for row in restored.restore_status["rules"]] == [
        "restored",
        "cold_revision_mismatch",
        "cold_malformed_rule",
    ]


@pytest.mark.asyncio
async def test_restore_reconciles_current_all_off_and_validates_stay_truth(
    hass: HomeAssistant,
) -> None:
    stay = "binary_sensor.stay"
    all_off = "input_boolean.all_off"
    hass.states.async_set(stay, "off")
    hass.states.async_set(all_off, "off")
    entry = _entry(
        (
            "room",
            _config(
                "Room",
                "light.room",
                all_motion_stay_entities=[stay],
                all_off_entities=[all_off],
            ),
        )
    )
    await install_config_entries(hass, [entry])
    first = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    state = first.rules["room"].state
    state.logical_active = True
    state.manual_off_latched = True
    state.manual_level_override_latched = True
    state.motion_stay_started_at = -10
    state.timer_generations = {"elapsed_off": 2, "stay_motion": 3}
    state.timers = {
        "elapsed_off": ShadowTimer(TimerName.ELAPSED_OFF, 2, 20, "elapsed", {}),
        "stay_motion": ShadowTimer(TimerName.STAY_MOTION, 3, 30, "motion_stay", {}),
    }
    payload = first._storage_payload()

    restored = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=_StoreStub(payload),  # type: ignore[arg-type]
    )
    restored_state = restored.rules["room"].state
    assert restored_state.logical_active is False
    assert restored_state.manual_off_latched is True
    assert restored_state.manual_level_override_latched is False
    assert "elapsed_off" not in restored_state.timers
    assert "stay_motion" in restored_state.timers
    assert restored_state.motion_stay_started_at == pytest.approx(-10, abs=0.01)

    hass.states.async_set(stay, "unknown")
    unknown_motion = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=_StoreStub(payload),  # type: ignore[arg-type]
    )
    assert "stay_motion" not in unknown_motion.rules["room"].state.timers
    assert unknown_motion.rules["room"].state.motion_stay_started_at is None

    hass.states.async_set(stay, "off")
    payload["rules"][0]["motion_stay_started_at"] = (
        WALL_NOW + timedelta(seconds=1)
    ).isoformat()
    future_start = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=_StoreStub(payload),  # type: ignore[arg-type]
    )
    assert future_start.rules["room"].state.motion_stay_started_at is None
    assert "stay_motion" not in future_start.rules["room"].state.timers
    assert future_start.restore_status["rules"][0]["timer_discard_reason"] == (
        "future_stay_start"
    )


@pytest.mark.asyncio
async def test_post_load_entity_reseed_observes_state_change_during_storage_io(
    hass: HomeAssistant,
) -> None:
    all_off = "input_boolean.all_off"
    hass.states.async_set(all_off, "on")
    entry = _entry(
        (
            "room",
            _config("Room", "light.room", all_off_entities=[all_off]),
        )
    )
    await install_config_entries(hass, [entry])
    first = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    first.rules["room"].state.logical_active = True
    payload = first._storage_payload()

    class StateChangingStore(_StoreStub):
        async def async_load(self):
            hass.states.async_set(all_off, "off")
            return self.loaded

    restored = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=StateChangingStore(payload),  # type: ignore[arg-type]
    )

    assert restored.rules["room"].state.entity_states[all_off] == "off"
    assert restored.rules["room"].state.logical_active is False


@pytest.mark.asyncio
async def test_pending_activation_delay_prevents_boot_all_off_reconciliation(
    hass: HomeAssistant,
) -> None:
    all_off = "input_boolean.all_off"
    hass.states.async_set(all_off, "off")
    entry = _entry(
        (
            "room",
            _config("Room", "light.room", all_off_entities=[all_off]),
        )
    )
    await install_config_entries(hass, [entry])
    first = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    state = first.rules["room"].state
    state.logical_active = True
    state.manual_level_override_latched = True
    state.timer_generations = {"activation_delay": 2}
    state.timers = {
        "activation_delay": ShadowTimer(
            TimerName.ACTIVATION_DELAY,
            2,
            10,
            "activation",
            {"means": ["motion_active"]},
        )
    }
    payload = first._storage_payload()

    restored = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=_StoreStub(payload),  # type: ignore[arg-type]
    )
    restored_state = restored.rules["room"].state
    assert restored_state.logical_active is True
    assert restored_state.manual_level_override_latched is True
    assert "activation_delay" in restored_state.timers


@pytest.mark.parametrize(
    ("name", "source", "means"),
    [
        ("activation_delay", "activation", []),
        ("activation_delay", "motion_active", ["motion_active"]),
        ("off_delay", "motion_inactive", ["contact_open"]),
        ("off_delay", "contact_closed", ["motion_inactive", "contact_closed"]),
        ("elapsed_off", "elapsed", ["elapsed"]),
        ("stay_motion", "motion_stay", ["motion_stay"]),
        ("grace_off", "grace", []),
    ],
)
@pytest.mark.asyncio
async def test_incompatible_persisted_timer_contract_fails_rule_cold(
    hass: HomeAssistant, name: str, source: str, means: list[str]
) -> None:
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])
    first = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    payload = first._storage_payload()
    payload["rules"][0]["logical_active"] = True
    payload["rules"][0]["timer_generations"] = {name: 1}
    payload["rules"][0]["timers"] = [
        {
            "name": name,
            "generation": 1,
            "deadline": (WALL_NOW + timedelta(seconds=10)).isoformat(),
            "source": source,
            "payload": {"means": means} if means else {},
        }
    ]

    restored = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=_StoreStub(payload),  # type: ignore[arg-type]
    )

    assert restored.rules["room"].state.logical_active is False
    assert restored.rules["room"].state.timers == {}
    assert restored.restore_status["rules"][0]["status"] == "cold_malformed_rule"


@pytest.mark.parametrize("means", ["elapsed", "motion_stay", "illuminance_high"])
@pytest.mark.asyncio
async def test_off_delay_accepts_valid_elapsed_and_stay_chaining(
    hass: HomeAssistant, means: str
) -> None:
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])
    first = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    first.rules["room"].state.timer_generations = {"off_delay": 1}
    first.rules["room"].state.timers = {
        "off_delay": ShadowTimer(
            TimerName.OFF_DELAY,
            1,
            10,
            means,
            {"means": [means]},
        )
    }
    payload = first._storage_payload()

    restored = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=_StoreStub(payload),  # type: ignore[arg-type]
    )

    timer = restored.rules["room"].state.timers["off_delay"]
    assert timer.source == means
    assert timer.payload == {"means": [means]}


@pytest.mark.asyncio
async def test_backward_clock_keeps_latches_but_discards_timer_and_stay(
    hass: HomeAssistant,
) -> None:
    stay = "binary_sensor.stay"
    hass.states.async_set(stay, "off")
    entry = _entry(
        (
            "room",
            _config(
                "Room",
                "light.room",
                all_motion_stay_entities=[stay],
            ),
        )
    )
    await install_config_entries(hass, [entry])
    first = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    state = first.rules["room"].state
    state.logical_active = True
    state.manual_off_latched = True
    state.manual_level_override_latched = True
    state.motion_stay_started_at = -5
    state.timer_generations = {"stay_motion": 1}
    state.timers = {
        "stay_motion": ShadowTimer(TimerName.STAY_MOTION, 1, 30, "motion_stay", {})
    }
    payload = first._storage_payload()

    restored = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW - timedelta(minutes=6),
        store=_StoreStub(payload),  # type: ignore[arg-type]
    )
    restored_state = restored.rules["room"].state
    assert restored_state.logical_active is True
    assert restored_state.manual_off_latched is True
    assert restored_state.manual_level_override_latched is True
    assert restored_state.timers == {}
    assert restored_state.motion_stay_started_at is None
    assert restored.restore_status["backward_clock_detected"] is True
    assert restored.restore_status["rules"][0]["status"] == ("restored_without_timers")


@pytest.mark.asyncio
async def test_overdue_restored_timer_schedules_immediate_shadow_callback(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])
    first = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    first.rules["room"].state.timer_generations = {"off_delay": 1}
    first.rules["room"].state.timers = {
        "off_delay": ShadowTimer(
            TimerName.OFF_DELAY,
            1,
            -1,
            "motion_inactive",
            {"means": ["motion_inactive"]},
        )
    }
    payload = first._storage_payload()
    scheduled: list[float] = []

    def call_later(_hass, delay, _action):
        scheduled.append(delay)
        return Mock()

    monkeypatch.setattr(runtime_module, "async_call_later", call_later)
    restored = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=_StoreStub(payload),  # type: ignore[arg-type]
    )
    restored.start()
    assert scheduled == [0]


@pytest.mark.asyncio
async def test_slow_store_load_uses_one_post_load_reducer_time_anchor(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])
    first = AutoMotionLightsRuntime.from_entry(
        hass,
        entry,
        clock=LiveShadowClock(lambda: 100.0, origin=100.0),
        wall_now=lambda: WALL_NOW,
    )
    first.rules["room"].state.timer_generations = {"off_delay": 1}
    first.rules["room"].state.timers = {
        "off_delay": ShadowTimer(
            TimerName.OFF_DELAY,
            1,
            10,
            "motion_inactive",
            {"means": ["motion_inactive"]},
        )
    }
    payload = first._storage_payload()
    monotonic = [100.0]
    wall = [WALL_NOW]

    class SlowStore(_StoreStub):
        async def async_load(self):
            monotonic[0] += 4
            wall[0] += timedelta(seconds=4)
            return self.loaded

    restored = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        clock=LiveShadowClock(lambda: monotonic[0], origin=100.0),
        wall_now=lambda: wall[0],
        store=SlowStore(payload),  # type: ignore[arg-type]
    )
    scheduled: list[float] = []

    def call_later(_hass, delay, _action):
        scheduled.append(delay)
        return Mock()

    monkeypatch.setattr(runtime_module, "async_call_later", call_later)
    restored.start()

    state = restored.rules["room"].state
    assert state.now == 4
    assert state.timers["off_delay"].deadline == 10
    assert scheduled == [6]


@pytest.mark.asyncio
async def test_future_schema_is_cold_and_read_only(
    hass: HomeAssistant,
) -> None:
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])
    store = _StoreStub({"runtime_schema": 2})
    runtime = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=store,  # type: ignore[arg-type]
    )
    runtime._request_save()
    await runtime.async_flush()
    assert store.delayed == []
    assert store.saved == []
    assert runtime.restore_status["outcome"] == "cold_future_schema_read_only"


@pytest.mark.asyncio
async def test_store_load_error_is_cold_and_read_only(
    hass: HomeAssistant,
) -> None:
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])

    class FailingStore(_StoreStub):
        async def async_load(self):
            raise RuntimeError("unreadable future envelope")

    store = FailingStore()
    runtime = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=store,  # type: ignore[arg-type]
    )
    runtime._request_save()
    await runtime.async_flush()

    assert runtime.restore_status["outcome"] == "cold_load_error_read_only"
    assert runtime.restore_status["error_type"] == "RuntimeError"
    assert store.delayed == []
    assert store.saved == []


@pytest.mark.asyncio
async def test_future_store_envelope_has_distinct_read_only_status(
    hass: HomeAssistant,
) -> None:
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])

    class FutureStore(_StoreStub):
        async def async_load(self):
            raise UnsupportedStorageVersionError("runtime", 2, 1)

    store = FutureStore()
    runtime = await AutoMotionLightsRuntime.async_from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=store,  # type: ignore[arg-type]
    )
    runtime._request_save()
    await runtime.async_flush()

    assert runtime.restore_status["outcome"] == ("cold_future_store_version_read_only")
    assert store.delayed == []
    assert store.saved == []


@pytest.mark.asyncio
async def test_successful_live_transition_requests_bounded_delayed_save(
    hass: HomeAssistant,
) -> None:
    motion = "binary_sensor.motion"
    entry = _entry(
        (
            "room",
            _config("Room", "light.room", activation_motion_entities=[motion]),
        )
    )
    await install_config_entries(hass, [entry])
    store = _StoreStub()
    runtime = AutoMotionLightsRuntime.from_entry(
        hass,
        entry,
        wall_now=lambda: WALL_NOW,
        store=store,  # type: ignore[arg-type]
    )

    runtime._handle_state_changed(_state_event(motion, "off", "on"))

    assert len(store.delayed) == 1
    data_func, delay = store.delayed[0]
    assert delay == 5
    payload = data_func()
    assert payload["runtime_schema"] == 1
    assert set(payload["rules"][0]) == {
        "subentry_id",
        "rule_id",
        "config_revision",
        "logical_active",
        "manual_off_latched",
        "manual_level_override_latched",
        "timer_generations",
        "motion_stay_started_at",
        "timers",
    }


@pytest.mark.asyncio
async def test_pilot_arm_is_exact_ephemeral_and_cold_resets_pending_timer(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    light = "light.pilot"
    motion = "binary_sensor.motion"
    hass.states.async_set(light, "off")
    hass.states.async_set(motion, "off")
    entry = _entry(
        (
            "pilot",
            _config(
                "Pilot",
                light,
                **{const.CONF_ACTIVATION_MOTION_ENTITIES: [motion]},
            ),
        )
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    rule = runtime.rules["pilot"]
    rule.state.timers[TimerName.ACTIVATION_DELAY.value] = ShadowTimer(
        TimerName.ACTIVATION_DELAY,
        1,
        10,
        "activation",
        {"means": ["motion_active"]},
    )
    scheduled: list[dict[str, object]] = []

    def call_later(_hass, delay, action):
        row = {"delay": delay, "action": action, "cancel": Mock()}
        scheduled.append(row)
        return row["cancel"]

    monkeypatch.setattr(runtime_module, "async_call_later", call_later)
    runtime._reschedule_rule(rule)
    with pytest.raises(ArmValidationError):
        runtime.arm_pilot("pilot", "stale", "Pilot", True)
    status = runtime.arm_pilot("pilot", config_revision(rule.config), "Pilot", True)

    assert status["armed"] is True
    assert status["ttl_seconds"] == 900
    assert scheduled[0]["cancel"].call_count == 1
    assert scheduled[1]["delay"] == 900
    assert rule.state.timers == {}
    assert rule.state.entity_states[motion] == "off"
    storage_text = json.dumps(runtime._storage_payload()).lower()
    assert "armed_at" not in storage_text
    assert "expires_at" not in storage_text
    await runtime.async_stop()


@pytest.mark.asyncio
async def test_controller_status_sensor_tracks_pilot_arm_and_disarm(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    light = "light.pilot"
    hass.states.async_set(light, "off")
    entry = _entry(("pilot", _config("Pilot", light)))
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    monkeypatch.setattr(runtime_module, "async_call_later", lambda *_args: Mock())
    rule = runtime.rules["pilot"]
    sensor = AutoMotionLightsShadowSensor(rule, runtime=runtime)
    observed = Mock()
    remove = runtime.add_pilot_observer(observed)

    assert sensor.native_value == "shadow_only"
    assert sensor.extra_state_attributes["commands_enabled"] is False

    runtime.arm_pilot("pilot", config_revision(rule.config), "Pilot", True)
    armed = sensor.extra_state_attributes
    assert sensor.native_value == "command_pilot_armed"
    assert armed["commands_enabled"] is True
    assert armed["command_pilot_armed"] is True
    assert armed["command_pilot_selected"] is True
    assert armed["command_pilot_expires_at"] is not None

    await runtime.async_disarm_pilot("test_disarm")
    disarmed = sensor.extra_state_attributes
    assert sensor.native_value == "shadow_only"
    assert disarmed["commands_enabled"] is False
    assert disarmed["command_pilot_armed"] is False
    assert observed.call_count >= 2

    remove()
    await runtime.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("forced", [False, True])
async def test_pilot_skips_matching_target_unless_forced(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    forced: bool,
) -> None:
    light = "light.pilot"
    motion = "binary_sensor.motion"
    hass.states.async_set(light, "on")
    hass.states.async_set(motion, "off")
    entry = _entry(
        (
            "pilot",
            _config(
                "Pilot",
                light,
                **{
                    const.CONF_ACTIVATION_MOTION_ENTITIES: [motion],
                    const.CONF_FORCE_ENTITIES: [light] if forced else [],
                },
            ),
        )
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    monkeypatch.setattr(runtime_module, "async_call_later", lambda *_args: Mock())
    services = AsyncMock()
    monkeypatch.setattr(type(hass.services), "async_call", services)
    rule = runtime.rules["pilot"]
    runtime.arm_pilot("pilot", config_revision(rule.config), "Pilot", True)
    runtime._handle_state_changed(_state_event(motion, "off", "on"))
    await hass.async_block_till_done()
    await asyncio.sleep(0)

    assert services.await_count == int(forced)
    assert runtime.pilot_status()["command_count"] == int(forced)
    await runtime.async_stop()


@pytest.mark.asyncio
async def test_pilot_rechecks_availability_and_auto_disarms_on_failure(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    light = "light.pilot"
    motion = "binary_sensor.motion"
    hass.states.async_set(light, "off")
    hass.states.async_set(motion, "off")
    entry = _entry(
        (
            "pilot",
            _config(
                "Pilot",
                light,
                **{const.CONF_ACTIVATION_MOTION_ENTITIES: [motion]},
            ),
        )
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    monkeypatch.setattr(runtime_module, "async_call_later", lambda *_args: Mock())
    services = AsyncMock()
    monkeypatch.setattr(type(hass.services), "async_call", services)
    rule = runtime.rules["pilot"]
    runtime.arm_pilot("pilot", config_revision(rule.config), "Pilot", True)
    runtime._pilot_worker.origin_tracker.expect(
        "light.stale", {"state": "on"}, Context()
    )
    hass.states.async_set(light, "unavailable")
    runtime._handle_state_changed(_state_event(motion, "off", "on"))
    await hass.async_block_till_done()
    await asyncio.sleep(0)

    status = runtime.pilot_status()
    assert status["armed"] is False
    assert "unavailable" in str(status["last_error"])
    assert status["pending_origin_expectations"] == 0
    await asyncio.wait_for(runtime._pilot_worker.wait_quiescent(), timeout=1)
    services.assert_not_awaited()
    await runtime.async_stop()


@pytest.mark.asyncio
async def test_pilot_command_context_is_shared_as_controller_across_rule_owners(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    light = "light.pilot"
    shadow_light = "light.shadow"
    motion = "binary_sensor.motion"
    for entity_id, state in ((light, "off"), (shadow_light, "off"), (motion, "off")):
        hass.states.async_set(entity_id, state)
    entry = _entry(
        (
            "pilot",
            _config(
                "Pilot",
                light,
                **{const.CONF_ACTIVATION_MOTION_ENTITIES: [motion]},
            ),
        ),
        (
            "shadow",
            _config(
                "Shadow",
                shadow_light,
                **{const.CONF_ACTIVATION_SWITCH_ON_ENTITIES: [light]},
            ),
        ),
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    monkeypatch.setattr(runtime_module, "async_call_later", lambda *_args: Mock())
    contexts: list[Context] = []

    async def call(_services, _domain, _service, _data, *, blocking, context):
        assert blocking is True
        contexts.append(context)

    monkeypatch.setattr(type(hass.services), "async_call", call)
    pilot = runtime.rules["pilot"]
    runtime.arm_pilot("pilot", config_revision(pilot.config), "Pilot", True)
    runtime._handle_state_changed(_state_event(motion, "off", "on"))
    await hass.async_block_till_done()
    contextless = _state_event(light, "off", "on")
    assert runtime._controller_command_origin(contextless) is None
    canonical = canonical_event_from_ha(contextless, at=runtime.clock.now())
    assert canonical is not None
    assert canonical.origin.origin_class is OriginClass.UNKNOWN
    runtime._handle_state_changed(_state_event(light, "off", "on", context=contexts[0]))

    records = runtime.recent_records(2)
    assert [record["rule_id"] for record in records] == ["pilot", "shadow"]
    assert all(
        record["event"]["origin"] == OriginClass.CONTROLLER for record in records
    )
    assert len(contexts) == 1
    await runtime.async_stop()


@pytest.mark.asyncio
async def test_forced_same_state_report_uses_exact_shared_controller_context(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    light = "light.pilot"
    shadow_light = "light.shadow"
    motion = "binary_sensor.motion"
    for entity_id, state in ((light, "on"), (shadow_light, "off"), (motion, "off")):
        hass.states.async_set(entity_id, state)
    entry = _entry(
        (
            "pilot",
            _config(
                "Pilot",
                light,
                **{
                    const.CONF_ACTIVATION_MOTION_ENTITIES: [motion],
                    const.CONF_FORCE_ENTITIES: [light],
                },
            ),
        ),
        (
            "shadow",
            _config(
                "Shadow",
                shadow_light,
                **{const.CONF_ACTIVATION_SWITCH_ON_ENTITIES: [light]},
            ),
        ),
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    monkeypatch.setattr(runtime_module, "async_call_later", lambda *_args: Mock())
    contexts: list[Context] = []

    async def call(_services, _domain, _service, _data, *, blocking, context):
        assert blocking is True
        contexts.append(context)

    monkeypatch.setattr(type(hass.services), "async_call", call)
    pilot = runtime.rules["pilot"]
    runtime.arm_pilot("pilot", config_revision(pilot.config), "Pilot", True)
    runtime._handle_state_changed(_state_event(motion, "off", "on"))
    await hass.async_block_till_done()
    report = State(light, "on", context=contexts[0])
    runtime._handle_state_reported(
        Event(
            "state_reported",
            {"entity_id": light, "new_state": report},
            context=contexts[0],
        )
    )

    records = runtime.recent_records(2)
    assert [record["rule_id"] for record in records] == ["pilot", "shadow"]
    assert all(
        record["event"]["origin"] == OriginClass.CONTROLLER for record in records
    )
    assert not runtime._pilot_worker.origin_tracker.is_controller_event(
        light, context=None, state=report
    )
    await runtime.async_stop()


@pytest.mark.asyncio
async def test_pilot_expiry_disarms_before_async_quiescence(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    hass.states.async_set("light.pilot", "off")
    entry = _entry(("pilot", _config("Pilot", "light.pilot")))
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    scheduled: list[object] = []

    def call_later(_hass, _delay, action):
        scheduled.append(action)
        return Mock()

    monkeypatch.setattr(runtime_module, "async_call_later", call_later)
    rule = runtime.rules["pilot"]
    runtime.arm_pilot("pilot", config_revision(rule.config), "Pilot", True)
    runtime._pilot_worker.origin_tracker.expect(
        "light.stale", {"state": "on"}, Context()
    )
    scheduled[0](WALL_NOW)

    status = runtime.pilot_status()
    assert status["armed"] is False
    assert status["pending_origin_expectations"] == 0
    await hass.async_block_till_done()
    await asyncio.wait_for(runtime._pilot_worker.wait_quiescent(), timeout=1)
    assert runtime.pilot_status()["last_disarm_reason"] == "pilot_expired"
    await runtime.async_stop()


@pytest.mark.asyncio
async def test_monotonic_expiry_blocks_commands_when_timer_callback_is_delayed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    light = "light.pilot"
    motion = "binary_sensor.motion"
    hass.states.async_set(light, "off")
    hass.states.async_set(motion, "off")
    entry = _entry(
        (
            "pilot",
            _config(
                "Pilot",
                light,
                **{const.CONF_ACTIVATION_MOTION_ENTITIES: [motion]},
            ),
        )
    )
    await install_config_entries(hass, [entry])
    monotonic = [100.0]
    runtime = AutoMotionLightsRuntime.from_entry(
        hass,
        entry,
        clock=LiveShadowClock(lambda: monotonic[0], origin=100.0),
        wall_now=lambda: WALL_NOW,
        pilot_ttl_seconds=1,
    )
    scheduled: list[object] = []
    monkeypatch.setattr(
        runtime_module,
        "async_call_later",
        lambda _hass, _delay, action: scheduled.append(action) or Mock(),
    )
    services = AsyncMock()
    monkeypatch.setattr(type(hass.services), "async_call", services)
    rule = runtime.rules["pilot"]
    status = runtime.arm_pilot("pilot", config_revision(rule.config), "Pilot", True)
    assert status["ttl_seconds"] == 1
    assert len(scheduled) == 1

    monotonic[0] = 101.0
    runtime._handle_state_changed(_state_event(motion, "off", "on"))
    await hass.async_block_till_done()

    status = runtime.pilot_status()
    assert status["armed"] is False
    assert status["last_disarm_reason"] == "pilot_expired"
    assert status["pending_origin_expectations"] == 0
    services.assert_not_awaited()
    await runtime.async_stop()


@pytest.mark.asyncio
async def test_proposal_rejection_quiesces_and_clears_all_expectations(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    light = "light.pilot"
    motion = "binary_sensor.motion"
    hass.states.async_set(light, "off")
    hass.states.async_set(motion, "off")
    entry = _entry(
        (
            "pilot",
            _config(
                "Pilot",
                light,
                **{const.CONF_ACTIVATION_MOTION_ENTITIES: [motion]},
            ),
        )
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry, wall_now=lambda: WALL_NOW)
    monkeypatch.setattr(runtime_module, "async_call_later", lambda *_args: Mock())
    services = AsyncMock()
    monkeypatch.setattr(type(hass.services), "async_call", services)
    rule = runtime.rules["pilot"]
    runtime.arm_pilot("pilot", config_revision(rule.config), "Pilot", True)
    runtime._pilot_worker.origin_tracker.expect(
        "light.stale", {"state": "on"}, Context()
    )
    monkeypatch.setattr(
        runtime_module,
        "translate_operation_proposal",
        Mock(side_effect=ValueError("malformed proposal")),
    )

    runtime._handle_state_changed(_state_event(motion, "off", "on"))
    status = runtime.pilot_status()
    assert status["armed"] is False
    assert status["last_disarm_reason"] == "pilot_proposal_rejected"
    assert status["pending_origin_expectations"] == 0
    await asyncio.wait_for(runtime._pilot_worker.wait_quiescent(), timeout=1)
    services.assert_not_awaited()
    await runtime.async_stop()


@pytest.mark.asyncio
async def test_entry_lifecycle_starts_and_idempotently_stops_runtime(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])
    runtime = Mock()
    runtime.rules = {}
    runtime.async_start = AsyncMock()
    runtime.async_disarm_pilot = AsyncMock()
    runtime.async_stop = AsyncMock()
    runtime.async_flush = AsyncMock()
    factory = AsyncMock(return_value=runtime)
    monkeypatch.setattr(
        integration.AutoMotionLightsRuntime, "async_from_entry", factory
    )
    forward = AsyncMock()
    unload = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload)

    assert await integration.async_setup_entry(hass, entry) is True
    runtime.async_start.assert_awaited_once_with()
    assert entry.runtime_data is runtime

    assert await integration.async_unload_entry(hass, entry) is True
    runtime.async_disarm_pilot.assert_awaited_once_with("entry_unload")
    runtime.async_stop.assert_awaited_once_with()
    runtime.async_flush.assert_awaited_once_with()
    unload.assert_awaited_once()


@pytest.mark.asyncio
async def test_setup_failure_awaits_command_quiescence(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])
    runtime = Mock()
    runtime.async_start = AsyncMock()
    runtime.async_stop = AsyncMock()
    factory = AsyncMock(return_value=runtime)
    monkeypatch.setattr(
        integration.AutoMotionLightsRuntime, "async_from_entry", factory
    )
    forward = AsyncMock(side_effect=RuntimeError("platform failed"))
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)

    with pytest.raises(RuntimeError, match="platform failed"):
        await integration.async_setup_entry(hass, entry)

    runtime.async_stop.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_failed_platform_unload_keeps_live_runtime_running(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(("room", _config("Room", "light.room")))
    await install_config_entries(hass, [entry])
    runtime = Mock()
    runtime.async_disarm_pilot = AsyncMock()
    runtime.async_stop = AsyncMock()
    runtime.async_flush = AsyncMock()
    entry.runtime_data = runtime
    unload = AsyncMock(return_value=False)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload)

    assert await integration.async_unload_entry(hass, entry) is False
    runtime.async_disarm_pilot.assert_awaited_once_with("entry_unload")
    runtime.async_stop.assert_not_awaited()
    runtime.async_flush.assert_not_called()
    unload.assert_awaited_once()

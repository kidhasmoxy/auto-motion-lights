"""Shadow-only direct event/device trigger contracts."""

from __future__ import annotations

from types import MappingProxyType
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, Event, HomeAssistant, State

import custom_components.auto_motion_lights.runtime as runtime_module
from custom_components.auto_motion_lights import const
from custom_components.auto_motion_lights.direct_triggers import (
    DirectTriggerConfigError,
    validate_direct_trigger_config,
)
from custom_components.auto_motion_lights.engine import (
    CanonicalDirectTrigger,
    EffectKind,
    Operation,
    ShadowRuntimeState,
    ShadowTimer,
    TimerName,
    reduce_shadow_rule,
)
from custom_components.auto_motion_lights.runtime import AutoMotionLightsRuntime
from tests.config_entry_helpers import install_config_entries


def _config(**updates: object) -> dict[str, object]:
    config: dict[str, object] = {
        const.CONF_NAME: "Room",
        const.CONF_CONTROLLED_ENTITIES: ["light.room"],
        const.CONF_ACTIVATE_ENTITIES: ["light.room"],
        const.CONF_OFF_ENTITIES: ["light.room"],
        const.CONF_TURN_OFF_DELAY: {},
    }
    config.update(updates)
    return config


def _entry(config: dict[str, object]) -> ConfigEntry:
    return ConfigEntry(
        data={const.CONF_SHADOW_ONLY: True, const.CONF_COMMANDS_ENABLED: False},
        discovery_keys=MappingProxyType({}),
        domain=const.DOMAIN,
        entry_id="direct-root",
        minor_version=1,
        options={},
        source="user",
        subentries_data=[
            {
                "subentry_id": "sub-room",
                "data": config,
                "subentry_type": const.SUBENTRY_TYPE_RULE,
                "title": "Room",
                "unique_id": "room",
            }
        ],
        title=const.NAME,
        unique_id=const.ROOT_UNIQUE_ID,
        version=1,
    )


def test_direct_trigger_reducer_uses_ordinary_gates_and_named_delays() -> None:
    activation = reduce_shadow_rule(
        _config(),
        ShadowRuntimeState(),
        CanonicalDirectTrigger(1, Operation.ACTIVATE, "event", 0),
    )
    assert activation.state.logical_active is True
    assert activation.decisions[-1].operation is Operation.ACTIVATE
    assert activation.decisions[-1].matched_means == ("direct_trigger",)
    assert activation.effects[-1].kind is EffectKind.OPERATION

    delayed_off = reduce_shadow_rule(
        _config(turn_off_delay={"seconds": 5}),
        activation.state,
        CanonicalDirectTrigger(2, Operation.TURN_OFF, "device", 1),
    )
    timer = delayed_off.state.timers[TimerName.OFF_DELAY]
    assert timer.deadline == 7
    assert timer.source == "direct_trigger"
    assert timer.payload == {"means": ["direct_trigger"]}
    assert delayed_off.decisions[-1].operation is Operation.NONE
    assert all(
        effect.kind is not EffectKind.OPERATION for effect in delayed_off.effects
    )

    paused = activation.state.copy()
    paused.paused = True
    blocked = reduce_shadow_rule(
        _config(),
        paused,
        CanonicalDirectTrigger(3, Operation.TURN_OFF, "event", 2),
    )
    assert blocked.state.logical_active is True
    assert blocked.decisions[-1].operation is Operation.NONE
    assert "paused" in blocked.decisions[-1].reason


def test_direct_trigger_at_timer_deadline_is_timer_first_and_provisional() -> None:
    state = ShadowRuntimeState(
        logical_active=True,
        timers={
            TimerName.OFF_DELAY: ShadowTimer(
                TimerName.OFF_DELAY,
                1,
                5,
                "motion_inactive",
                {"means": ["motion_inactive"]},
            )
        },
        timer_generations={TimerName.OFF_DELAY: 1},
    )

    transition = reduce_shadow_rule(
        _config(),
        state,
        CanonicalDirectTrigger(5, Operation.ACTIVATE, "event", 0),
    )

    assert transition.state.logical_active is True
    assert [decision.operation for decision in transition.decisions] == [
        Operation.TURN_OFF,
        Operation.ACTIVATE,
    ]
    assert transition.effects[0].kind is EffectKind.PROVISIONAL_POLICY
    assert transition.effects[0].provisional is True


@pytest.mark.parametrize(
    "trigger",
    [
        {"platform": "state", "entity_id": "input_boolean.room", "to": "on"},
        {"platform": "time", "at": "12:00:00"},
        {"platform": "event", "event_type": "state_changed"},
        {"platform": "event", "event_type": "call_service"},
        {"platform": "event", "event_type": "{{ unsafe }}"},
        {"platform": "event", "event_type": "button", "service": "light.on"},
        {"platform": "event", "event_type": "button", "enabled": "yes"},
        {"platform": "event", "event_type": []},
        {"platform": "event", "event_type": ["button", "button"]},
        {"platform": "event", "event_type": "button", "event_context": {}},
        {"event_type": "button"},
        {"trigger": "event", "platform": "event", "event_type": "button"},
        {"platform": "device", "domain": "zwave_js", "device_id": "d"},
        {"platform": "device", "domain": "", "device_id": "d", "type": "x"},
        {
            "platform": "device",
            "domain": "zwave_js",
            "device_id": "d",
            "type": "x",
            "options": {"sequence": [{"service": "light.turn_on"}]},
        },
        ["not", "an", "object"],
    ],
)
def test_unsupported_malformed_or_action_shaped_trigger_is_rejected(
    trigger: object,
) -> None:
    with pytest.raises(DirectTriggerConfigError):
        validate_direct_trigger_config(trigger)


def test_static_lutron_style_event_and_zwave_device_shapes_are_allowed() -> None:
    event = {
        "platform": "event",
        "event_type": "lutron_caseta_button_event",
        "event_data": {"button_number": 2, "action": "press"},
    }
    device = {
        "platform": "device",
        "domain": "zwave_js",
        "device_id": "device-id",
        "type": "event.value_notification.central_scene",
        "subtype": "scene_002",
    }
    assert validate_direct_trigger_config(event) == event
    assert validate_direct_trigger_config(device) == device


def test_native_selector_trigger_key_is_normalized_without_mutating_input() -> None:
    native = {
        "trigger": "event",
        "event_type": "lutron_caseta_button_event",
        "event_data": {"button_number": 4},
    }

    normalized = validate_direct_trigger_config(native)

    assert normalized == {
        "platform": "event",
        "event_type": "lutron_caseta_button_event",
        "event_data": {"button_number": 4},
    }
    assert native["trigger"] == "event"
    assert "platform" not in native


@pytest.mark.asyncio
async def test_live_direct_triggers_are_redacted_detached_and_never_add_provenance(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    activation = {
        "trigger": "event",
        "event_type": "lutron_caseta_button_event",
        "event_data": {"button_number": 2},
    }
    turn_off = {
        "platform": "device",
        "domain": "zwave_js",
        "device_id": "device-id",
        "type": "event.value_notification.central_scene",
        "subtype": "scene_003",
    }
    switch = "switch.wall"
    config = _config(
        activation_triggers=[activation],
        turn_off_triggers=[turn_off],
        activation_switch_on_entities=[switch],
        activation_switch_on_origin=const.ORIGIN_POLICY_PHYSICAL_ONLY,
    )
    entry = _entry(config)
    await install_config_entries(hass, [entry])
    hass.states.async_set("light.room", "off")
    hass.states.async_set(switch, "off")
    validate = AsyncMock(side_effect=lambda _hass, values: values)
    callbacks: list[object] = []
    removals = [Mock(), Mock()]

    async def initialize(_hass, values, action, _domain, _name, _log_cb, **_kwargs):
        assert len(values) == 1
        callbacks.append(action)
        return removals[len(callbacks) - 1]

    monkeypatch.setattr(
        runtime_module.trigger_helper, "async_validate_trigger_config", validate
    )
    monkeypatch.setattr(
        runtime_module.trigger_helper, "async_initialize_triggers", initialize
    )
    service_call = AsyncMock()
    monkeypatch.setattr(type(hass.services), "async_call", service_call)
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry)

    await runtime.async_start()
    await runtime.async_start()
    assert len(callbacks) == 2
    secret_context = Context(user_id="private-user-id")
    secret_event = Event(
        "lutron_caseta_button_event",
        {"access_token": "private-event-payload"},
        context=secret_context,
    )
    await callbacks[0](  # type: ignore[operator]
        {"trigger": {"event": secret_event, "payload": "private-variable"}},
        secret_context,
    )
    await callbacks[1](  # type: ignore[operator]
        {"trigger": {"device_id": "private-device-payload"}}, secret_context
    )

    records = runtime.recent_records(10)
    assert [record["event"]["trigger_role"] for record in records] == [
        "activate",
        "turn_off",
    ]
    assert [record["event"]["trigger_platform"] for record in records] == [
        "event",
        "device",
    ]
    assert all(
        record["event"]["state_provenance_established"] is False for record in records
    )
    assert all(record["event"]["origin"] is None for record in records)
    assert "private" not in repr(records)
    assert records[0]["decisions"][-1]["operation"] == Operation.ACTIVATE
    assert records[1]["decisions"][-1]["operation"] == Operation.TURN_OFF
    assert (
        sum(
            effect["kind"] == EffectKind.OPERATION
            for record in records
            for effect in record["effects"]
        )
        == 2
    )
    service_call.assert_not_awaited()

    # A later state change is classified independently; the preceding direct
    # trigger cannot make an unknown/user-context report physical.
    runtime.rules["room"].state.logical_active = False
    state_context = Context(user_id="dashboard-user")
    runtime._handle_state_changed(
        Event(
            "state_changed",
            {
                "entity_id": switch,
                "old_state": State(switch, "off"),
                "new_state": State(switch, "on"),
            },
            context=state_context,
        )
    )
    state_record = runtime.recent_records(1)[0]
    assert state_record["event"]["origin"] == "unknown"
    assert state_record["event"]["origin_adapter_id"] is None
    assert state_record["decisions"][-1]["operation"] == Operation.NONE

    before_stop = len(runtime.recent_records(10))
    runtime.stop()
    runtime.stop()
    for remove in removals:
        remove.assert_called_once_with()
    await callbacks[0]({}, None)  # type: ignore[operator]
    assert len(runtime.recent_records(10)) == before_stop


@pytest.mark.asyncio
async def test_corrupt_stored_trigger_fails_closed_before_generic_attachment(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(
        _config(
            activation_triggers=[
                {
                    "platform": "event",
                    "event_type": "button_event",
                    "sequence": [{"service": "light.turn_on"}],
                }
            ]
        )
    )
    await install_config_entries(hass, [entry])
    validate = AsyncMock()
    initialize = AsyncMock()
    monkeypatch.setattr(
        runtime_module.trigger_helper, "async_validate_trigger_config", validate
    )
    monkeypatch.setattr(
        runtime_module.trigger_helper, "async_initialize_triggers", initialize
    )
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry)

    await runtime.async_start()

    assert runtime.rules["room"].error_count == 1
    assert runtime.rules["room"].recent_records(10) == []
    assert "light.turn_on" not in str(runtime.rules["room"].last_error)
    validate.assert_not_awaited()
    initialize.assert_not_awaited()


@pytest.mark.asyncio
async def test_equivalent_native_and_internal_trigger_shapes_attach_only_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry(
        _config(
            activation_triggers=[
                {"trigger": "event", "event_type": "button_event"},
                {"platform": "event", "event_type": "button_event"},
            ]
        )
    )
    await install_config_entries(hass, [entry])
    validate = AsyncMock(side_effect=lambda _hass, values: values)
    initialize = AsyncMock(return_value=Mock())
    monkeypatch.setattr(
        runtime_module.trigger_helper, "async_validate_trigger_config", validate
    )
    monkeypatch.setattr(
        runtime_module.trigger_helper, "async_initialize_triggers", initialize
    )
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry)

    await runtime.async_start()

    validate.assert_awaited_once()
    initialize.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_trigger_checkpoint_contains_only_strict_timer_semantics(
    hass: HomeAssistant,
) -> None:
    raw_trigger = {
        "platform": "event",
        "event_type": "private_button_event",
        "event_data": {"device_serial": "must-not-be-checkpointed"},
    }
    entry = _entry(
        _config(
            turn_off_triggers=[raw_trigger],
            turn_off_delay={"seconds": 5},
        )
    )
    await install_config_entries(hass, [entry])
    runtime = AutoMotionLightsRuntime.from_entry(hass, entry)
    runtime.rules["room"].state.logical_active = True

    runtime._handle_direct_trigger("room", Operation.TURN_OFF, "event", 0)

    payload = runtime._storage_payload()
    timer = payload["rules"][0]["timers"][0]
    assert timer["name"] == TimerName.OFF_DELAY
    assert timer["source"] == "direct_trigger"
    assert timer["payload"] == {"means": ["direct_trigger"]}
    assert "private_button_event" not in repr(payload)
    assert "must-not-be-checkpointed" not in repr(payload)


def test_malformed_canonical_direct_input_has_no_effect() -> None:
    transition = reduce_shadow_rule(
        _config(),
        ShadowRuntimeState(),
        CanonicalDirectTrigger(1, Operation.ACTIVATE, "state", -1),
    )
    assert transition.state.logical_active is False
    assert transition.effects == ()
    assert transition.decisions[-1].operation is Operation.NONE

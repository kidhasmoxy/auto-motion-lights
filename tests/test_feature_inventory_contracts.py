"""Executable contracts for implemented Room Lighting inventory surfaces."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Context, Event, HomeAssistant, State
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

import custom_components.room_lighting.controller as controller_module
from custom_components.room_lighting import const
from custom_components.room_lighting.config_flow import _bootstrap_from_areas
from custom_components.room_lighting.controller import RoomLightingController
from custom_components.room_lighting.model import DEFAULT_CONFIG, normalize_config

from .conftest import ServiceRecorder


def _room(
    entities: list[str] | None = None,
    *,
    targets: Mapping[str, Mapping[str, Any]] | None = None,
    row_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    activation: Mapping[str, Any] | None = None,
    turn_off: Mapping[str, Any] | None = None,
    behavior: Mapping[str, Any] | None = None,
    advanced: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one normalized room with explicit controlled-device rows."""
    entity_ids = entities or []
    targets = targets or {}
    row_overrides = row_overrides or {}
    raw: dict[str, Any] = {
        "name": "Inventory room",
        "controlled_entities": entity_ids,
        "device_settings": {
            entity_id: {
                "activate": True,
                "turn_off": True,
                "force": False,
                "control_as": "auto",
                "target": dict(targets.get(entity_id, {"state": "on"})),
                "off_target": {"state": "off"},
                **dict(row_overrides.get(entity_id, {})),
            }
            for entity_id in entity_ids
        },
        "activation": dict(activation or {}),
        "turn_off": dict(turn_off or {}),
        "behavior": dict(behavior or {}),
        "advanced": dict(advanced or {}),
        **dict(extra or {}),
    }
    return normalize_config(raw)


def _state_event(
    entity_id: str,
    old: str,
    new: str,
    *,
    context: Context | None = None,
) -> Event:
    """Build a concrete state-change edge."""
    return Event(
        "state_changed",
        {
            "entity_id": entity_id,
            "old_state": State(entity_id, old),
            "new_state": State(entity_id, new, context=context),
        },
    )


@pytest.mark.asyncio
async def test_multiple_area_bootstrap_unions_deduplicates_and_captures_current(
    hass: HomeAssistant,
) -> None:
    """Selected areas form one de-duplicated room and capture current load state."""
    areas = ar.async_get(hass)
    await areas.async_load()
    living = areas.async_create("Living")
    dining = areas.async_create("Dining")
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    entities = er.async_get(hass)
    await entities.async_load(load_empty=True)

    def add(
        domain: str,
        object_id: str,
        area_id: str,
        state: str,
        attributes: Mapping[str, Any] | None = None,
    ) -> str:
        entry = entities.async_get_or_create(
            domain,
            "feature_inventory",
            f"{domain}-{object_id}",
            suggested_object_id=object_id,
        )
        entities.async_update_entity(entry.entity_id, area_id=area_id)
        hass.states.async_set(entry.entity_id, state, attributes)
        return entry.entity_id

    living_light = add("light", "living_lamp", living.id, "on", {"brightness": 128})
    dining_light = add("light", "dining_lamp", dining.id, "off")
    living_motion = add(
        "binary_sensor",
        "living_motion",
        living.id,
        "off",
        {"device_class": "motion"},
    )
    dining_motion = add(
        "binary_sensor",
        "dining_motion",
        dining.id,
        "off",
        {"device_class": "motion"},
    )

    config = normalize_config({"area_id": [living.id, dining.id, living.id]})
    _bootstrap_from_areas(hass, config)

    assert set(config["controlled_entities"]) == {living_light, dining_light}
    assert len(config["controlled_entities"]) == 2
    assert set(config["activation"]["motion_entities"]) == {
        living_motion,
        dining_motion,
    }
    assert len(config["activation"]["motion_entities"]) == 2
    assert config["device_settings"][living_light]["target"] == {
        "state": "on",
        "brightness_pct": 50.2,
    }
    assert config["device_settings"][dining_light]["target"] == {"state": "off"}
    assert config["name"] == DEFAULT_CONFIG["name"]

    single_area = normalize_config({"area_id": [living.id]})
    _bootstrap_from_areas(hass, single_area)
    assert single_area["name"] == "Living lights"


@pytest.mark.asyncio
async def test_variable_light_targets_resolve_each_execution_and_fail_closed(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Brightness and CT helpers are live, bounded, and safely fall back or omit."""
    entities = ["light.fallback", "light.omitted"]
    references = {
        const.CONF_BRIGHTNESS_PCT_ENTITY: "sensor.room_level",
        const.CONF_COLOR_TEMP_KELVIN_ENTITY: "sensor.room_kelvin",
    }
    controller = make_controller(
        _room(
            entities,
            targets={
                "light.fallback": {
                    "state": "on",
                    "brightness_pct": 40,
                    "color_temp_kelvin": 3000,
                    **references,
                },
                "light.omitted": {"state": "on", **references},
            },
        )
    )
    service_recorder.register(hass, "light", "turn_on")
    for entity_id in entities:
        hass.states.async_set(entity_id, "off")

    hass.states.async_set("sensor.room_level", "25")
    hass.states.async_set("sensor.room_kelvin", "3500")
    assert await controller.async_activate(reason="first live values")
    assert [dict(call.data) for call in service_recorder.calls[-2:]] == [
        {
            "entity_id": "light.fallback",
            "brightness_pct": 25.0,
            "color_temp_kelvin": 3500,
        },
        {
            "entity_id": "light.omitted",
            "brightness_pct": 25.0,
            "color_temp_kelvin": 3500,
        },
    ]

    controller.flags.activated = False
    hass.states.async_set("sensor.room_level", "65")
    hass.states.async_set("sensor.room_kelvin", "4500")
    assert await controller.async_activate(reason="changed live values")
    assert [dict(call.data) for call in service_recorder.calls[-2:]] == [
        {
            "entity_id": "light.fallback",
            "brightness_pct": 65.0,
            "color_temp_kelvin": 4500,
        },
        {
            "entity_id": "light.omitted",
            "brightness_pct": 65.0,
            "color_temp_kelvin": 4500,
        },
    ]

    controller.flags.activated = False
    hass.states.async_set("sensor.room_level", "unavailable")
    hass.states.async_set("sensor.room_kelvin", "not-a-number")
    assert await controller.async_activate(reason="invalid live values")
    assert [dict(call.data) for call in service_recorder.calls[-2:]] == [
        {
            "entity_id": "light.fallback",
            "brightness_pct": 40.0,
            "color_temp_kelvin": 3000,
        },
        {"entity_id": "light.omitted"},
    ]
    status = controller.status["dynamic_targets"]
    assert status["light.fallback"]["brightness_pct"]["source"] == ("fixed_fallback")
    assert status["light.omitted"]["color_temp_kelvin"]["source"] == "omitted"


@pytest.mark.asyncio
async def test_profile_act_off_and_force_rows_switch_without_cross_contamination(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Each active profile independently owns Act, Off, Force, and target rows."""
    entities = ["light.one", "light.two"]
    profiles = {
        "day": {
            "name": "Day",
            "activation_targets": {
                "light.one": {"state": "on", "brightness_pct": 20},
                "light.two": {"state": "on", "brightness_pct": 20},
            },
            "off_targets": {
                "light.one": {"state": "off"},
                "light.two": {"state": "off"},
            },
            "device_settings": {
                "light.one": {"activate": True, "turn_off": False, "force": True},
                "light.two": {"activate": False, "turn_off": True, "force": True},
            },
        },
        "night": {
            "name": "Night",
            "activation_targets": {
                "light.one": {"state": "on", "brightness_pct": 80},
                "light.two": {"state": "on", "brightness_pct": 80},
            },
            "off_targets": {
                "light.one": {"state": "off"},
                "light.two": {"state": "off"},
            },
            "device_settings": {
                "light.one": {
                    "activate": False,
                    "turn_off": True,
                    "force": False,
                },
                "light.two": {
                    "activate": True,
                    "turn_off": False,
                    "force": False,
                },
            },
        },
    }
    controller = make_controller(
        _room(
            entities,
            extra={
                "profile_strategy": "mode",
                "mode_entity": "input_select.room_mode",
                "mode_profiles": {"Day": "day", "Night": "night"},
                "profiles": profiles,
            },
        )
    )
    service_recorder.register(hass, "light", "turn_on", "turn_off")

    hass.states.async_set("input_select.room_mode", "Day")
    hass.states.async_set("light.one", "on", {"brightness": 51})
    hass.states.async_set("light.two", "off")
    await controller._async_execute_activation(
        reason="day",
        transition=None,
        context=None,
        source_entity=None,
        genuine_transition=True,
        force_operation=False,
    )
    assert [
        (call.service, call.data["entity_id"]) for call in service_recorder.calls
    ] == [("turn_on", "light.one")]

    service_recorder.calls.clear()
    hass.states.async_set("input_select.room_mode", "Night")
    hass.states.async_set("light.two", "on", {"brightness": 204})
    await controller._async_execute_activation(
        reason="night already set",
        transition=None,
        context=None,
        source_entity=None,
        genuine_transition=False,
        force_operation=False,
    )
    assert service_recorder.calls == []
    hass.states.async_set("light.two", "off")
    await controller._async_execute_activation(
        reason="night participant",
        transition=None,
        context=None,
        source_entity=None,
        genuine_transition=False,
        force_operation=False,
    )
    assert [
        (call.service, call.data["entity_id"]) for call in service_recorder.calls
    ] == [("turn_on", "light.two")]

    service_recorder.calls.clear()
    hass.states.async_set("input_select.room_mode", "Day")
    controller.flags.active_profile = controller._resolve_profile()
    hass.states.async_set("light.one", "on")
    hass.states.async_set("light.two", "off")
    await controller._async_execute_turn_off(
        reason="day off",
        transition=None,
        context=None,
        force_operation=False,
        source_kind="service",
    )
    assert [
        (call.service, call.data["entity_id"]) for call in service_recorder.calls
    ] == [("turn_off", "light.two")]

    service_recorder.calls.clear()
    hass.states.async_set("input_select.room_mode", "Night")
    controller.flags.active_profile = controller._resolve_profile()
    hass.states.async_set("light.one", "off")
    hass.states.async_set("light.two", "on")
    await controller._async_execute_turn_off(
        reason="night already set",
        transition=None,
        context=None,
        force_operation=False,
        source_kind="service",
    )
    assert service_recorder.calls == []
    hass.states.async_set("light.one", "on")
    await controller._async_execute_turn_off(
        reason="night participant",
        transition=None,
        context=None,
        force_operation=False,
        source_kind="service",
    )
    assert [
        (call.service, call.data["entity_id"]) for call in service_recorder.calls
    ] == [("turn_off", "light.one")]


_GUIDED_DIRECTION_CASES = (
    (
        "contact-open Activation",
        {"activation": {"contact_entities": ["binary_sensor.open_contact"]}},
        "binary_sensor.open_contact",
        "off",
        "on",
        "activate",
        "binary_sensor.open_contact opened",
        "contact",
    ),
    (
        "switch-off Activation",
        {"activation": {"switch_off_entities": ["switch.activation_off"]}},
        "switch.activation_off",
        "on",
        "off",
        "activate",
        "switch.activation_off turned off",
        "switch",
    ),
    (
        "mode Activation",
        {
            "mode_entity": "input_select.mode_activation",
            "activation": {"mode_values": ["Away"]},
        },
        "input_select.mode_activation",
        "Home",
        "Away",
        "activate",
        "mode became Away",
        "mode",
    ),
    (
        "immediate contact-close Turn Off",
        {"turn_off": {"any_contact_entities": ["binary_sensor.close_contact"]}},
        "binary_sensor.close_contact",
        "on",
        "off",
        "turn_off",
        "binary_sensor.close_contact closed",
        "contact_any",
    ),
    (
        "switch-on Turn Off",
        {"turn_off": {"switch_on_entities": ["switch.off_on"]}},
        "switch.off_on",
        "off",
        "on",
        "turn_off",
        "switch.off_on turned on",
        "switch",
    ),
    (
        "switch-off Turn Off",
        {"turn_off": {"switch_off_entities": ["switch.off_off"]}},
        "switch.off_off",
        "on",
        "off",
        "turn_off",
        "switch.off_off turned off",
        "switch",
    ),
    (
        "mode Turn Off",
        {
            "mode_entity": "input_select.mode_off",
            "turn_off": {"mode_values": ["Away"]},
        },
        "input_select.mode_off",
        "Home",
        "Away",
        "turn_off",
        "mode became Away",
        "mode",
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "_title",
        "raw_config",
        "entity_id",
        "old",
        "new",
        "operation",
        "reason",
        "source_kind",
    ),
    _GUIDED_DIRECTION_CASES,
)
async def test_successful_guided_direction_dispatches_immediately(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    _title: str,
    raw_config: dict[str, Any],
    entity_id: str,
    old: str,
    new: str,
    operation: str,
    reason: str,
    source_kind: str,
) -> None:
    """Each documented guided edge immediately invokes its selected operation."""
    controller = make_controller(normalize_config(raw_config))
    activate = AsyncMock(return_value=True)
    turn_off = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_activate", activate)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)

    await controller._async_handle_state_event(_state_event(entity_id, old, new))

    selected = activate if operation == "activate" else turn_off
    opposite = turn_off if operation == "activate" else activate
    selected.assert_awaited_once()
    assert selected.await_args.kwargs["reason"] == reason
    assert selected.await_args.kwargs["source_kind"] == source_kind
    if operation == "activate":
        assert selected.await_args.kwargs["source_entity"] == entity_id
    opposite.assert_not_awaited()


@pytest.mark.asyncio
async def test_switch_turn_off_physical_filter_applies_to_both_directions(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both switch-on and switch-off Turn Off means reject nonphysical contexts."""
    controller = make_controller(
        _room(
            turn_off={
                "switch_on_entities": ["switch.on_source"],
                "switch_off_entities": ["switch.off_source"],
                "switch_on_physical_only": True,
                "switch_off_physical_only": True,
            }
        )
    )
    turn_off = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)

    automated = Context(user_id="automation-user")
    await controller._async_handle_state_event(
        _state_event("switch.on_source", "off", "on", context=automated)
    )
    await controller._async_handle_state_event(
        _state_event("switch.off_source", "on", "off", context=automated)
    )
    turn_off.assert_not_awaited()

    await controller._async_handle_state_event(
        _state_event("switch.on_source", "off", "on", context=Context())
    )
    await controller._async_handle_state_event(
        _state_event("switch.off_source", "on", "off", context=Context())
    )
    assert turn_off.await_count == 2


@pytest.mark.asyncio
async def test_toggle_chooses_activation_and_turn_off_from_both_logical_states(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Toggle dispatch is based on logical Activated state in both directions."""
    controller = make_controller(_room(["light.lamp"]))
    service_recorder.register(hass, "light", "turn_on", "turn_off")
    hass.states.async_set("light.lamp", "off")

    assert await controller.async_toggle(reason="from off")
    assert controller.flags.activated is True
    hass.states.async_set("light.lamp", "on")
    assert await controller.async_toggle(reason="from on")
    assert controller.flags.activated is False
    assert [call.service for call in service_recorder.calls] == [
        "turn_on",
        "turn_off",
    ]


@pytest.mark.asyncio
async def test_elapsed_entity_seconds_minutes_and_invalid_replacement_cancellation(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Elapsed helper values honor units and invalid updates disarm old work."""
    controller = make_controller(
        _room(
            turn_off={
                "elapsed_entity": "sensor.elapsed_duration",
                "elapsed_entity_unit": "seconds",
            }
        )
    )
    now = datetime(2026, 7, 20, 12, tzinfo=UTC)
    monkeypatch.setattr(controller_module.dt_util, "utcnow", lambda: now)

    hass.states.async_set("sensor.elapsed_duration", "2.5")
    controller._refresh_elapsed_timer(None)
    assert controller._deadlines["elapsed_off"] == now + timedelta(seconds=2.5)

    controller.config["turn_off"]["elapsed_entity_unit"] = "minutes"
    hass.states.async_set("sensor.elapsed_duration", "1.5")
    controller._refresh_elapsed_timer(None)
    assert controller._deadlines["elapsed_off"] == now + timedelta(seconds=90)

    hass.states.async_set("sensor.elapsed_duration", "invalid")
    controller._refresh_elapsed_timer(None)
    assert not controller._timer_is_pending("elapsed_off")

    hass.states.async_set("sensor.elapsed_duration", "1")
    controller._refresh_elapsed_timer(None)
    assert controller._timer_is_pending("elapsed_off")
    hass.states.async_set("sensor.elapsed_duration", "unavailable")
    controller._refresh_elapsed_timer(None)
    assert not controller._timer_is_pending("elapsed_off")


@pytest.mark.asyncio
async def test_dont_turn_off_blocks_automatic_but_test_turn_off_still_operates(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Don't Turn Off suppresses normal means without disabling the Test action."""
    controller = make_controller(
        _room(["light.lamp"], turn_off={"do_not_turn_off": True})
    )
    controller.flags.activated = True
    hass.states.async_set("light.lamp", "on")
    service_recorder.register(hass, "light", "turn_off")

    assert not await controller.async_turn_off(
        reason="automatic vacancy", source_kind="motion_any"
    )
    assert service_recorder.calls == []
    assert await controller.async_turn_off(
        reason="Test Turn Off", force=True, source_kind="test"
    )
    assert [dict(call.data) for call in service_recorder.calls] == [
        {"entity_id": "light.lamp"}
    ]


@pytest.mark.asyncio
async def test_test_actions_bypass_restrictions_and_current_logical_state(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forced Test actions run while restricted, already on, or already off."""
    controller = make_controller(
        _room(
            ["light.lamp"],
            activation={"do_not_activate": True},
            turn_off={"do_not_turn_off": True},
        )
    )
    execute_activation = AsyncMock()
    execute_off = AsyncMock()
    monkeypatch.setattr(controller, "_async_execute_activation", execute_activation)
    monkeypatch.setattr(controller, "_async_execute_turn_off", execute_off)

    controller.flags.paused = True
    controller.flags.activation_disabled = True
    controller.flags.manual_off_latched = True
    controller.flags.activated = True
    assert await controller.async_activate(
        reason="Test Activate", force=True, source_kind="test"
    )
    execute_activation.assert_awaited_once()
    assert execute_activation.await_args.kwargs["force_operation"] is True
    assert execute_activation.await_args.kwargs["bypass_runtime_latches"] is True

    controller.flags.off_disabled = True
    controller.flags.activated = False
    assert await controller.async_turn_off(
        reason="Test Turn Off", force=True, source_kind="test"
    )
    execute_off.assert_awaited_once()
    assert execute_off.await_args.kwargs["force_operation"] is True
    assert execute_off.await_args.kwargs["bypass_runtime_latches"] is True


@pytest.mark.asyncio
async def test_generic_trigger_events_and_disable_latches_are_independent(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trigger-editor events drive both operations and independent enable gates."""
    trigger = lambda entity_id: {  # noqa: E731 - compact trigger fixture
        "platform": "state",
        "entity_id": entity_id,
    }
    controller = make_controller(
        _room(
            activation={"custom_triggers": [trigger("input_button.activate")]},
            turn_off={"custom_triggers": [trigger("input_button.off")]},
            advanced={
                "disable_activation_triggers": [
                    trigger("input_button.disable_activate")
                ],
                "enable_activation_triggers": [trigger("input_button.enable_activate")],
                "disable_off_triggers": [trigger("input_button.disable_off")],
                "enable_off_triggers": [trigger("input_button.enable_off")],
            },
        )
    )
    activate = AsyncMock(return_value=True)
    turn_off = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_activate", activate)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)
    actions: dict[str, Callable[..., Any]] = {}

    async def validate(_hass: Any, configs: Any) -> Any:
        return configs

    async def initialize(
        _hass: Any,
        _configs: Any,
        action: Callable[..., Any],
        _domain: str,
        name: str,
        _logger: Callable[..., Any],
    ) -> Callable[[], None]:
        actions[name.removeprefix(f"{controller.name} ")] = action
        return lambda: None

    monkeypatch.setattr(
        controller_module.trigger_helper, "async_validate_trigger_config", validate
    )
    monkeypatch.setattr(
        controller_module.trigger_helper, "async_initialize_triggers", initialize
    )
    await controller._async_attach_advanced_triggers()

    variables = {"trigger": {"id": "inventory"}}
    context = Context()
    await actions["activation_triggers"](variables, context)
    await actions["off_triggers"](variables, context)
    activate.assert_awaited_once_with(
        reason="advanced Activation trigger",
        context=context,
        source_kind="advanced",
        variables=variables,
    )
    turn_off.assert_awaited_once_with(
        reason="advanced Turn Off trigger",
        context=context,
        source_kind="advanced",
        variables=variables,
    )

    await actions["disable_activation_triggers"]({}, None)
    assert not controller.flags.activation_allowed()
    assert controller.flags.off_allowed()
    await actions["disable_off_triggers"]({}, None)
    assert not controller.flags.activation_allowed()
    assert not controller.flags.off_allowed()
    await actions["enable_activation_triggers"]({}, None)
    assert controller.flags.activation_allowed()
    assert not controller.flags.off_allowed()
    await actions["enable_off_triggers"]({}, None)
    assert controller.flags.activation_allowed()
    assert controller.flags.off_allowed()
    assert len(controller._unsubscribers) == 6

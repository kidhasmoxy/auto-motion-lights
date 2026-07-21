"""Home Assistant-aware controller contract tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.cover import CoverEntityFeature
from homeassistant.components.fan import FanEntityFeature
from homeassistant.core import Context, Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

import custom_components.room_lighting.controller as controller_module
from custom_components.room_lighting import const
from custom_components.room_lighting.controller import RoomLightingController

from .conftest import MemoryStore, ServiceRecorder


def _device_config(
    entities: list[str],
    *,
    targets: Mapping[str, Mapping[str, Any]] | None = None,
    off_targets: Mapping[str, Mapping[str, Any]] | None = None,
    behavior: Mapping[str, Any] | None = None,
    turn_off: Mapping[str, Any] | None = None,
    activation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a compact room configuration for controller tests."""
    targets = targets or {}
    off_targets = off_targets or {}
    return {
        "name": "Test room",
        "controlled_entities": entities,
        "device_settings": {
            entity_id: {
                "activate": True,
                "turn_off": True,
                "force": False,
                "control_as": "auto",
                "target": dict(targets.get(entity_id, {"state": "on"})),
                "off_target": dict(off_targets.get(entity_id, {"state": "off"})),
            }
            for entity_id in entities
        },
        "behavior": dict(behavior or {}),
        "turn_off": dict(turn_off or {}),
        "activation": dict(activation or {}),
    }


@pytest.mark.asyncio
async def test_activation_and_normal_off_emit_exact_light_payloads(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Activation and conventional off translate targets through HA services."""
    controller = make_controller(
        _device_config(
            ["light.lamp"],
            targets={
                "light.lamp": {
                    "state": "on",
                    "brightness_pct": 42,
                    "color_temp_kelvin": 3100,
                }
            },
        )
    )
    service_recorder.register(hass, "light", "turn_on", "turn_off")
    hass.states.async_set("light.lamp", "off")

    assert await controller.async_activate(reason="motion") is True
    assert [
        (call.domain, call.service, dict(call.data)) for call in service_recorder.calls
    ] == [
        (
            "light",
            "turn_on",
            {
                "entity_id": "light.lamp",
                "brightness_pct": 42,
                "color_temp_kelvin": 3100,
            },
        )
    ]
    assert controller.flags.activated is True

    hass.states.async_set("light.lamp", "on", {"brightness": 107})
    assert await controller.async_turn_off(reason="vacant") is True
    assert (
        service_recorder.calls[-1].domain,
        service_recorder.calls[-1].service,
        dict(service_recorder.calls[-1].data),
    ) == ("light", "turn_off", {"entity_id": "light.lamp"})
    assert controller.flags.activated is False


@pytest.mark.asyncio
async def test_activation_resolves_numeric_target_entities_at_command_time(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Current numeric entity states replace fixed Activation fallbacks."""
    config = _device_config(
        ["light.lamp"],
        targets={"light.lamp": {"state": "on", "brightness_pct": 60}},
    )
    config.update(
        {
            "profile_strategy": "mode",
            "mode_entity": "select.room_mode",
            "mode_profiles": {"Day": "default", "Night": "night"},
            "profiles": {
                "night": {
                    "name": "Night",
                    "activation_targets": {
                        "light.lamp": {
                            "state": "on",
                            "brightness_pct": 45,
                            const.CONF_BRIGHTNESS_PCT_ENTITY: "sensor.room_level",
                            "color_temp_kelvin": 2700,
                            const.CONF_COLOR_TEMP_KELVIN_ENTITY: ("number.room_kelvin"),
                        }
                    },
                }
            },
        }
    )
    controller = make_controller(config)
    service_recorder.register(hass, "light", "turn_on")
    hass.states.async_set("light.lamp", "off")
    hass.states.async_set("select.room_mode", "Night")
    hass.states.async_set("sensor.room_level", "37.5")
    hass.states.async_set("number.room_kelvin", "4200.6")

    assert controller._dynamic_target_entities() == {
        "sensor.room_level",
        "number.room_kelvin",
    }
    assert await controller.async_activate(reason="dynamic target") is True
    assert dict(service_recorder.calls[-1].data) == {
        "entity_id": "light.lamp",
        "brightness_pct": 37.5,
        "color_temp_kelvin": 4201,
    }
    diagnostics = controller.status["dynamic_targets"]["light.lamp"]
    assert diagnostics["brightness_pct"] == {
        "source_entity": "sensor.room_level",
        "source": "entity",
        "status": "resolved",
        "value": 37.5,
        "detail": "Current entity state supplied the Activation target",
    }
    assert diagnostics["color_temp_kelvin"]["value"] == 4201


def test_dynamic_target_failures_use_fallback_or_omit_unsafe_attribute(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Unavailable, non-numeric, and out-of-range helpers fail safely."""
    controller = make_controller(_device_config(["light.lamp"]))
    hass.states.async_set("sensor.room_level", "unavailable")
    hass.states.async_set("sensor.room_kelvin", "hot")
    raw_target = {
        "state": "on",
        "brightness_pct": 60,
        const.CONF_BRIGHTNESS_PCT_ENTITY: "sensor.room_level",
        "color_temp_kelvin": 3000,
        const.CONF_COLOR_TEMP_KELVIN_ENTITY: "sensor.room_kelvin",
    }

    assert controller._resolve_dynamic_target("light.lamp", raw_target) == {
        "state": "on",
        "brightness_pct": 60.0,
        "color_temp_kelvin": 3000,
    }
    diagnostics = controller.status["dynamic_targets"]["light.lamp"]
    assert diagnostics["brightness_pct"]["status"] == "unavailable"
    assert diagnostics["brightness_pct"]["source"] == "fixed_fallback"
    assert diagnostics["color_temp_kelvin"]["status"] == "non_numeric"

    hass.states.async_set("sensor.room_level", "101")
    hass.states.async_set("sensor.room_kelvin", "999")
    controller._resolve_dynamic_target("light.lamp", raw_target)
    diagnostics = controller.status["dynamic_targets"]["light.lamp"]
    assert diagnostics["brightness_pct"]["status"] == "out_of_range"
    assert diagnostics["color_temp_kelvin"]["status"] == "out_of_range"

    assert controller._resolve_dynamic_target(
        "light.lamp",
        {
            "state": "on",
            const.CONF_BRIGHTNESS_PCT_ENTITY: "sensor.missing",
        },
    ) == {"state": "on"}
    omitted = controller.status["dynamic_targets"]["light.lamp"]["brightness_pct"]
    assert omitted["status"] == "missing"
    assert omitted["source"] == "omitted"


def test_all_set_and_group_equality_use_resolved_dynamic_targets(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Indicators and group transport never compare raw reference keys."""
    controller = make_controller(
        _device_config(
            ["light.one", "light.two"],
            targets={
                "light.one": {
                    "state": "on",
                    "brightness_pct": 10,
                    const.CONF_BRIGHTNESS_PCT_ENTITY: "sensor.level_one",
                },
                "light.two": {
                    "state": "on",
                    "brightness_pct": 20,
                    const.CONF_BRIGHTNESS_PCT_ENTITY: "sensor.level_two",
                },
            },
            behavior={
                "indicator": "all_set",
                "zigbee_group_entity": "light.room_group",
                "zigbee_group_members": ["light.one", "light.two"],
            },
        )
    )
    hass.states.async_set("sensor.level_one", "50")
    hass.states.async_set("sensor.level_two", "50")
    hass.states.async_set("light.one", "on", {"brightness": 127.5})
    hass.states.async_set("light.two", "on", {"brightness": 127.5})
    hass.states.async_set(
        "light.room_group",
        "on",
        {
            "entity_id": ["light.one", "light.two"],
            "supported_color_modes": ["brightness"],
        },
    )

    assert controller._dynamic_target_entities() == {
        "sensor.level_one",
        "sensor.level_two",
    }
    assert controller.is_active is True
    targets = {
        entity_id: controller._activation_target_for_entity("default", entity_id)
        for entity_id in ("light.one", "light.two")
    }
    grouped, selected = controller._group_transport_targets(
        targets, operation="activate"
    )
    assert selected is True
    assert grouped == {"light.room_group": {"state": "on", "brightness_pct": 50.0}}


def test_period_boundary_listeners_use_offset_clock_and_solar_trackers(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime period boundaries stay on HA's DST-aware recurring trackers."""
    clock_calls: list[dict[str, Any]] = []
    solar_calls: list[tuple[str, timedelta]] = []

    def track_time(
        _hass: HomeAssistant,
        _action: Callable[..., Any],
        *,
        hour: int,
        minute: int,
        second: int,
    ) -> Mock:
        clock_calls.append({"hour": hour, "minute": minute, "second": second})
        return Mock()

    def track_sunrise(
        _hass: HomeAssistant,
        _action: Callable[..., Any],
        offset: timedelta,
    ) -> Mock:
        solar_calls.append(("sunrise", offset))
        return Mock()

    def track_sunset(
        _hass: HomeAssistant,
        _action: Callable[..., Any],
        offset: timedelta,
    ) -> Mock:
        solar_calls.append(("sunset", offset))
        return Mock()

    monkeypatch.setattr(controller_module, "async_track_time_change", track_time)
    monkeypatch.setattr(controller_module, "async_track_sunrise", track_sunrise)
    monkeypatch.setattr(controller_module, "async_track_sunset", track_sunset)
    config = _device_config([])
    config.update(
        {
            "profile_strategy": "period",
            "periods": [
                {
                    "start": "06:00:00",
                    const.CONF_PERIOD_START_EVENT: "time",
                    const.CONF_PERIOD_START_OFFSET: -1800,
                },
                {
                    "start": "00:00:00",
                    const.CONF_PERIOD_START_EVENT: "sunrise",
                    const.CONF_PERIOD_START_OFFSET: -900,
                },
                {
                    "start": "00:00:00",
                    const.CONF_PERIOD_START_EVENT: "sunset",
                    const.CONF_PERIOD_START_OFFSET: 1200,
                },
            ],
        }
    )
    controller = make_controller(config)

    controller._attach_time_listeners()

    assert clock_calls == [{"hour": 5, "minute": 30, "second": 0}]
    assert solar_calls == [
        ("sunrise", timedelta(seconds=-900)),
        ("sunset", timedelta(seconds=1200)),
    ]


@pytest.mark.asyncio
async def test_exact_target_skips_service_but_force_sends_it(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Reported exact state suppresses ordinary calls, never forced calls."""
    controller = make_controller(_device_config(["light.lamp"]))
    service_recorder.register(hass, "light", "turn_on")
    hass.states.async_set("light.lamp", "on", {"brightness": 128})
    target = {"state": "on", "brightness_pct": 50}

    await controller._async_apply_target(
        "light.lamp", target, 0, False, Context(), False
    )
    assert service_recorder.calls == []

    await controller._async_apply_target(
        "light.lamp", target, 0, False, Context(), True
    )
    assert len(service_recorder.calls) == 1
    assert dict(service_recorder.calls[0].data) == {
        "entity_id": "light.lamp",
        "brightness_pct": 50,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entity_id", "target", "registrations", "expected"),
    [
        (
            "fan.ceiling",
            {"state": "on", "percentage": 37},
            [("fan", "turn_on")],
            [("fan", "turn_on", {"entity_id": "fan.ceiling", "percentage": 37})],
        ),
        (
            "cover.blind",
            {"state": "position", "position": 60, "tilt_position": 20},
            [
                ("cover", "set_cover_position"),
                ("cover", "set_cover_tilt_position"),
            ],
            [
                (
                    "cover",
                    "set_cover_position",
                    {"entity_id": "cover.blind", "position": 60},
                ),
                (
                    "cover",
                    "set_cover_tilt_position",
                    {"entity_id": "cover.blind", "tilt_position": 20},
                ),
            ],
        ),
        (
            "button.scene",
            {"state": "press"},
            [("button", "press")],
            [("button", "press", {"entity_id": "button.scene"})],
        ),
        (
            "group.downstairs",
            {"state": "off"},
            [("homeassistant", "turn_off")],
            [
                (
                    "homeassistant",
                    "turn_off",
                    {"entity_id": "group.downstairs"},
                )
            ],
        ),
    ],
)
async def test_capability_targets_use_expected_ha_service_payloads(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
    entity_id: str,
    target: dict[str, Any],
    registrations: list[tuple[str, str]],
    expected: list[tuple[str, str, dict[str, Any]]],
) -> None:
    """Capability-specific target shapes map to the intended HA services."""
    controller = make_controller(_device_config([entity_id]))
    for domain, service in registrations:
        service_recorder.register(hass, domain, service)

    await controller._async_apply_target(entity_id, target, 0, False, Context(), True)

    assert [
        (call.domain, call.service, dict(call.data)) for call in service_recorder.calls
    ] == expected


class _KeywordOnlyChecker:
    """Model the current HA ConditionsChecker async_check interface."""

    def __init__(self, result: bool) -> None:
        self.result = result
        self.variables: list[dict[str, Any] | None] = []

    def async_check(self, *, variables: dict[str, Any] | None = None) -> bool:
        """Require the keyword-only variables API available in HA 2026.6.4."""
        self.variables.append(variables)
        return self.result


@pytest.mark.asyncio
async def test_blockers_are_or_semantics_with_current_async_check_api(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Any true blocker rejects an operation and uses HA's keyword-only API."""
    controller = make_controller()
    false_checker = _KeywordOnlyChecker(False)
    true_checker = _KeywordOnlyChecker(True)
    variables = {"trigger": {"id": "motion"}}

    assert controller._blockers_allow([false_checker], variables) is True
    assert controller._blockers_allow([false_checker, true_checker], variables) is False
    assert true_checker.variables == [variables]

    hass.states.async_set("binary_sensor.a", "off")
    hass.states.async_set("binary_sensor.b", "on")
    compiled = await controller._async_compile_conditions(
        [
            {
                "condition": "state",
                "entity_id": "binary_sensor.a",
                "state": "on",
            },
            {
                "condition": "state",
                "entity_id": "binary_sensor.b",
                "state": "on",
            },
        ],
        "Activation",
    )
    assert controller._blockers_allow(compiled, None) is False
    hass.states.async_set("binary_sensor.b", "off")
    assert controller._blockers_allow(compiled, None) is True
    for checker in compiled:
        checker.async_unload()


@pytest.mark.asyncio
async def test_pause_and_runtime_latches_block_normally_but_force_bypasses(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pause/disable latches reject only non-forced entry points."""
    controller = make_controller()
    activate = AsyncMock()
    turn_off = AsyncMock()
    monkeypatch.setattr(controller, "_async_execute_activation", activate)
    monkeypatch.setattr(controller, "_async_execute_turn_off", turn_off)

    controller.flags.paused = True
    assert await controller.async_activate() is False
    assert await controller.async_activate(force=True) is True
    activate.assert_awaited_once()

    controller.flags.activated = True
    assert await controller.async_turn_off() is False
    assert await controller.async_turn_off(force=True) is True
    turn_off.assert_awaited_once()

    controller.flags.paused = False
    controller.flags.off_disabled = True
    assert await controller.async_turn_off() is False
    assert await controller.async_turn_off(force=True) is True
    assert turn_off.await_count == 2


@pytest.mark.asyncio
async def test_pause_or_activation_disable_suppresses_accepted_delayed_activation(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delay becoming due cannot issue commands while Activation is paused."""
    controller = make_controller()
    execute = AsyncMock()
    monkeypatch.setattr(controller, "_async_execute_activation", execute)

    controller.flags.paused = True
    await controller._async_delayed_activation(
        "motion became active", None, None, "binary_sensor.motion", None
    )
    execute.assert_not_awaited()
    assert controller.flags.last_reason.endswith(
        "Delayed Activation disabled by a runtime latch"
    )

    controller.flags.paused = False
    controller.flags.activation_disabled = True
    await controller._async_delayed_activation(
        "motion became active", None, None, "binary_sensor.motion", None
    )
    execute.assert_not_awaited()

    controller.flags.activation_disabled = False
    controller.flags.manual_off_latched = True
    await controller._async_delayed_activation(
        "motion became active", None, None, "binary_sensor.motion", None
    )
    execute.assert_not_awaited()

    controller.config["activation_blockers"]["manual_off"] = True
    controller.config["behavior"]["activator_ignore_activation_conditions"] = True
    await controller._async_delayed_activation(
        "Activator command",
        None,
        None,
        None,
        {"state": "on"},
        "activator",
    )
    execute.assert_awaited_once()

    execute.reset_mock()
    controller.flags.manual_off_latched = False
    await controller._async_delayed_activation(
        "motion became active", None, None, "binary_sensor.motion", None
    )
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_elapsed_refresh_occurs_only_after_acceptance_gates(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rejected attempts do not move elapsed deadlines; accepted events do."""
    controller = make_controller()
    refresh = Mock()
    execute = AsyncMock()
    monkeypatch.setattr(controller, "_refresh_elapsed_timer", refresh)
    monkeypatch.setattr(controller, "_async_execute_activation", execute)

    controller.flags.paused = True
    assert await controller.async_activate(reason="paused") is False
    refresh.assert_not_called()

    controller.flags.paused = False
    controller._activation_checker = [_KeywordOnlyChecker(True)]
    assert await controller.async_activate(reason="blocked") is False
    refresh.assert_not_called()

    controller._activation_checker = [_KeywordOnlyChecker(False)]
    assert await controller.async_activate(reason="accepted") is True
    refresh.assert_called_once()

    controller.flags.activated = True
    assert await controller.async_activate(reason="already active") is False
    assert refresh.call_count == 2


@pytest.mark.parametrize(
    ("entity_id", "configured", "command", "expected"),
    [
        (
            "light.lamp",
            {"state": "on", "brightness_pct": 80},
            {"state": "on", "brightness_pct": 15, "rgb_color": [1, 2, 3]},
            {"state": "on", "brightness_pct": 15, "rgb_color": [1, 2, 3]},
        ),
        (
            "fan.ceiling",
            {"state": "on", "percentage": 80},
            {"state": "on", "brightness_pct": 25},
            {"state": "on", "percentage": 25},
        ),
        (
            "cover.blind",
            {"state": "position", "position": 80},
            {"state": "on", "tilt_position": 33},
            {"state": "tilt", "tilt_position": 33},
        ),
        (
            "button.scene",
            {"state": "press"},
            {"state": "on"},
            {"state": "press"},
        ),
        (
            "switch.plug",
            {"state": "on"},
            {"state": "off"},
            {"state": "off"},
        ),
    ],
)
def test_activator_commands_override_targets_by_capability(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    entity_id: str,
    configured: dict[str, Any],
    command: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    """Activator attributes are forwarded only where the capability supports them."""
    controller = make_controller(_device_config([entity_id]))
    attributes: dict[str, Any] = {}
    if entity_id.startswith("light."):
        attributes["supported_color_modes"] = ["rgb"]
    elif entity_id.startswith("fan."):
        attributes["supported_features"] = int(FanEntityFeature.SET_SPEED)
    elif entity_id.startswith("cover."):
        attributes["supported_features"] = int(
            CoverEntityFeature.OPEN
            | CoverEntityFeature.SET_POSITION
            | CoverEntityFeature.SET_TILT_POSITION
        )
    hass.states.async_set(entity_id, "off", attributes)
    assert (
        controller._activator_target_for_entity(entity_id, configured, command)
        == expected
    )


def test_plain_activator_on_uses_scene_unless_group_on_is_enabled(
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Plain activator on preserves captured targets unless Group On is selected."""
    configured = {"state": "on", "brightness_pct": 72}
    controller = make_controller(_device_config(["light.lamp"]))
    assert (
        controller._activator_target_for_entity(
            "light.lamp", configured, {"state": "on"}
        )
        == configured
    )

    controller.config["behavior"]["activator_group_on"] = True
    assert controller._activator_target_for_entity(
        "light.lamp", configured, {"state": "on"}
    ) == {"state": "on"}


@pytest.mark.asyncio
async def test_restore_uses_pre_activation_snapshot(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restore reapplies complete snapshots for both initially-on and off devices."""
    controller = make_controller(
        _device_config(
            ["light.preexisting", "light.was_off"],
            behavior={"off_method": "restore"},
        )
    )
    hass.states.async_set(
        "light.preexisting",
        "on",
        {"brightness": 204, "color_temp_kelvin": 3000},
    )
    hass.states.async_set("light.was_off", "off")
    apply_targets = AsyncMock()
    monkeypatch.setattr(controller, "_async_apply_targets", apply_targets)

    await controller._async_execute_activation(
        reason="activate",
        transition=None,
        context=None,
        source_entity=None,
        genuine_transition=True,
        force_operation=False,
    )
    apply_targets.reset_mock()
    await controller._async_execute_turn_off(
        reason="restore",
        transition=None,
        context=None,
        force_operation=False,
        source_kind="service",
    )

    targets = apply_targets.await_args.args[0]
    assert targets == {
        "light.preexisting": {
            "state": "on",
            "brightness_pct": 80.0,
            "color_temp_kelvin": 3000,
        },
        "light.was_off": {"state": "off"},
    }
    assert apply_targets.await_args.kwargs["force_operation"] is True


@pytest.mark.asyncio
async def test_preserve_preexisting_excludes_device_from_restore_and_preset(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Initially-on devices stay outside all configured turn-off target sets."""
    controller = make_controller(
        _device_config(
            ["light.preexisting", "light.was_off"],
            off_targets={
                "light.preexisting": {"state": "on", "brightness_pct": 10},
                "light.was_off": {"state": "on", "brightness_pct": 10},
            },
            behavior={
                "off_method": "restore",
                "preserve_preexisting_on": True,
            },
        )
    )
    hass.states.async_set("light.preexisting", "on", {"brightness": 200})
    hass.states.async_set("light.was_off", "off")
    apply_targets = AsyncMock()
    monkeypatch.setattr(controller, "_async_apply_targets", apply_targets)
    await controller._async_execute_activation(
        reason="activate",
        transition=None,
        context=None,
        source_entity=None,
        genuine_transition=True,
        force_operation=False,
    )

    apply_targets.reset_mock()
    await controller._async_execute_turn_off(
        reason="restore",
        transition=None,
        context=None,
        force_operation=False,
        source_kind="service",
    )
    assert apply_targets.await_args.args[0] == {"light.was_off": {"state": "off"}}

    controller.flags.activated = True
    controller._preexisting_on = {"light.preexisting"}
    controller.config["behavior"]["off_method"] = "preset"
    apply_targets.reset_mock()
    await controller._async_execute_turn_off(
        reason="preset",
        transition=None,
        context=None,
        force_operation=False,
        source_kind="service",
    )
    assert apply_targets.await_args.args[0] == {
        "light.was_off": {"state": "on", "brightness_pct": 10}
    }


@pytest.mark.parametrize("wait_both", [False, True])
def test_stay_timer_grouping_and_wait_both_duration(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    wait_both: bool,
) -> None:
    """Aggregate stay timers follow separate or wait-for-both configuration."""
    controller = make_controller(
        _device_config(
            [],
            behavior={"wait_for_both": wait_both},
            turn_off={
                "all_motion_entities": ["binary_sensor.motion"],
                "motion_stay_seconds": 10,
                "all_contact_entities": ["binary_sensor.contact"],
                "contact_stay_seconds": 30,
            },
        )
    )
    hass.states.async_set("binary_sensor.motion", "off")
    hass.states.async_set("binary_sensor.contact", "off")
    scheduled: list[tuple[str, float, str, bool]] = []

    def capture_schedule(
        name: str,
        seconds: float,
        _action: Any,
        source: str,
        *,
        replace: bool = True,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        del payload
        scheduled.append((name, seconds, source, replace))

    monkeypatch.setattr(controller, "_schedule", capture_schedule)
    controller._update_stays_timers()

    if wait_both:
        assert len(scheduled) == 1
        assert scheduled[0][0] == "stay_both"
        assert scheduled[0][1] == pytest.approx(30.0, abs=0.2)
        assert scheduled[0][2:] == ("combined_stay", True)
    else:
        assert [(name, source, replace) for name, _, source, replace in scheduled] == [
            ("stay_motion", "motion_stay", True),
            ("stay_contact", "contact_stay", True),
        ]
        assert scheduled[0][1] == pytest.approx(10.0, abs=0.2)
        assert scheduled[1][1] == pytest.approx(30.0, abs=0.2)


def test_storage_payload_preserves_timer_and_transition_restart_shape(
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Durable payload retains absolute deadlines and transition endpoints."""
    controller = make_controller()
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    controller.flags.activated = True
    controller._deadlines["activation_delay"] = deadline
    controller._timer_sources["activation_delay"] = "motion"
    controller._timer_payloads["activation_delay"] = {
        "reason": "motion",
        "command_target": {"state": "on", "brightness_pct": 30},
    }
    controller._transition_state = {
        "targets": {"light.lamp": {"state": "on", "brightness_pct": 80}},
        "starts": {"light.lamp": {"state": "on", "brightness_pct": 10}},
        "started_at": datetime.now(UTC).isoformat(),
        "duration": 60.0,
        "interval": 2.0,
        "turning_off": False,
        "force_operation": True,
    }

    payload = controller._storage_payload()

    assert payload["flags"]["activated"] is True
    assert payload["timers"] == {
        "activation_delay": {
            "deadline": deadline.isoformat(),
            "source": "motion",
            "payload": {
                "reason": "motion",
                "command_target": {"state": "on", "brightness_pct": 30},
            },
        }
    }
    assert payload["transition"] == controller._transition_state


@pytest.mark.asyncio
async def test_async_start_restores_runtime_and_delegates_deadline_rebuild(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start restores persisted flags/errors and both durable job families."""
    timers = {
        "elapsed_off": {
            "deadline": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
            "source": "elapsed",
            "payload": {},
        }
    }
    transition = {
        "targets": {"light.lamp": {"state": "on"}},
        "starts": {"light.lamp": {"state": "off"}},
        "started_at": datetime.now(UTC).isoformat(),
        "duration": 30,
        "interval": 1,
    }
    controller = make_controller()
    controller._store = MemoryStore(
        {
            "flags": {"activated": True, "paused": True},
            "device_errors": {"light.lamp": "prior failure"},
            "prior_snapshot": {"light.lamp": {"state": "off"}},
            "preexisting_on": ["light.other"],
            "timers": timers,
            "transition": transition,
        }
    )
    restore_timers = Mock()
    restore_transition = Mock()
    monkeypatch.setattr(controller, "_restore_timers", restore_timers)
    monkeypatch.setattr(controller, "_restore_transition", restore_transition)
    monkeypatch.setattr(controller, "_async_prepare_conditions", AsyncMock())
    monkeypatch.setattr(controller, "_async_attach_advanced_triggers", AsyncMock())
    monkeypatch.setattr(controller, "_attach_state_listener", Mock())
    monkeypatch.setattr(controller, "_attach_time_listeners", Mock())
    monkeypatch.setattr(controller, "_reconcile_all_off", Mock())
    monkeypatch.setattr(controller, "_update_stays_timers", Mock())

    await controller.async_start()

    assert controller.flags.activated is True
    assert controller.flags.paused is True
    assert controller.status["device_errors"] == {"light.lamp": "prior failure"}
    assert controller._prior_snapshot == {"light.lamp": {"state": "off"}}
    assert controller._preexisting_on == {"light.other"}
    restore_timers.assert_called_once_with(timers)
    restore_transition.assert_called_once_with(transition)


@pytest.mark.asyncio
async def test_async_stop_saves_before_cancelling_jobs_and_unloads_resources(
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Stop writes durable state, then cancels listeners, timers, and transition."""
    controller = make_controller()
    store = MemoryStore()
    controller._store = store
    controller._started = True
    deadline = datetime.now(UTC) + timedelta(minutes=1)
    controller._deadlines["elapsed_off"] = deadline
    controller._timer_sources["elapsed_off"] = "elapsed"
    controller._timer_payloads["elapsed_off"] = {}
    cancelled: list[str] = []
    controller._timers["elapsed_off"] = lambda: cancelled.append("timer")
    controller._unsubscribers.append(lambda: cancelled.append("listener"))
    checker = Mock()
    controller._activation_checker = [checker]
    controller._transition_state = {
        "targets": {},
        "starts": {},
        "started_at": datetime.now(UTC).isoformat(),
        "duration": 60,
        "interval": 1,
        "turning_off": False,
        "force_operation": True,
    }
    controller._transition_task = asyncio.create_task(asyncio.sleep(3600))

    await controller.async_stop()

    assert store.saved[0]["timers"]["elapsed_off"]["deadline"] == deadline.isoformat()
    assert store.saved[0]["transition"] is not None
    assert sorted(cancelled) == ["listener", "timer"]
    checker.async_unload.assert_called_once_with()
    assert controller._timers == {}
    assert controller._transition_task is None
    assert controller._transition_state is not None


@pytest.mark.asyncio
async def test_state_reported_uses_new_state_for_illuminance(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unchanged state_reported events evaluate the event's new_state payload."""
    controller = make_controller(
        _device_config(
            [],
            activation={
                "illuminance_entities": ["sensor.lux"],
                "illuminance_below": 50,
            },
        )
    )
    activate = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_activate", activate)
    hass.states.async_set("sensor.lux", "20")
    state = hass.states.get("sensor.lux")
    assert state is not None

    await controller._async_handle_illuminance_report(
        Event(
            "state_reported",
            {"entity_id": "sensor.lux", "new_state": state},
        )
    )

    activate.assert_awaited_once()
    assert activate.await_args.kwargs["context"] is state.context
    assert activate.await_args.kwargs["source_kind"] == "illuminance"


@pytest.mark.asyncio
async def test_changed_illuminance_is_processed_from_state_changed(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changed lux values use state_changed; unchanged reports use state_reported."""
    controller = make_controller(
        _device_config(
            [],
            activation={
                "illuminance_entities": ["sensor.lux"],
                "illuminance_below": 50,
            },
            turn_off={
                "illuminance_entities": ["sensor.lux"],
                "illuminance_above": 100,
            },
        )
    )
    activate = AsyncMock()
    turn_off = AsyncMock()
    monkeypatch.setattr(controller, "async_activate", activate)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)
    hass.states.async_set("sensor.lux", "60")
    old = hass.states.get("sensor.lux")
    hass.states.async_set("sensor.lux", "20")
    new = hass.states.get("sensor.lux")
    assert old is not None
    assert new is not None

    await controller._async_handle_state_event(
        Event(
            "state_changed",
            {"entity_id": "sensor.lux", "old_state": old, "new_state": new},
        )
    )

    activate.assert_awaited_once()
    turn_off.assert_not_awaited()


@pytest.mark.asyncio
async def test_activator_attribute_command_bypasses_already_active_optimization(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Level/color activator commands forward even while the room is Activated."""
    controller = make_controller(
        _device_config(
            ["light.lamp"],
            targets={"light.lamp": {"state": "on", "brightness_pct": 40}},
        )
    )
    controller.flags.activated = True
    hass.states.async_set(
        "light.lamp",
        "on",
        {"brightness": 102, "supported_color_modes": ["brightness"]},
    )
    service_recorder.register(hass, "light", "turn_on")

    accepted = await controller.async_activate(
        reason="activator level",
        source_kind="activator",
        command_target={"state": "on", "brightness_pct": 75},
    )

    assert accepted is True
    assert dict(service_recorder.calls[-1].data) == {
        "entity_id": "light.lamp",
        "brightness_pct": 75,
    }


@pytest.mark.asyncio
async def test_preset_off_uses_its_own_transition_interval(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Alternative-off stepping has independent duration and cadence controls."""
    controller = make_controller(
        _device_config(
            ["light.lamp"],
            behavior={
                "off_method": "preset",
                "off_transition_seconds": 30,
                "off_transition_interval": 2.5,
                "transition_interval": 9,
            },
        )
    )
    hass.states.async_set("light.lamp", "on", {"brightness": 255})

    await controller._async_apply_targets(
        {"light.lamp": {"state": "on", "brightness_pct": 10}},
        turning_off=True,
        transition=None,
        context=None,
        force_operation=False,
    )

    assert controller._transition_state is not None
    assert controller._transition_state["duration"] == 30
    assert controller._transition_state["interval"] == 2.5
    await controller._cancel_transition()


@pytest.mark.asyncio
async def test_update_rebuilds_subscriptions_and_conditions(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hubitat-style Update unloads old resources and rebuilds every subscription."""
    controller = make_controller()
    removed: list[str] = []
    controller._unsubscribers = [
        lambda: removed.append("state"),
        lambda: removed.append("time"),
    ]
    activation_checker = Mock()
    off_checker = Mock()
    controller._activation_checker = [activation_checker]
    controller._off_checker = [off_checker]
    prepare = AsyncMock()
    triggers = AsyncMock()
    state_listener = Mock()
    time_listeners = Mock()
    evaluate = AsyncMock()
    monkeypatch.setattr(controller, "_async_prepare_conditions", prepare)
    monkeypatch.setattr(controller, "_async_attach_advanced_triggers", triggers)
    monkeypatch.setattr(controller, "_attach_state_listener", state_listener)
    monkeypatch.setattr(controller, "_attach_time_listeners", time_listeners)
    monkeypatch.setattr(controller, "async_evaluate", evaluate)

    await controller.async_update()

    assert removed == ["state", "time"]
    activation_checker.async_unload.assert_called_once_with()
    off_checker.async_unload.assert_called_once_with()
    prepare.assert_awaited_once_with()
    triggers.assert_awaited_once_with()
    state_listener.assert_called_once_with()
    time_listeners.assert_called_once_with()
    evaluate.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_command_failure_is_diagnostic_and_later_success_clears_it(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Per-device service failures are retained without crashing the room pipeline."""
    controller = make_controller(_device_config(["light.lamp"]))

    async def fail(_call: Any) -> None:
        raise HomeAssistantError("driver rejected command")

    hass.services.async_register("light", "turn_on", fail)
    await controller._async_apply_target(
        "light.lamp",
        {"state": "on", "brightness_pct": 10},
        0,
        False,
        Context(),
        True,
    )
    assert controller.status["device_errors"] == {
        "light.lamp": "HomeAssistantError: driver rejected command"
    }

    async def succeed(_call: Any) -> None:
        return None

    hass.services.async_register("light", "turn_on", succeed)
    await controller._async_apply_target(
        "light.lamp",
        {"state": "on", "brightness_pct": 10},
        0,
        False,
        Context(),
        True,
    )
    assert controller.status["device_errors"] == {}


def test_manual_off_requires_a_real_off_to_on_transition_to_clear(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Attribute-only reports while on do not impersonate manual-on reset."""
    controller = make_controller(
        _device_config(
            ["light.first", "light.second"],
            behavior={"manual_off_lockout": True},
        )
    )
    controller.flags.activated = True
    controller.flags.manual_off_latched = True

    hass.states.async_set("light.first", "on", {"brightness": 80})
    old = hass.states.get("light.first")
    hass.states.async_set("light.first", "on", {"brightness": 120})
    controller._handle_external_control_change(
        "light.first", old, hass.states.get("light.first")
    )
    assert controller.flags.manual_off_latched is True

    hass.states.async_set("light.second", "off")
    old = hass.states.get("light.second")
    hass.states.async_set("light.second", "on")
    controller._handle_external_control_change(
        "light.second", old, hass.states.get("light.second")
    )
    assert controller.flags.manual_off_latched is False


def test_level_override_uses_level_target_and_optional_physical_origin(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Only qualifying level events different from Activation level latch override."""
    controller = make_controller(
        _device_config(
            ["light.lamp"],
            targets={
                "light.lamp": {"state": "on", "brightness_pct": 40},
            },
            behavior={
                "manual_level_override": True,
                "manual_level_physical_only": True,
            },
        )
    )
    controller.flags.activated = True

    # An automation-originated event is ignored when physical-only is selected.
    hass.states.async_set("light.lamp", "on", {"brightness": 102})
    old = hass.states.get("light.lamp")
    hass.states.async_set(
        "light.lamp",
        "on",
        {"brightness": 180},
        context=Context(user_id="automation-user"),
    )
    controller._handle_external_control_change(
        "light.lamp", old, hass.states.get("light.lamp")
    )
    assert controller.flags.level_override_latched is False

    # A physical event at the configured level is not an override.
    old = hass.states.get("light.lamp")
    hass.states.async_set("light.lamp", "on", {"brightness": 103})
    controller._handle_external_control_change(
        "light.lamp", old, hass.states.get("light.lamp")
    )
    assert controller.flags.level_override_latched is False

    # A physical level different from the Activation target latches until off.
    old = hass.states.get("light.lamp")
    hass.states.async_set("light.lamp", "on", {"brightness": 180})
    controller._handle_external_control_change(
        "light.lamp", old, hass.states.get("light.lamp")
    )
    assert controller.flags.level_override_latched is True

    old = hass.states.get("light.lamp")
    hass.states.async_set("light.lamp", "on", {"brightness": 102})
    controller._handle_external_control_change(
        "light.lamp", old, hass.states.get("light.lamp")
    )
    assert controller.flags.level_override_latched is True


@pytest.mark.asyncio
async def test_restore_does_not_capture_stateless_buttons_but_honors_off_column(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Buttons have no captured state; their explicit Off action stays independent."""
    controller = make_controller(
        _device_config(
            ["light.lamp", "button.scene"],
            off_targets={"button.scene": {"state": "press"}},
            behavior={"off_method": "restore"},
        )
    )
    hass.states.async_set("light.lamp", "off")
    hass.states.async_set("button.scene", "2026-07-19T12:00:00+00:00")
    apply_targets = AsyncMock()
    monkeypatch.setattr(controller, "_async_apply_targets", apply_targets)

    await controller._async_execute_activation(
        reason="motion",
        transition=None,
        context=None,
        source_entity=None,
        genuine_transition=True,
        force_operation=False,
    )
    assert controller._prior_snapshot == {"light.lamp": {"state": "off"}}

    apply_targets.reset_mock()
    await controller._async_execute_turn_off(
        reason="restore",
        transition=None,
        context=None,
        force_operation=False,
        source_kind="service",
    )
    assert apply_targets.await_args.args[0]["button.scene"] == {"state": "press"}


@pytest.mark.asyncio
async def test_pause_cancels_transition_and_suppresses_pending_grace(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pause cannot leak commands from an in-flight transition or grace deadline."""
    controller = make_controller(_device_config(["light.lamp"]))
    transition_task = asyncio.create_task(asyncio.sleep(3600))
    controller._transition_task = transition_task
    controller._transition_state = {"kind": "off_preset"}

    await controller.async_set_paused(True)

    assert transition_task.cancelled()
    assert controller._transition_task is None
    assert controller._transition_state is None
    assert controller.flags.paused is True

    controller._preexisting_on = {"light.lamp"}
    apply_targets = AsyncMock()
    monkeypatch.setattr(controller, "_async_apply_targets", apply_targets)
    await controller._async_final_hard_off(None)

    apply_targets.assert_not_awaited()
    assert controller._preexisting_on == set()
    assert controller.flags.last_reason.endswith(
        "Final hard off disabled by a runtime latch"
    )


@pytest.mark.asyncio
async def test_restored_stay_rechecks_current_sensor_truth_before_turn_off(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An overdue persisted stay cannot beat post-restart sensor reconciliation."""
    controller = make_controller(
        _device_config(
            [],
            turn_off={
                "all_motion_entities": ["binary_sensor.motion"],
                "motion_stay_seconds": 30,
            },
        )
    )
    controller._stay_started_at["motion"] = datetime.now(UTC) - timedelta(minutes=5)
    overdue = {
        "stay_motion": {
            "deadline": (datetime.now(UTC) - timedelta(minutes=4)).isoformat(),
            "source": "motion_stay",
            "payload": {},
        }
    }
    hass.states.async_set("binary_sensor.motion", "on")

    controller._restore_timers(overdue)
    controller._update_stays_timers()

    assert controller._timers == {}
    assert controller._deadlines == {}
    assert controller._stay_started_at == {}

    turn_off_locked = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "_async_turn_off_locked", turn_off_locked)
    await controller._async_stay_due("motion_stay")
    turn_off_locked.assert_not_awaited()


@pytest.mark.asyncio
async def test_stepped_transition_uses_absolute_cadence_and_post_completion_grace(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Command latency does not accumulate and grace starts after the final call."""
    controller = make_controller(_device_config(["light.lamp"]))
    base = datetime(2026, 7, 19, 12, tzinfo=UTC)
    now = [base]
    sleeps: list[float] = []
    command_offsets: list[float] = []
    grace_schedules: list[tuple[float, float]] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += timedelta(seconds=seconds)

    async def delayed_command(*_args: Any, **_kwargs: Any) -> None:
        command_offsets.append((now[0] - base).total_seconds())
        now[0] += timedelta(seconds=0.3)

    def capture_schedule(
        _name: str,
        seconds: float,
        _action: Callable[[], Any],
        _source: str,
        **_kwargs: Any,
    ) -> None:
        grace_schedules.append(((now[0] - base).total_seconds(), seconds))

    monkeypatch.setattr(controller_module.dt_util, "utcnow", lambda: now[0])
    monkeypatch.setattr(controller_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(controller, "_async_apply_target", delayed_command)
    monkeypatch.setattr(controller, "_schedule", capture_schedule)
    controller._transition_task = asyncio.current_task()
    controller._transition_state = {"kind": "off_preset"}

    await controller._async_stepped_transition(
        {"light.lamp": {"state": "on", "brightness_pct": 100}},
        {"light.lamp": {"state": "on", "brightness_pct": 0}},
        base,
        2,
        1,
        True,
        None,
        False,
        5,
    )

    assert sleeps == pytest.approx([1.0, 0.7])
    assert command_offsets == pytest.approx([1.0, 2.0])
    assert grace_schedules == pytest.approx([(2.3, 5.0)])


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_non_finite_helper_values_fail_closed(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    value: str,
) -> None:
    """Malformed numeric helpers cannot trigger lux logic or build invalid timers."""
    controller = make_controller(
        _device_config(
            [],
            turn_off={
                "elapsed_entity": "sensor.elapsed",
                "elapsed_seconds": 60,
            },
        )
    )
    hass.states.async_set("sensor.elapsed", value)
    hass.states.async_set("sensor.threshold", value)

    assert controller._numeric_matches(value, below=50) is False
    assert controller._numeric_matches("20", below=value) is False
    assert (
        controller._threshold_value(
            {
                "illuminance_below_entity": "sensor.threshold",
                "illuminance_below": 50,
            },
            "illuminance_below",
            "illuminance_below_entity",
        )
        == 50
    )
    controller._refresh_elapsed_timer(None)
    assert controller._timers == {}
    assert controller._deadlines == {}


@pytest.mark.asyncio
async def test_stateless_button_commands_are_never_state_optimized_away(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Repeated Activation presses and an explicit Off press are all emitted."""
    controller = make_controller(
        _device_config(
            ["button.scene"],
            targets={"button.scene": {"state": "press"}},
            off_targets={"button.scene": {"state": "press"}},
        )
    )
    hass.states.async_set("button.scene", "2026-07-19T12:00:00+00:00")
    service_recorder.register(hass, "button", "press")
    context = Context()

    for turning_off in (False, False, True):
        await controller._async_apply_target(
            "button.scene",
            {"state": "press"},
            0,
            turning_off,
            context,
            False,
        )

    assert [(call.domain, call.service) for call in service_recorder.calls] == [
        ("button", "press"),
        ("button", "press"),
        ("button", "press"),
    ]


@pytest.mark.asyncio
async def test_indicator_truth_table_and_indicator_only_participation(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """All indicator modes are independent from Act/Off command participation."""
    config = _device_config(["light.load", "light.indicator"])
    config["device_settings"]["light.indicator"].update(
        {"activate": False, "turn_off": False}
    )
    config["behavior"] = {
        "indicator": "last_command",
        "indicator_entities": ["light.load", "light.indicator"],
    }
    controller = make_controller(config)
    hass.states.async_set("light.load", "off")
    hass.states.async_set("light.indicator", "on")
    service_recorder.register(hass, "light", "turn_on")

    await controller.async_activate(reason="ordinary motion", source_kind="motion")
    assert [call.data["entity_id"] for call in service_recorder.calls] == ["light.load"]
    assert controller.flags.activated is True
    assert controller.flags.activator_active is False
    assert controller.is_active is False

    controller.flags.activator_active = True
    assert controller.is_active is True

    controller.config["behavior"]["indicator"] = "all_on"
    assert controller.is_active is False
    controller.config["behavior"]["indicator"] = "any_on"
    assert controller.is_active is True

    hass.states.async_set("light.load", "on")
    controller.config["behavior"]["indicator"] = "all_on"
    assert controller.is_active is True
    controller.config["behavior"]["indicator"] = "all_set"
    assert controller.is_active is True


def test_elapsed_from_first_and_last_have_distinct_deadline_policy(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First preserves its baseline; last replaces the one named elapsed job."""
    controller = make_controller(
        _device_config(
            [],
            turn_off={"elapsed_seconds": 30, "elapsed_from": "first"},
        )
    )
    base = datetime(2026, 7, 19, 12, tzinfo=UTC)
    now = [base]
    cancelled: list[bool] = []

    def fake_call_later(
        _hass: HomeAssistant,
        _seconds: float,
        _callback: Callable[[datetime], None],
    ) -> Callable[[], None]:
        def cancel() -> None:
            cancelled.append(True)

        return cancel

    monkeypatch.setattr(controller_module.dt_util, "utcnow", lambda: now[0])
    monkeypatch.setattr(controller_module, "async_call_later", fake_call_later)

    controller._refresh_elapsed_timer(None)
    first_deadline = controller._deadlines["elapsed_off"]
    assert first_deadline == base + timedelta(seconds=30)

    now[0] += timedelta(seconds=10)
    controller._refresh_elapsed_timer(None)
    assert controller._deadlines["elapsed_off"] == first_deadline
    assert cancelled == []

    controller.config["turn_off"]["elapsed_from"] = "last"
    controller._refresh_elapsed_timer(None)
    assert controller._deadlines["elapsed_off"] == base + timedelta(seconds=40)
    assert cancelled == [True]


@pytest.mark.asyncio
async def test_delayed_activation_coalesces_latest_event_and_resolves_due_profile(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One replaceable delay survives and uses the profile current at its deadline."""
    config = _device_config(
        ["light.lamp"],
        behavior={"activation_delay": 5},
    )
    config.update(
        {
            "profile_strategy": "mode",
            "mode_entity": "input_select.mode",
            "mode_profiles": {"Day": "default", "Night": "night"},
            "profiles": {
                "default": {
                    "name": "Default",
                    "activation_targets": {
                        "light.lamp": {"state": "on", "brightness_pct": 20}
                    },
                    "off_targets": {},
                },
                "night": {
                    "name": "Night",
                    "activation_targets": {
                        "light.lamp": {"state": "on", "brightness_pct": 80}
                    },
                    "off_targets": {},
                },
            },
        }
    )
    controller = make_controller(config)
    base = datetime(2026, 7, 19, 12, tzinfo=UTC)
    now = [base]
    callbacks: list[Callable[[datetime], None]] = []
    cancelled: list[int] = []

    def fake_call_later(
        _hass: HomeAssistant,
        _seconds: float,
        callback: Callable[[datetime], None],
    ) -> Callable[[], None]:
        index = len(callbacks)
        callbacks.append(callback)
        return lambda: cancelled.append(index)

    monkeypatch.setattr(controller_module.dt_util, "utcnow", lambda: now[0])
    monkeypatch.setattr(controller_module, "async_call_later", fake_call_later)
    hass.states.async_set("input_select.mode", "Day")
    hass.states.async_set("light.lamp", "off")
    service_recorder.register(hass, "light", "turn_on")

    assert await controller.async_activate(reason="first", source_kind="motion")
    assert controller._deadlines["activation_delay"] == base + timedelta(seconds=5)

    now[0] += timedelta(seconds=1)
    assert await controller.async_activate(reason="second", source_kind="contact")
    due = base + timedelta(seconds=6)
    assert controller._deadlines["activation_delay"] == due
    assert controller._timer_payloads["activation_delay"]["reason"] == "second"
    assert cancelled == [0]

    now[0] += timedelta(seconds=1)
    controller.flags.activation_disabled = True
    assert not await controller.async_activate(reason="blocked", source_kind="motion")
    assert controller._deadlines["activation_delay"] == due
    assert controller._timer_payloads["activation_delay"]["reason"] == "second"
    assert cancelled == [0]

    controller.flags.activation_disabled = False
    hass.states.async_set("input_select.mode", "Night")
    now[0] = due
    callbacks[-1](now[0])
    await hass.async_block_till_done()

    assert len(service_recorder.calls) == 1
    assert dict(service_recorder.calls[0].data) == {
        "entity_id": "light.lamp",
        "brightness_pct": 80,
    }
    assert controller.active_profile == "night"
    assert controller.flags.last_reason == "second; delayed"


@pytest.mark.asyncio
async def test_profile_change_retimes_stay_from_original_start_only(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stay adopts profile duration without resetting or touching unrelated work."""
    config = _device_config(
        [],
        turn_off={
            "all_motion_entities": ["binary_sensor.motion"],
            "motion_stay_seconds": 10,
        },
    )
    config["profiles"] = {
        "default": {"name": "Default", "motion_stay_seconds": 10},
        "night": {"name": "Night", "motion_stay_seconds": 30},
    }
    controller = make_controller(config)
    base = datetime(2026, 7, 19, 12, tzinfo=UTC)
    now = [base]
    callbacks: list[Callable[[datetime], None]] = []

    def fake_call_later(
        _hass: HomeAssistant,
        _seconds: float,
        callback: Callable[[datetime], None],
    ) -> Callable[[], None]:
        callbacks.append(callback)
        return lambda: None

    monkeypatch.setattr(controller_module.dt_util, "utcnow", lambda: now[0])
    monkeypatch.setattr(controller_module, "async_call_later", fake_call_later)
    hass.states.async_set("binary_sensor.motion", "off")

    controller._update_stays_timers()
    assert controller._stay_started_at["motion"] == base
    assert controller._deadlines["stay_motion"] == base + timedelta(seconds=10)
    grace_deadline = base + timedelta(seconds=45)
    controller._deadlines["grace_off"] = grace_deadline
    controller._timers["grace_off"] = lambda: None

    now[0] += timedelta(seconds=2)
    await controller._async_profile_changed("night")

    assert controller._stay_started_at["motion"] == base
    assert controller._deadlines["stay_motion"] == base + timedelta(seconds=30)
    assert controller._deadlines["grace_off"] == grace_deadline
    assert controller.active_profile == "night"


@pytest.mark.asyncio
async def test_restore_transition_resumes_from_absolute_progress(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persisted transition resumes remaining ticks, not its elapsed prefix."""
    controller = make_controller(
        _device_config(
            ["light.lamp"],
            targets={"light.lamp": {"state": "on", "brightness_pct": 100}},
        )
    )
    base = datetime(2026, 7, 19, 12, tzinfo=UTC)
    now = [base + timedelta(seconds=5)]
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += timedelta(seconds=seconds)

    monkeypatch.setattr(controller_module.dt_util, "utcnow", lambda: now[0])
    monkeypatch.setattr(controller_module.asyncio, "sleep", fake_sleep)
    hass.states.async_set("light.lamp", "on", {"brightness": 0})
    service_recorder.register(hass, "light", "turn_on")

    controller._restore_transition(
        {
            "targets": {"light.lamp": {"state": "on", "brightness_pct": 100}},
            "starts": {"light.lamp": {"state": "on", "brightness_pct": 0}},
            "started_at": base.isoformat(),
            "duration": 10,
            "interval": 2,
            "turning_off": False,
            "force_operation": True,
            "kind": "activation",
            "config_signature": controller._config_signature(),
            "profile": controller.active_profile,
        }
    )
    task = controller._transition_task
    assert task is not None
    await task

    assert sleeps == pytest.approx([1.0, 2.0, 2.0])
    assert [call.data["brightness_pct"] for call in service_recorder.calls] == [
        60.0,
        80.0,
        100.0,
    ]
    assert controller._transition_task is None
    assert controller._transition_state is None


@pytest.mark.asyncio
async def test_overdue_restored_elapsed_timer_executes_once(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """An elapsed deadline due during downtime is consumed once on restoration."""
    controller = make_controller(_device_config(["light.lamp"]))
    controller.flags.activated = True
    hass.states.async_set("light.lamp", "on")
    service_recorder.register(hass, "light", "turn_off")

    controller._restore_timers(
        {
            "elapsed_off": {
                "deadline": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
                "source": "elapsed",
                "payload": {},
            }
        }
    )
    await hass.async_block_till_done()

    assert [(call.domain, call.service) for call in service_recorder.calls] == [
        ("light", "turn_off")
    ]
    assert controller.flags.activated is False
    assert "elapsed_off" not in controller._timers
    assert "elapsed_off" not in controller._deadlines


@pytest.mark.asyncio
async def test_dequeued_old_timer_generation_cannot_beat_replacement(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A due callback queued at the replacement boundary becomes inert."""
    controller = make_controller()
    callbacks: list[Callable[[datetime], None]] = []
    cancelled: list[int] = []
    executed: list[str] = []

    def fake_call_later(
        _hass: HomeAssistant,
        _seconds: float,
        callback: Callable[[datetime], None],
    ) -> Callable[[], None]:
        index = len(callbacks)
        callbacks.append(callback)
        return lambda: cancelled.append(index)

    async def old_action() -> None:
        executed.append("old")

    async def replacement_action() -> None:
        executed.append("replacement")

    monkeypatch.setattr(controller_module, "async_call_later", fake_call_later)
    controller._schedule("activation_delay", 5, old_action, "motion")
    callbacks[0](datetime.now(UTC))
    controller._schedule("activation_delay", 5, replacement_action, "contact")
    await hass.async_block_till_done()

    assert executed == []
    assert controller._timer_sources["activation_delay"] == "contact"

    callbacks[1](datetime.now(UTC))
    await hass.async_block_till_done()
    assert executed == ["replacement"]
    assert "activation_delay" not in controller._timers
    assert "activation_delay" not in controller._timer_generations


@pytest.mark.asyncio
async def test_dequeued_activation_waiting_on_lock_cannot_beat_replacement(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale delayed reducer rechecks its generation after acquiring the lock."""
    controller = make_controller(
        _device_config(["light.lamp"], behavior={"activation_delay": 5})
    )
    callbacks: list[Callable[[datetime], None]] = []
    entered_old_reducer = asyncio.Event()

    def fake_call_later(
        _hass: HomeAssistant,
        _seconds: float,
        callback: Callable[[datetime], None],
    ) -> Callable[[], None]:
        callbacks.append(callback)
        return lambda: None

    original_delayed_activation = controller._async_delayed_activation

    async def observed_delayed_activation(*args: Any, **kwargs: Any) -> None:
        entered_old_reducer.set()
        await original_delayed_activation(*args, **kwargs)

    monkeypatch.setattr(controller_module, "async_call_later", fake_call_later)
    monkeypatch.setattr(
        controller, "_async_delayed_activation", observed_delayed_activation
    )
    hass.states.async_set("light.lamp", "off")
    service_recorder.register(hass, "light", "turn_on")

    assert await controller.async_activate(reason="old", source_kind="motion")
    assert len(callbacks) == 1

    async with controller._lock:
        callbacks[0](datetime.now(UTC))
        await asyncio.wait_for(entered_old_reducer.wait(), timeout=1)
        assert await controller._async_activate_locked(
            reason="replacement",
            force=False,
            transition=None,
            context=None,
            source_entity=None,
            source_kind="contact",
            variables=None,
            command_target=None,
        )

    await hass.async_block_till_done()
    assert service_recorder.calls == []
    assert controller._timer_payloads["activation_delay"]["reason"] == "replacement"

    callbacks[1](datetime.now(UTC))
    await hass.async_block_till_done()
    assert [call.data["entity_id"] for call in service_recorder.calls] == ["light.lamp"]
    assert controller.flags.last_reason == "replacement; delayed"


@pytest.mark.asyncio
async def test_forced_stepped_transition_runs_from_already_paused_baseline(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forced/Test semantics bypass pre-existing latches for every transition tick."""
    controller = make_controller(
        _device_config(
            ["light.lamp"],
            targets={"light.lamp": {"state": "on", "brightness_pct": 70}},
            behavior={"transition_mode": "stepped"},
        )
    )
    base = datetime(2026, 7, 19, 12, tzinfo=UTC)
    now = [base]

    async def fake_sleep(seconds: float) -> None:
        now[0] += timedelta(seconds=seconds)

    monkeypatch.setattr(controller_module.dt_util, "utcnow", lambda: now[0])
    monkeypatch.setattr(controller_module.asyncio, "sleep", fake_sleep)
    controller.flags.paused = True
    hass.states.async_set("light.lamp", "off")
    service_recorder.register(hass, "light", "turn_on")

    assert await controller.async_activate(force=True, transition=1)
    task = controller._transition_task
    assert task is not None
    await task

    assert [dict(call.data) for call in service_recorder.calls] == [
        {"entity_id": "light.lamp", "brightness_pct": 70.0}
    ]
    assert controller.flags.activated is True


@pytest.mark.asyncio
async def test_internal_force_operation_does_not_bypass_pause(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Command forcing for scene steps is distinct from explicit latch bypass."""
    controller = make_controller(_device_config(["light.lamp"]))
    controller.flags.paused = True
    apply_target = AsyncMock()
    monkeypatch.setattr(controller, "_async_apply_target", apply_target)
    controller._transition_task = asyncio.current_task()
    controller._transition_state = {"kind": "scene", "turning_off": False}

    await controller._async_stepped_transition(
        {"light.lamp": {"state": "on", "brightness_pct": 80}},
        {"light.lamp": {"state": "on", "brightness_pct": 10}},
        datetime.now(UTC),
        5,
        1,
        False,
        None,
        True,
        0,
        False,
    )

    apply_target.assert_not_awaited()
    assert controller._transition_task is None


@pytest.mark.asyncio
async def test_stopping_blocks_transition_after_sleep_even_with_latch_bypass(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unload wins at a tick boundary even for an explicitly forced stream."""
    controller = make_controller(_device_config(["light.lamp"]))
    base = datetime(2026, 7, 20, 12, tzinfo=UTC)
    now = [base]
    apply_target = AsyncMock()

    async def begin_stopping(seconds: float) -> None:
        now[0] += timedelta(seconds=seconds)
        controller._stopping = True

    monkeypatch.setattr(controller_module.dt_util, "utcnow", lambda: now[0])
    monkeypatch.setattr(controller_module.asyncio, "sleep", begin_stopping)
    monkeypatch.setattr(controller, "_async_apply_target", apply_target)
    controller._transition_task = asyncio.current_task()
    controller._transition_state = {"kind": "activation", "turning_off": False}

    await controller._async_stepped_transition(
        {"light.lamp": {"state": "on", "brightness_pct": 80}},
        {"light.lamp": {"state": "on", "brightness_pct": 10}},
        base,
        1,
        1,
        False,
        None,
        True,
        0,
        True,
    )

    apply_target.assert_not_awaited()
    assert controller._transition_task is None


def test_activation_transition_defers_all_off_reconciliation(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """An activation transition may legitimately begin while every member is off."""
    controller = make_controller(
        _device_config(
            ["light.lamp"],
            behavior={"all_off_entities": ["light.lamp"]},
        )
    )
    hass.states.async_set("light.lamp", "off")
    controller.flags.activated = True
    controller._timers["elapsed_off"] = lambda: None
    controller._deadlines["elapsed_off"] = datetime.now(UTC) + timedelta(seconds=30)
    controller._transition_state = {"kind": "activation", "turning_off": False}

    controller._reconcile_all_off()

    assert controller.flags.activated is True
    assert "elapsed_off" in controller._timers

    controller._transition_state = None
    controller._reconcile_all_off()
    assert controller.flags.activated is False
    assert "elapsed_off" not in controller._timers


@pytest.mark.asyncio
async def test_only_current_pending_activation_delay_defers_all_off_reconciliation(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Cancelling a delayed Activation removes its all-off reconciliation guard."""
    controller = make_controller(
        _device_config(
            ["light.lamp"],
            behavior={"all_off_entities": ["light.lamp"]},
        )
    )
    hass.states.async_set("light.lamp", "off")
    controller.flags.activated = True
    controller._timers["elapsed_off"] = lambda: None
    controller._deadlines["elapsed_off"] = datetime.now(UTC) + timedelta(seconds=30)

    async def delayed_activation() -> None:
        return None

    controller._schedule(
        "activation_delay", 30, delayed_activation, "motion", payload={}
    )
    controller._reconcile_all_off()
    assert controller.flags.activated is True
    assert "elapsed_off" in controller._timers

    controller._cancel_timer("activation_delay")
    controller._reconcile_all_off()
    assert controller.flags.activated is False
    assert "elapsed_off" not in controller._timers


def test_restore_transition_rejects_mismatched_configuration(
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """A transition serialized for an older room configuration is never replayed."""
    controller = make_controller(_device_config(["light.lamp"]))

    controller._restore_transition(
        {
            "targets": {"light.lamp": {"state": "on", "brightness_pct": 80}},
            "starts": {"light.lamp": {"state": "on", "brightness_pct": 10}},
            "started_at": datetime.now(UTC).isoformat(),
            "duration": 10,
            "interval": 1,
            "turning_off": False,
            "force_operation": True,
            "config_signature": "not-the-current-signature",
            "profile": controller.active_profile,
        }
    )

    assert controller._transition_task is None
    assert controller._transition_state is None
    assert controller.flags.last_reason == (
        "Persisted transition discarded because room configuration changed"
    )


def test_restore_transition_filters_members_no_longer_controlled(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defensive restoration cannot command a removed or Act-excluded member."""
    controller = make_controller(_device_config(["light.keep"]))
    created: list[str] = []

    def capture_task(
        target: Any,
        name: str,
        *,
        eager_start: bool = True,
    ) -> Mock:
        del eager_start
        target.close()
        created.append(name)
        return Mock()

    monkeypatch.setattr(controller, "_create_task", capture_task)
    controller._restore_transition(
        {
            "targets": {
                "light.keep": {"state": "on", "brightness_pct": 80},
                "light.removed": {"state": "on", "brightness_pct": 90},
            },
            "starts": {
                "light.keep": {"state": "on", "brightness_pct": 10},
                "light.removed": {"state": "on", "brightness_pct": 20},
            },
            "started_at": datetime.now(UTC).isoformat(),
            "duration": 10,
            "interval": 1,
            "turning_off": False,
            "force_operation": True,
            "config_signature": controller._config_signature(),
            "profile": controller.active_profile,
        }
    )

    assert created
    assert controller._transition_state is not None
    assert set(controller._transition_state["targets"]) == {"light.keep"}
    assert set(controller._transition_state["starts"]) == {"light.keep"}


def test_restore_transition_honors_current_do_not_configuration(
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Current do-not settings veto a previously serialized command stream."""
    controller = make_controller(
        _device_config(
            ["light.lamp"],
            activation={"do_not_activate": True},
        )
    )

    controller._restore_transition(
        {
            "targets": {"light.lamp": {"state": "on", "brightness_pct": 80}},
            "starts": {"light.lamp": {"state": "on", "brightness_pct": 10}},
            "started_at": datetime.now(UTC).isoformat(),
            "duration": 10,
            "interval": 1,
            "turning_off": False,
            "force_operation": True,
            "config_signature": controller._config_signature(),
            "profile": controller.active_profile,
        }
    )

    assert controller._transition_task is None
    assert controller._transition_state is None
    assert controller.flags.last_reason == (
        "Persisted transition discarded by current room configuration"
    )


def test_restore_transition_rejects_changed_active_profile(
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """A serialized endpoint never crosses a profile change during downtime."""
    controller = make_controller(_device_config(["light.lamp"]))

    controller._restore_transition(
        {
            "targets": {"light.lamp": {"state": "on", "brightness_pct": 80}},
            "starts": {"light.lamp": {"state": "on", "brightness_pct": 10}},
            "started_at": datetime.now(UTC).isoformat(),
            "duration": 10,
            "interval": 1,
            "turning_off": False,
            "force_operation": True,
            "config_signature": controller._config_signature(),
            "profile": "a-profile-that-is-no-longer-active",
        }
    )

    assert controller._transition_task is None
    assert controller._transition_state is None
    assert controller.flags.last_reason == (
        "Persisted transition discarded because the active profile changed"
    )


@pytest.mark.asyncio
async def test_zero_stay_executes_once_and_reactivation_invalidates_due_callback(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stay zero is immediate; a later active report invalidates the pending job."""
    immediate = make_controller(
        _device_config(
            ["light.lamp"],
            turn_off={
                "all_motion_entities": ["binary_sensor.motion"],
                "motion_stay_seconds": 0,
            },
        )
    )
    immediate.flags.activated = True
    hass.states.async_set("light.lamp", "on")
    hass.states.async_set("binary_sensor.motion", "off")
    service_recorder.register(hass, "light", "turn_off")

    immediate._update_stays_timers()
    await hass.async_block_till_done()
    assert [call.data["entity_id"] for call in service_recorder.calls] == ["light.lamp"]

    service_recorder.calls.clear()
    delayed = make_controller(
        _device_config(
            ["light.lamp"],
            turn_off={
                "all_motion_entities": ["binary_sensor.motion"],
                "motion_stay_seconds": 5,
            },
        )
    )
    delayed.flags.activated = True
    callbacks: list[Callable[[datetime], None]] = []

    def fake_call_later(
        _hass: HomeAssistant,
        _seconds: float,
        callback: Callable[[datetime], None],
    ) -> Callable[[], None]:
        callbacks.append(callback)
        return lambda: None

    monkeypatch.setattr(controller_module, "async_call_later", fake_call_later)
    hass.states.async_set("light.lamp", "on")
    hass.states.async_set("binary_sensor.motion", "off")
    delayed._update_stays_timers()
    assert "stay_motion" in delayed._timers

    hass.states.async_set("binary_sensor.motion", "on")
    delayed._update_stays_timers()
    assert "stay_motion" not in delayed._timers
    callbacks[0](datetime.now(UTC))
    await hass.async_block_till_done()
    assert service_recorder.calls == []

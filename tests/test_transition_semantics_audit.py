"""Focused regressions for native fade and stepped transition semantics."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import HomeAssistant, ServiceCall

import custom_components.room_lighting.controller as controller_module
from custom_components.room_lighting import const
from custom_components.room_lighting.controller import RoomLightingController

from .conftest import ServiceRecorder


def _config(
    entities: list[str],
    *,
    behavior: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a small room with explicit device rows."""
    return {
        "name": "Transition audit",
        "controlled_entities": entities,
        "device_settings": {
            entity_id: {
                "activate": True,
                "turn_off": True,
                "force": False,
                "control_as": "auto",
                "target": (
                    {"state": "press"}
                    if entity_id.startswith(("button.", "input_button."))
                    else {"state": "on"}
                ),
                "off_target": {"state": "off"},
            }
            for entity_id in entities
        },
        "behavior": behavior or {},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "source_kind", "explicit", "expected_seconds", "expected_software"),
    [
        ("off", "service", None, 7.0, False),
        ("preset", "service", None, 30.0, True),
        ("preset", "activator", 99.0, 0.0, False),
    ],
)
async def test_turn_off_selects_distinct_native_and_preset_transition_paths(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    source_kind: str,
    explicit: float | None,
    expected_seconds: float,
    expected_software: bool,
) -> None:
    """Normal Off fades natively; preset steps; activator Off is immediate."""
    controller = make_controller(
        _config(
            ["light.lamp"],
            behavior={
                "off_method": method,
                "fade_seconds": 7,
                "off_transition_seconds": 30,
                "transition_mode": "stepped",
            },
        )
    )
    apply_targets = AsyncMock()
    monkeypatch.setattr(controller, "_async_apply_targets", apply_targets)

    await controller._async_execute_turn_off(
        reason="test",
        transition=explicit,
        context=None,
        force_operation=False,
        source_kind=source_kind,
    )

    assert apply_targets.await_args.kwargs["transition"] == expected_seconds
    assert apply_targets.await_args.kwargs["software_transition"] is expected_software


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("control_as", "expected_data"),
    [
        ("auto", {"entity_id": "light.lamp", "transition": 5.0}),
        ("switch", {"entity_id": "light.lamp"}),
    ],
)
async def test_normal_off_native_fade_is_omitted_for_switch_control_type(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
    control_as: str,
    expected_data: dict[str, Any],
) -> None:
    """Device Fade Time reaches capable lights but never switch-type rows."""
    config = _config(["light.lamp"], behavior={"off_method": "off", "fade_seconds": 5})
    config["device_settings"]["light.lamp"]["control_as"] = control_as
    controller = make_controller(config)
    hass.states.async_set("light.lamp", "on")
    service_recorder.register(hass, "light", "turn_off")

    await controller._async_execute_turn_off(
        reason="normal off",
        transition=None,
        context=None,
        force_operation=False,
        source_kind="service",
    )

    assert [dict(call.data) for call in service_recorder.calls] == [expected_data]


@pytest.mark.asyncio
async def test_stepped_transition_defers_discrete_and_static_fields_to_endpoint(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only safe numeric fields step; presses, switches, effects, and bad data wait."""
    entities = [
        "button.scene",
        "switch.plug",
        "light.effect",
        "light.bad",
    ]
    controller = make_controller(_config(entities))
    base = datetime(2026, 7, 20, 12, tzinfo=UTC)
    now = [base]
    calls: list[tuple[float, str, str, dict[str, Any]]] = []

    async def advance(seconds: float) -> None:
        now[0] += controller_module.timedelta(seconds=seconds)

    def register(domain: str, service: str) -> None:
        async def record(call: ServiceCall) -> None:
            calls.append(
                (
                    (now[0] - base).total_seconds(),
                    call.domain,
                    call.service,
                    dict(call.data),
                )
            )

        hass.services.async_register(domain, service, record)

    monkeypatch.setattr(controller_module.dt_util, "utcnow", lambda: now[0])
    monkeypatch.setattr(controller_module.asyncio, "sleep", advance)
    register("button", "press")
    register("switch", "turn_on")
    register("light", "turn_on")
    hass.states.async_set("button.scene", "2026-07-20T11:00:00+00:00")
    hass.states.async_set("switch.plug", "off")
    hass.states.async_set("light.effect", "on", {"brightness": 51, "effect": "None"})
    hass.states.async_set("light.bad", "on", {"brightness": 51})
    controller._transition_task = asyncio.current_task()
    controller._transition_state = {"kind": "scene", "turning_off": False}

    await controller._async_stepped_transition(
        {
            "button.scene": {"state": "press"},
            "switch.plug": {"state": "on"},
            "light.effect": {
                "state": "on",
                "brightness_pct": 80,
                "effect": "rainbow",
            },
            "light.bad": {"state": "on", "brightness_pct": "nan"},
        },
        {
            "button.scene": {"state": "press"},
            "switch.plug": {"state": "off"},
            "light.effect": {
                "state": "on",
                "brightness_pct": 20,
                "effect": "None",
            },
            "light.bad": {"state": "on", "brightness_pct": 20},
        },
        base,
        2,
        1,
        False,
        None,
        False,
    )

    assert calls == [
        (
            1.0,
            "light",
            "turn_on",
            {"entity_id": "light.effect", "brightness_pct": 50.0},
        ),
        (2.0, "button", "press", {"entity_id": "button.scene"}),
        (2.0, "switch", "turn_on", {"entity_id": "switch.plug"}),
        (
            2.0,
            "light",
            "turn_on",
            {
                "entity_id": "light.effect",
                "brightness_pct": 80,
                "effect": "rainbow",
            },
        ),
    ]
    assert controller.status["device_errors"]["light.bad"].startswith("Invalid target:")


@pytest.mark.asyncio
async def test_scene_transition_uses_runtime_destination_profile_for_all_semantics(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T is only the source; the live mode profile owns target, Act, Type, and Force."""
    entities = ["light.dynamic", "light.forced_type", "light.excluded"]
    config = _config(entities)
    config.update(
        {
            "profile_strategy": "mode",
            "mode_entity": "input_select.room_mode",
            "mode_profiles": {"Night": "night"},
            "scene_transition": {
                "enabled": True,
                "from_profile": const.PROFILE_TRANSITION_SOURCE,
                "to_profile": "active",
                "duration": 1,
                "interval": 1,
            },
            "profiles": {
                "default": {
                    "name": "Default",
                    "activation_targets": {
                        "light.dynamic": {"state": "on", "brightness_pct": 5}
                    },
                    "off_targets": {},
                    "device_settings": {},
                },
                const.PROFILE_TRANSITION_SOURCE: {
                    "name": "Captured T",
                    "activation_targets": {
                        "light.dynamic": {"state": "on", "brightness_pct": 10},
                        "light.forced_type": {"state": "on"},
                        "light.excluded": {"state": "on"},
                    },
                    "off_targets": {},
                    "device_settings": {},
                },
                "night": {
                    "name": "Night",
                    "activation_targets": {
                        "light.dynamic": {
                            "state": "on",
                            "brightness_pct": 30,
                            "brightness_pct_entity": "input_number.scene_level",
                        },
                        "light.forced_type": {"state": "on"},
                        "light.excluded": {"state": "on", "brightness_pct": 90},
                    },
                    "off_targets": {},
                    "device_settings": {
                        "light.forced_type": {
                            "control_as": "switch",
                            "force": True,
                        },
                        "light.excluded": {"activate": False},
                    },
                },
            },
        }
    )
    controller = make_controller(config)
    base = datetime(2026, 7, 20, 22, tzinfo=UTC)
    now = [base]

    async def advance(seconds: float) -> None:
        now[0] += controller_module.timedelta(seconds=seconds)

    monkeypatch.setattr(controller_module.dt_util, "utcnow", lambda: now[0])
    monkeypatch.setattr(controller_module.asyncio, "sleep", advance)
    hass.states.async_set("input_select.room_mode", "Night")
    hass.states.async_set("input_number.scene_level", "82")
    hass.states.async_set("light.dynamic", "on", {"brightness": 25})
    hass.states.async_set("light.forced_type", "on")
    hass.states.async_set("light.excluded", "off")
    service_recorder.register(hass, "light", "turn_on")

    await controller._async_execute_activation(
        reason="scene transition",
        transition=None,
        context=None,
        source_entity=None,
        genuine_transition=True,
        force_operation=False,
    )
    task = controller._transition_task
    assert task is not None
    assert controller.active_profile == "night"
    assert controller._transition_state is not None
    assert controller._transition_state["settings_profile"] == "night"
    assert controller._transition_state["starts"]["light.dynamic"] == {
        "state": "on",
        "brightness_pct": 10,
    }
    assert controller._transition_state["targets"]["light.dynamic"] == {
        "state": "on",
        "brightness_pct": 82,
    }
    assert controller._transition_state["targets"]["light.forced_type"] == {
        "state": "on"
    }
    assert "light.excluded" not in controller._transition_state["targets"]

    await task

    assert [dict(call.data) for call in service_recorder.calls] == [
        {"entity_id": "light.dynamic", "brightness_pct": 82},
        {"entity_id": "light.forced_type"},
    ]


def test_restore_transition_retains_destination_settings_profile(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restart filtering and Type coercion use the serialized destination profile."""
    config = _config(["light.keep", "light.excluded"])
    config["profiles"] = {
        "default": {
            "name": "Default",
            "activation_targets": {},
            "off_targets": {},
            "device_settings": {},
        },
        "night": {
            "name": "Night",
            "activation_targets": {},
            "off_targets": {},
            "device_settings": {
                "light.keep": {"control_as": "switch", "force": True},
                "light.excluded": {"activate": False},
            },
        },
    }
    controller = make_controller(config)
    controller.flags.active_profile = "night"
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
                "light.excluded": {"state": "on", "brightness_pct": 90},
            },
            "starts": {
                "light.keep": {"state": "on", "brightness_pct": 10},
                "light.excluded": {"state": "on", "brightness_pct": 20},
            },
            "started_at": datetime.now(UTC).isoformat(),
            "duration": 10,
            "interval": 1,
            "turning_off": False,
            "force_operation": False,
            "config_signature": controller._config_signature(),
            "profile": "night",
            "settings_profile": "night",
        }
    )

    assert created
    assert controller._transition_state is not None
    assert controller._transition_state["settings_profile"] == "night"
    assert controller._transition_state["targets"] == {"light.keep": {"state": "on"}}
    assert controller._transition_state["starts"] == {"light.keep": {"state": "on"}}
    assert controller._settings_for("light.keep", "night")["force"] is True

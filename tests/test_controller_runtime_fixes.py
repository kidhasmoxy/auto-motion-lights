"""Focused regressions for audited Room Lighting runtime safety fixes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Context, Event, HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError

from custom_components.room_lighting import const
from custom_components.room_lighting.controller import RoomLightingController
from custom_components.room_lighting.model import (
    normalize_config,
    resolve_profile,
    states_match_target,
)

from .conftest import MemoryStore, ServiceRecorder


def _config(
    entities: list[str],
    *,
    behavior: Mapping[str, Any] | None = None,
    targets: Mapping[str, Mapping[str, Any]] | None = None,
    row_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    profiles: Mapping[str, Mapping[str, Any]] | None = None,
    scene_transition: Mapping[str, Any] | None = None,
    turn_off: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a compact room with explicit stateful controlled rows."""
    targets = targets or {}
    row_overrides = row_overrides or {}
    config: dict[str, Any] = {
        "name": "Runtime fixes",
        "controlled_entities": entities,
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
            for entity_id in entities
        },
        "behavior": dict(behavior or {}),
        "turn_off": dict(turn_off or {}),
    }
    if profiles is not None:
        config["profiles"] = dict(profiles)
    if scene_transition is not None:
        config["scene_transition"] = dict(scene_transition)
    return config


@pytest.mark.asyncio
async def test_scene_transition_keeps_triggering_device_participant_narrowing(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Create Transition cannot widen activate-only-triggering-device commands."""
    entities = ["light.trigger", "light.other"]
    controller = make_controller(
        _config(
            entities,
            behavior={"activate_only_triggering_switch": True},
            profiles={
                "default": {
                    "name": "Default",
                    "activation_targets": {
                        "light.trigger": {"state": "on", "brightness_pct": 80},
                        "light.other": {"state": "on", "brightness_pct": 80},
                    },
                    "off_targets": {},
                    "device_settings": {},
                },
                const.PROFILE_TRANSITION_SOURCE: {
                    "name": "Captured T",
                    "activation_targets": {
                        "light.trigger": {"state": "on", "brightness_pct": 10},
                        "light.other": {"state": "on", "brightness_pct": 10},
                    },
                    "off_targets": {},
                    "device_settings": {},
                },
            },
            scene_transition={
                "enabled": True,
                "from_profile": const.PROFILE_TRANSITION_SOURCE,
                "to_profile": "active",
                "duration": 10,
                "interval": 1,
            },
        )
    )
    hass.states.async_set("light.trigger", "off")
    hass.states.async_set("light.other", "off")
    apply_targets = AsyncMock()
    monkeypatch.setattr(controller, "_async_apply_targets", apply_targets)

    await controller._async_execute_activation(
        reason="triggering device",
        transition=None,
        context=None,
        source_entity="light.trigger",
        genuine_transition=True,
        force_operation=False,
    )

    assert set(apply_targets.await_args.args[0]) == {"light.trigger"}
    assert set(apply_targets.await_args.kwargs["transition_starts"]) == {
        "light.trigger"
    }


@pytest.mark.parametrize(
    "old",
    [
        None,
        State("light.lamp", "unknown"),
        State("light.lamp", "unavailable"),
    ],
)
def test_manual_off_latch_survives_recovery_to_on_from_unknown_state(
    make_controller: Callable[..., RoomLightingController],
    old: State | None,
) -> None:
    """Only a known off-to-on edge clears the manual-off latch."""
    controller = make_controller(
        _config(["light.lamp"], behavior={"manual_off_lockout": True})
    )
    controller.flags.activated = True
    controller.flags.manual_off_latched = True

    controller._handle_external_control_change(
        "light.lamp", old, State("light.lamp", "on")
    )

    assert controller.flags.manual_off_latched is True


def test_manual_level_override_uses_active_profile_act_and_type_semantics(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Only an effective Act-enabled dimmer target can latch a level override."""
    entities = ["light.excluded", "light.switchlike", "light.profiled"]
    controller = make_controller(
        _config(
            entities,
            behavior={"manual_level_override": True},
            targets={
                entity_id: {"state": "on", "brightness_pct": 40}
                for entity_id in entities
            },
            profiles={
                "default": {
                    "name": "Default",
                    "activation_targets": {},
                    "off_targets": {},
                    "device_settings": {},
                },
                "night": {
                    "name": "Night",
                    "activation_targets": {
                        "light.profiled": {
                            "state": "on",
                            "brightness_pct": 70,
                        }
                    },
                    "off_targets": {},
                    "device_settings": {
                        "light.excluded": {"activate": False},
                        "light.switchlike": {"control_as": "switch"},
                    },
                },
            },
        )
    )
    controller.flags.active_profile = "night"
    controller.flags.activated = True
    for entity_id in entities:
        hass.states.async_set(entity_id, "on", {"brightness": 100})

    controller._handle_external_control_change(
        "light.excluded",
        State("light.excluded", "on", {"brightness": 100}),
        State("light.excluded", "on", {"brightness": 200}),
    )
    controller._handle_external_control_change(
        "light.switchlike",
        State("light.switchlike", "on", {"brightness": 100}),
        State("light.switchlike", "on", {"brightness": 200}),
    )
    controller._handle_external_control_change(
        "light.profiled",
        State("light.profiled", "on", {"brightness": 100}),
        State("light.profiled", "on", {"brightness": 179}),
    )
    assert controller.flags.level_override_latched is False

    controller._handle_external_control_change(
        "light.profiled",
        State("light.profiled", "on", {"brightness": 179}),
        State("light.profiled", "on", {"brightness": 51}),
    )
    assert controller.flags.level_override_latched is True


def test_level_override_reset_prefers_explicit_all_off_entities(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Controlled members being off is fallback, not an explicit-reset bypass."""
    controller = make_controller(
        _config(
            ["light.lamp"],
            behavior={
                "manual_level_override": True,
                "all_off_entities": ["input_boolean.room_all_off"],
            },
        )
    )
    controller.flags.activated = True
    controller.flags.level_override_latched = True
    hass.states.async_set("light.lamp", "off")
    hass.states.async_set("input_boolean.room_all_off", "on")

    controller._handle_external_control_change(
        "light.lamp", State("light.lamp", "on"), State("light.lamp", "off")
    )
    assert controller.flags.level_override_latched is True

    hass.states.async_set("input_boolean.room_all_off", "off")
    controller._handle_external_control_change(
        "light.lamp", State("light.lamp", "off"), State("light.lamp", "off")
    )
    assert controller.flags.level_override_latched is False


@pytest.mark.asyncio
async def test_main_event_path_durably_saves_all_off_reconciliation(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """An all-off state event persists every flag and timer mutation."""
    controller = make_controller(
        _config(
            ["light.lamp"],
            behavior={"all_off_entities": ["input_boolean.room_all_off"]},
        )
    )
    store = MemoryStore()
    controller._store = store
    controller._started = True
    controller.flags.activated = True
    controller.flags.level_override_latched = True

    async def elapsed_action() -> None:
        return None

    controller._schedule("elapsed_off", 30, elapsed_action, "elapsed")
    hass.states.async_set("input_boolean.room_all_off", "on")
    old = hass.states.get("input_boolean.room_all_off")
    hass.states.async_set("input_boolean.room_all_off", "off")
    new = hass.states.get("input_boolean.room_all_off")
    assert new is not None

    await controller._async_handle_state_event(
        Event(
            "state_changed",
            {
                "entity_id": "input_boolean.room_all_off",
                "old_state": old,
                "new_state": new,
            },
        )
    )

    assert store.delayed
    payload = store.delayed[-1][0]
    assert payload["flags"]["activated"] is False
    assert payload["flags"]["level_override_latched"] is False
    assert "elapsed_off" not in payload["timers"]


@pytest.mark.asyncio
async def test_setup_probe_restores_full_capture_despite_switch_type(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Probe actuation follows Type, while restoration verifies the raw capture."""
    controller = make_controller(
        _config(
            ["light.lamp"],
            row_overrides={"light.lamp": {"control_as": "switch"}},
        )
    )
    controller._store = MemoryStore()
    original_attributes = {
        "brightness": 128,
        "color_mode": "rgb",
        "rgb_color": (10, 20, 30),
    }
    hass.states.async_set("light.lamp", "on", original_attributes)
    calls: list[tuple[str, dict[str, Any]]] = []

    async def update_state(call: Any) -> None:
        calls.append((call.service, dict(call.data)))
        if call.service == "turn_off":
            hass.states.async_set("light.lamp", "off", context=call.context)
        else:
            hass.states.async_set(
                "light.lamp",
                "on",
                original_attributes,
                context=call.context,
            )

    hass.services.async_register("light", "turn_on", update_state)
    hass.services.async_register("light", "turn_off", update_state)

    result = await controller.async_probe_device("light.lamp", report_timeout=0.2)

    assert calls == [
        ("turn_off", {"entity_id": "light.lamp"}),
        (
            "turn_on",
            {
                "entity_id": "light.lamp",
                "brightness_pct": 50.2,
                "rgb_color": [10, 20, 30],
            },
        ),
    ]
    assert result["restoration"] == "success"


@pytest.mark.asyncio
async def test_invalid_variable_elapsed_value_cancels_older_timer(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """A zero or invalid helper update cannot leave an older deadline armed."""
    controller = make_controller(
        _config(
            ["light.lamp"],
            turn_off={"elapsed_entity": "sensor.elapsed", "elapsed_seconds": 60},
        )
    )
    hass.states.async_set("sensor.elapsed", "60")
    controller._refresh_elapsed_timer(None)
    assert controller._timer_is_pending("elapsed_off")

    hass.states.async_set("sensor.elapsed", "0")
    controller._refresh_elapsed_timer(None)

    assert not controller._timer_is_pending("elapsed_off")
    assert "elapsed_off" not in controller._deadlines


def test_moving_cover_is_not_at_open_or_closed_endpoint() -> None:
    """Opening and closing reports never settle an endpoint expectation."""
    opening = State("cover.blind", "opening", {"current_position": 100})
    closing = State("cover.blind", "closing", {"current_position": 0})
    assert not states_match_target(opening, {"state": "open"})
    assert not states_match_target(opening, {"state": "on"})
    assert not states_match_target(closing, {"state": "closed"})
    assert not states_match_target(closing, {"state": "off"})


@pytest.mark.asyncio
async def test_group_command_registers_member_origin_expectations(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Grouped member reports remain internal with or without propagated context."""
    entities = ["light.one", "light.two"]
    controller = make_controller(
        _config(
            entities,
            behavior={
                "zigbee_group_entity": "light.room_group",
                "zigbee_group_members": entities,
            },
            targets={
                entity_id: {"state": "on", "brightness_pct": 25}
                for entity_id in entities
            },
        )
    )
    for entity_id in entities:
        hass.states.async_set(
            entity_id, "off", {"supported_color_modes": ["brightness"]}
        )
    hass.states.async_set(
        "light.room_group",
        "off",
        {
            "entity_id": entities,
            "supported_color_modes": ["brightness"],
        },
    )
    service_recorder.register(hass, "light", "turn_on")

    assert await controller.async_activate(
        reason="grouped activator",
        source_kind="activator",
        command_target={"state": "on"},
    )
    group_context: Context = service_recorder.calls[0].context

    assert controller._is_internal_event(
        State("light.one", "on", {"brightness": 64}, context=group_context)
    )
    assert controller._is_internal_event(State("light.two", "on", {"brightness": 64}))


def test_reserved_transition_profile_is_never_selectable_or_legacy_enabled() -> None:
    """T remains storage-only and old arbitrary transition endpoints fail closed."""
    raw = _config(
        ["light.lamp"],
        profiles={
            "default": {
                "name": "Default",
                "activation_targets": {},
                "off_targets": {},
                "device_settings": {},
            },
            const.PROFILE_TRANSITION_SOURCE: {
                "name": "Captured T",
                "activation_targets": {"light.lamp": {"state": "on"}},
                "off_targets": {},
                "device_settings": {},
            },
        },
        scene_transition={
            "enabled": True,
            "from_profile": "legacy_source",
            "to_profile": "default",
        },
    )
    normalized = normalize_config(raw)

    assert normalized["scene_transition"]["enabled"] is False
    assert normalized["scene_transition"]["from_profile"] == (
        const.PROFILE_TRANSITION_SOURCE
    )
    assert normalized["scene_transition"]["to_profile"] == "active"
    assert (
        resolve_profile(
            {
                "profile_strategy": "mode",
                "mode_profiles": {"Night": const.PROFILE_TRANSITION_SOURCE},
            },
            datetime(2026, 7, 20, tzinfo=UTC),
            "Night",
        )
        == const.PROFILE_MODE_INACTIVE
    )


def test_transition_requires_controlled_stateful_t_target() -> None:
    """An unrelated or stateless T row cannot enable Create Transition."""
    normalized = normalize_config(
        _config(
            ["button.scene"],
            profiles={
                const.PROFILE_TRANSITION_SOURCE: {
                    "name": "Captured T",
                    "activation_targets": {
                        "button.scene": {"state": "press"},
                        "light.not_controlled": {"state": "on"},
                    },
                    "off_targets": {},
                    "device_settings": {},
                }
            },
            scene_transition={
                "enabled": True,
                "from_profile": const.PROFILE_TRANSITION_SOURCE,
                "to_profile": "active",
            },
        )
    )

    assert normalized["scene_transition"]["enabled"] is False


@pytest.mark.asyncio
async def test_ordinary_capture_rejects_reserved_transition_profile(
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Only the dedicated Create Transition capture flow may write T."""
    controller = make_controller(
        _config(
            ["light.lamp"],
            profiles={
                const.PROFILE_TRANSITION_SOURCE: {
                    "name": "Captured T",
                    "activation_targets": {"light.lamp": {"state": "on"}},
                    "off_targets": {},
                    "device_settings": {},
                }
            },
        )
    )

    with pytest.raises(HomeAssistantError, match="reserved transition source"):
        await controller.async_capture_profile(const.PROFILE_TRANSITION_SOURCE)

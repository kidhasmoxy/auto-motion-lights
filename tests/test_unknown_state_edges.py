"""Fail-safe unknown and unavailable state regression tests."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Event, HomeAssistant, State

from custom_components.room_lighting import const
from custom_components.room_lighting.controller import RoomLightingController
from custom_components.room_lighting.model import normalize_config


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable_state", ["unknown", "unavailable"])
async def test_unavailable_report_never_fires_any_change_or_off_means(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    unavailable_state: str,
) -> None:
    """Loss of a report is not a button press, toggle, close, or switch-off."""
    source = "binary_sensor.source"
    controller = make_controller(
        normalize_config(
            {
                "activation": {
                    "contact_close_entities": [source],
                    "switch_off_entities": [source],
                    "button_entities": [source],
                    "toggle_entities": [source],
                },
                "turn_off": {
                    "any_motion_entities": [source],
                    "any_contact_entities": [source],
                    "switch_off_entities": [source],
                    "button_entities": [source],
                },
            }
        )
    )
    activate = AsyncMock(return_value=True)
    turn_off = AsyncMock(return_value=True)
    toggle = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_activate", activate)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)
    monkeypatch.setattr(controller, "async_toggle", toggle)

    await controller._async_handle_state_event(
        Event(
            "state_changed",
            {
                "entity_id": source,
                "old_state": State(source, "on"),
                "new_state": State(source, unavailable_state),
            },
        )
    )

    activate.assert_not_awaited()
    turn_off.assert_not_awaited()
    toggle.assert_not_awaited()


@pytest.mark.parametrize("unavailable_state", ["unknown", "unavailable"])
def test_controlled_device_unavailable_report_never_sets_manual_latches(
    make_controller: Callable[..., RoomLightingController],
    unavailable_state: str,
) -> None:
    """An online-to-unavailable edge is not a manual off or level change."""
    controller = make_controller(
        normalize_config(
            {
                "controlled_entities": ["light.lamp"],
                "behavior": {
                    "manual_off_lockout": True,
                    "manual_level_override": True,
                },
            }
        )
    )
    controller.flags.activated = True

    controller._handle_external_control_change(
        "light.lamp",
        State("light.lamp", "on", {"brightness": 128}),
        State("light.lamp", unavailable_state),
    )

    assert controller.flags.manual_off_latched is False
    assert controller.flags.level_override_latched is False


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable_state", ["unknown", "unavailable"])
async def test_unavailable_stays_sensor_cancels_pending_timer(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    unavailable_state: str,
) -> None:
    """A stay cannot mature while its source no longer reports inactive."""
    motion = "binary_sensor.motion"
    controller = make_controller(
        normalize_config(
            {
                "turn_off": {
                    "all_motion_entities": [motion],
                    "motion_stay_seconds": 60,
                }
            }
        )
    )
    hass.states.async_set(motion, "off")
    old = hass.states.get(motion)
    controller._update_stays_timers()
    assert "stay_motion" in controller._timers

    hass.states.async_set(motion, unavailable_state)
    new = hass.states.get(motion)
    await controller._async_handle_state_event(
        Event(
            "state_changed",
            {"entity_id": motion, "old_state": old, "new_state": new},
        )
    )

    assert "stay_motion" not in controller._timers
    assert "motion" not in controller._stay_started_at


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable_state", ["unknown", "unavailable"])
async def test_unavailable_mode_fails_closed_and_never_adjusts(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    unavailable_state: str,
) -> None:
    """Temporary mode loss selects the inert sentinel without applying targets."""
    mode_entity = "input_select.house_mode"
    controller = make_controller(
        normalize_config(
            {
                "profile_strategy": "mode",
                "mode_entity": mode_entity,
                "mode_profiles": {"Night": "night"},
                "profiles": {
                    "night": {
                        "name": "Night",
                        "activation_targets": {},
                        "off_targets": {},
                    }
                },
                "behavior": {"adjust_on_profile_change": True},
            }
        )
    )
    controller.flags.active_profile = "night"
    controller.flags.activated = True
    execute_activation = AsyncMock()
    monkeypatch.setattr(controller, "_async_execute_activation", execute_activation)
    old = State(mode_entity, "Night")
    hass.states.async_set(mode_entity, unavailable_state)
    new = hass.states.get(mode_entity)

    assert controller._resolve_profile() == const.PROFILE_MODE_INACTIVE
    await controller._async_handle_state_event(
        Event(
            "state_changed",
            {"entity_id": mode_entity, "old_state": old, "new_state": new},
        )
    )
    await controller.async_evaluate()

    assert controller.flags.active_profile == const.PROFILE_MODE_INACTIVE
    execute_activation.assert_not_awaited()


def test_missing_mode_state_fails_closed(
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """A missing mode entity cannot keep an activating profile selected."""
    controller = make_controller(
        normalize_config(
            {
                "profile_strategy": "mode",
                "mode_entity": "input_select.house_mode",
                "profiles": {
                    "night": {
                        "name": "Night",
                        "activation_targets": {},
                        "off_targets": {},
                    }
                },
            }
        )
    )
    controller.flags.active_profile = "night"

    assert controller._resolve_profile() == const.PROFILE_MODE_INACTIVE

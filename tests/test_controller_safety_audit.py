"""Focused regressions for controller safety audit findings."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import Event, HomeAssistant, State

from custom_components.room_lighting.controller import RoomLightingController

from .conftest import ServiceRecorder


def _config(
    *,
    controlled_entities: list[str] | None = None,
    behavior: dict[str, Any] | None = None,
    turn_off: dict[str, Any] | None = None,
    activation_blockers: dict[str, Any] | None = None,
    off_blockers: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a compact controller configuration for safety regressions."""
    entities = controlled_entities or []
    return {
        "name": "Safety audit room",
        "controlled_entities": entities,
        "device_settings": {
            entity_id: {
                "activate": True,
                "turn_off": True,
                "force": False,
                "control_as": "auto",
                "target": {"state": "on", "brightness_pct": 40},
                "off_target": {"state": "off"},
            }
            for entity_id in entities
        },
        "behavior": behavior or {},
        "turn_off": turn_off or {},
        "activation_blockers": activation_blockers or {},
        "off_blockers": off_blockers or {},
    }


@pytest.mark.asyncio
async def test_stays_pending_ignores_only_the_stay_callback_completing(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """A stay may complete itself, while an unrelated off means remains blocked."""
    controller = make_controller(
        _config(
            controlled_entities=["light.lamp"],
            turn_off={"all_motion_entities": ["binary_sensor.motion"]},
            off_blockers={"stays_pending": True},
        )
    )
    controller.flags.activated = True
    hass.states.async_set("light.lamp", "on")
    hass.states.async_set("binary_sensor.motion", "off")
    service_recorder.register(hass, "light", "turn_off")

    generation = 1
    controller._timer_generations["stay_motion"] = generation
    controller._deadlines["stay_motion"] = datetime.now(UTC)

    assert (
        await controller.async_turn_off(reason="elapsed", source_kind="elapsed")
        is False
    )
    assert service_recorder.calls == []

    await controller._async_run_timer_action(
        "stay_motion",
        generation,
        lambda: controller._async_stay_due("motion_stay"),
    )

    assert [call.service for call in service_recorder.calls] == ["turn_off"]
    assert controller.pending_stays is False


@pytest.mark.parametrize("helper_state", ["unavailable", "not-a-number", "nan"])
@pytest.mark.parametrize("turning_off", [False, True])
def test_missing_lux_helper_value_without_fallback_never_activates_blocker(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    helper_state: str,
    turning_off: bool,
) -> None:
    """An invalid dynamic lux threshold is not interpreted as an unbounded match."""
    blocker = {
        "illuminance_entities": ["sensor.lux"],
        (
            "illuminance_below_entity" if turning_off else "illuminance_above_entity"
        ): "sensor.lux_limit",
    }
    controller = make_controller(
        _config(
            activation_blockers={} if turning_off else blocker,
            off_blockers=blocker if turning_off else {},
        )
    )
    hass.states.async_set("sensor.lux", "20" if turning_off else "200")
    hass.states.async_set("sensor.lux_limit", helper_state)

    assert controller._guided_blocker_reason(turning_off=turning_off) is None


@pytest.mark.parametrize(
    "malformed_brightness",
    ["not-a-number", float("nan"), float("inf"), float("-inf"), True],
)
def test_malformed_manual_level_report_does_not_crash_or_latch(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    malformed_brightness: Any,
) -> None:
    """Invalid driver brightness attributes fail closed in the manual reducer."""
    controller = make_controller(
        _config(
            controlled_entities=["light.lamp"],
            behavior={"manual_level_override": True},
        )
    )
    controller.flags.activated = True
    old = State("light.lamp", "on", {"brightness": 102})
    hass.states.async_set("light.lamp", "on", {"brightness": malformed_brightness})
    new = hass.states.get("light.lamp")
    assert new is not None

    controller._handle_external_control_change("light.lamp", old, new)

    assert controller.flags.level_override_latched is False


@pytest.mark.asyncio
async def test_everyone_left_requires_present_to_absent_departure_edge(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An attribute-only update while everyone is already away does not retrigger."""
    controller = make_controller(
        _config(
            turn_off={
                "departure_entities": ["person.alex", "person.sam"],
            }
        )
    )
    turn_off = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)
    hass.states.async_set("person.sam", "not_home")
    hass.states.async_set("person.alex", "not_home", {"source": "new"})
    away = hass.states.get("person.alex")
    assert away is not None

    await controller._async_handle_state_event(
        Event(
            "state_changed",
            {
                "entity_id": "person.alex",
                "old_state": State("person.alex", "not_home", {"source": "old"}),
                "new_state": away,
            },
        )
    )
    turn_off.assert_not_awaited()

    await controller._async_handle_state_event(
        Event(
            "state_changed",
            {
                "entity_id": "person.alex",
                "old_state": State("person.alex", "home"),
                "new_state": away,
            },
        )
    )
    turn_off.assert_awaited_once()
    assert turn_off.await_args.kwargs["reason"] == "everyone left"


class _BlockerChecker:
    """Minimal current Home Assistant condition checker."""

    def __init__(self, blocked: bool) -> None:
        self.blocked = blocked

    def async_check(self, *, variables: dict[str, Any] | None = None) -> bool:
        """Return whether this blocker is active."""
        del variables
        return self.blocked


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker_kind", ["guided", "advanced", "none"])
async def test_profile_adjustment_honors_current_activation_blockers(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    blocker_kind: str,
) -> None:
    """Profile selection advances, but blocked adjustments emit no commands."""
    guided = (
        {"switch_on_entities": ["switch.block_profile"]}
        if blocker_kind == "guided"
        else {}
    )
    controller = make_controller(
        _config(
            controlled_entities=["light.lamp"],
            behavior={"adjust_on_profile_change": True},
            activation_blockers=guided,
        )
    )
    controller.config["profiles"]["night"] = {
        "name": "Night",
        "activation_targets": {"light.lamp": {"state": "on", "brightness_pct": 20}},
        "off_targets": {},
        "device_settings": {},
    }
    controller.flags.activated = True
    hass.states.async_set("switch.block_profile", "on")
    if blocker_kind == "advanced":
        controller._activation_checker = [_BlockerChecker(True)]

    execute = AsyncMock()
    monkeypatch.setattr(controller, "_async_execute_activation", execute)
    monkeypatch.setattr(controller, "_update_stays_timers", Mock())

    await controller._async_profile_changed("night")

    assert controller.active_profile == "night"
    if blocker_kind == "none":
        execute.assert_awaited_once()
    else:
        execute.assert_not_awaited()

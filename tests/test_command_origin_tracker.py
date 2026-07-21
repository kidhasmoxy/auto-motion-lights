"""HA-wide command-origin tracking regressions."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import Context, HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError

import custom_components.room_lighting.controller as controller_module
from custom_components.room_lighting.controller import RoomLightingController

from .conftest import MemoryStore


def _controller(
    hass: HomeAssistant, entry_id: str, entities: list[str]
) -> RoomLightingController:
    """Create an independently owned room against one shared HA core."""
    return RoomLightingController(
        hass,
        SimpleNamespace(entry_id=entry_id),
        {
            "name": entry_id,
            "controlled_entities": entities,
            "device_settings": {
                entity_id: {
                    "activate": True,
                    "turn_off": True,
                    "force": False,
                    "control_as": "auto",
                    "target": {"state": "on"},
                    "off_target": {"state": "off"},
                }
                for entity_id in entities
            },
        },
    )


def _report(
    entity_id: str,
    state: str,
    attributes: dict[str, Any] | None = None,
    *,
    context: Context | None = None,
) -> State:
    """Build a distinct device report with an optional command context."""
    return State(entity_id, state, attributes or {}, context=context)


def test_command_context_remains_valid_beyond_sixty_seconds_and_is_entity_scoped(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exact command provenance survives slow devices without suppressing peers."""
    clock = [100.0]
    monkeypatch.setattr(controller_module, "monotonic", lambda: clock[0])
    controller = _controller(hass, "context-room", ["light.commanded"])
    hass.states.async_set("light.commanded", "off")
    context = controller._new_command_context(None)
    controller._expect_command("light.commanded", {"state": "on"}, context)

    clock[0] += 61
    # Deliberately mismatched: only the still-valid context proves provenance.
    assert controller._is_internal_event(
        _report("light.commanded", "off", context=context)
    )
    assert not controller._is_internal_event(
        _report("light.someone_else", "off", context=context)
    )


def test_delayed_contextless_exact_match_consumes_expectation_but_mismatch_does_not(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fallback matching is exact, delayed, and single-use after settlement."""
    clock = [200.0]
    monkeypatch.setattr(controller_module, "monotonic", lambda: clock[0])
    controller = _controller(hass, "fallback-room", ["light.lamp"])
    hass.states.async_set("light.lamp", "on", {"brightness": 25})
    controller._expect_command(
        "light.lamp",
        {"state": "on", "brightness_pct": 40},
        controller._new_command_context(None),
    )

    clock[0] += 45
    mismatch = _report("light.lamp", "on", {"brightness": 210})
    assert not controller._is_internal_event(mismatch)

    settled = _report("light.lamp", "on", {"brightness": 102})
    assert controller._is_internal_event(settled)

    # A later manual report at the same value is a new State, not blanket-suppressed.
    manual_same_target = _report("light.lamp", "on", {"brightness": 102})
    assert not controller._is_internal_event(manual_same_target)


def test_same_internal_state_is_recognized_by_every_room_controller(
    hass: HomeAssistant,
) -> None:
    """The first listener may consume the target; peers reuse its shared verdict."""
    first = _controller(hass, "first-room", ["light.shared"])
    second = _controller(hass, "second-room", ["light.shared"])
    assert first._command_tracker is second._command_tracker
    hass.states.async_set("light.shared", "off")
    first._expect_command(
        "light.shared", {"state": "on"}, first._new_command_context(None)
    )
    report = _report("light.shared", "on")

    assert second._is_internal_event(report)
    assert first._is_internal_event(report)


def test_newer_command_supersedes_only_contextless_fallback_for_shared_entity(
    hass: HomeAssistant,
) -> None:
    """Exact old provenance remains internal while target fallback is latest-wins."""
    first = _controller(hass, "first-room", ["light.shared"])
    second = _controller(hass, "second-room", ["light.shared"])
    hass.states.async_set("light.shared", "on", {"brightness": 255})
    old_context = first._new_command_context(None)
    first._expect_command(
        "light.shared",
        {"state": "on", "brightness_pct": 20},
        old_context,
    )
    second._expect_command(
        "light.shared",
        {"state": "on", "brightness_pct": 80},
        second._new_command_context(None),
    )

    assert first._is_internal_event(
        _report(
            "light.shared",
            "on",
            {"brightness": 51},
            context=old_context,
        )
    )
    assert not first._is_internal_event(
        _report("light.shared", "on", {"brightness": 51})
    )
    assert second._is_internal_event(_report("light.shared", "on", {"brightness": 204}))


@pytest.mark.asyncio
async def test_controller_unload_removes_only_its_unmatched_expectations(
    hass: HomeAssistant,
) -> None:
    """Unloading one room cannot erase another room's delayed device report."""
    first = _controller(hass, "first-room", ["light.first"])
    second = _controller(hass, "second-room", ["light.second"])
    first._store = MemoryStore()
    hass.states.async_set("light.first", "off")
    hass.states.async_set("light.second", "off")
    first._expect_command(
        "light.first", {"state": "on"}, first._new_command_context(None)
    )
    second._expect_command(
        "light.second", {"state": "on"}, second._new_command_context(None)
    )

    await first.async_stop()

    assert not second._is_internal_event(_report("light.first", "on"))
    assert second._is_internal_event(_report("light.second", "on"))


@pytest.mark.parametrize(
    ("entity_id", "target"),
    [
        ("button.scene", {"state": "press"}),
        ("input_button.scene", {"state": "ignore"}),
    ],
)
def test_stateless_and_ignore_commands_have_no_contextless_target_match(
    hass: HomeAssistant,
    entity_id: str,
    target: dict[str, Any],
) -> None:
    """Press/ignore targets never exploit states_match_target's stateless shortcut."""
    controller = _controller(hass, "button-room", [entity_id])
    controller._expect_command(entity_id, target, controller._new_command_context(None))

    assert not controller._is_internal_event(_report(entity_id, "2026-07-20T01:00:00"))


def test_contextless_native_fade_accepts_only_bounded_intermediate_until_deadline(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native light fade remains internal without creating a blanket time window."""
    clock = [300.0]
    monkeypatch.setattr(controller_module, "monotonic", lambda: clock[0])
    controller = _controller(hass, "fade-room", ["light.fade"])
    hass.states.async_set("light.fade", "on", {"brightness": 26})
    controller._expect_command(
        "light.fade",
        {"state": "on", "brightness_pct": 90},
        controller._new_command_context(None),
        transition=30,
    )

    clock[0] += 10
    assert controller._is_internal_event(
        _report("light.fade", "on", {"brightness": 128})
    )

    clock[0] += 21
    assert not controller._is_internal_event(
        _report("light.fade", "on", {"brightness": 160})
    )
    assert controller._is_internal_event(
        _report("light.fade", "on", {"brightness": 230})
    )
    assert not controller._is_internal_event(
        _report("light.fade", "on", {"brightness": 230})
    )


@pytest.mark.asyncio
async def test_failed_service_call_discards_pending_target_expectation(
    hass: HomeAssistant,
) -> None:
    """A rejected service call cannot hide a later matching manual report."""
    controller = _controller(hass, "failure-room", ["light.failure"])
    hass.states.async_set("light.failure", "off")

    async def fail_service(_call: Any) -> None:
        raise HomeAssistantError("intentional failure")

    hass.services.async_register("light", "turn_on", fail_service)
    await controller._async_apply_target(
        "light.failure",
        {"state": "on"},
        0,
        False,
        controller._new_command_context(None),
        True,
    )

    assert not controller._is_internal_event(_report("light.failure", "on"))
    assert "intentional failure" in controller.status["device_errors"]["light.failure"]

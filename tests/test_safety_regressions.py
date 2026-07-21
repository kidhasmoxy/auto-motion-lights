"""Safety regressions at configuration and lifecycle boundaries."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import Context, HomeAssistant, State

import custom_components.room_lighting.controller as controller_module
from custom_components.room_lighting.controller import RoomLightingController
from custom_components.room_lighting.model import (
    capture_target,
    is_on_state,
    normalize_config,
    states_match_target,
)

from .conftest import MemoryStore, ServiceRecorder


def _config(
    entities: list[str] | None = None,
    *,
    behavior: dict[str, Any] | None = None,
    activation: dict[str, Any] | None = None,
    import_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entity_ids = entities or []
    return normalize_config(
        {
            "name": "Safety room",
            "controlled_entities": entity_ids,
            "device_settings": {
                entity_id: {
                    "activate": True,
                    "turn_off": True,
                    "force": False,
                    "control_as": "auto",
                    "target": {"state": "on"},
                    "off_target": {"state": "off"},
                }
                for entity_id in entity_ids
            },
            "behavior": behavior or {},
            "activation": activation or {},
            "import_metadata": import_metadata or {},
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_flag", ["paused", "activation_disabled"])
async def test_profile_change_updates_key_without_commanding_when_blocked(
    make_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
    blocked_flag: str,
) -> None:
    """A profile can advance while a runtime latch blocks target adjustment."""
    config = _config(["light.lamp"], behavior={"adjust_on_profile_change": True})
    config["profiles"]["night"] = {
        "name": "Night",
        "activation_targets": {"light.lamp": {"state": "on", "brightness_pct": 20}},
        "off_targets": {},
        "device_settings": {},
    }
    controller = make_controller(config)
    controller.flags.activated = True
    setattr(controller.flags, blocked_flag, True)
    execute = AsyncMock()
    stays = Mock()
    monkeypatch.setattr(controller, "_async_execute_activation", execute)
    monkeypatch.setattr(controller, "_update_stays_timers", stays)

    await controller._async_profile_changed("night")

    assert controller.active_profile == "night"
    stays.assert_called_once_with()
    execute.assert_not_awaited()


@pytest.mark.parametrize(("weekdays", "expected_calls"), [([], 0), (["mon"], 1)])
def test_day_specific_time_requires_at_least_one_weekday(
    make_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
    weekdays: list[str],
    expected_calls: int,
) -> None:
    """An empty day selection disables, rather than broadens, the schedule."""
    tracked: list[dict[str, int]] = []

    def track_time(
        _hass: HomeAssistant,
        _action: Any,
        *,
        hour: int,
        minute: int,
        second: int,
    ) -> Mock:
        tracked.append({"hour": hour, "minute": minute, "second": second})
        return Mock()

    monkeypatch.setattr(controller_module, "async_track_time_change", track_time)
    controller = make_controller(
        _config(
            activation={
                "day_time": ["06:07:08"],
                "day_time_event": "time",
                "weekdays": weekdays,
            }
        )
    )

    controller._attach_time_listeners()

    assert len(tracked) == expected_calls
    if expected_calls:
        assert tracked == [{"hour": 6, "minute": 7, "second": 8}]


@pytest.mark.asyncio
async def test_shade_tilt_target_fails_closed_without_service_call(
    hass: HomeAssistant,
    make_controller: Any,
    service_recorder: ServiceRecorder,
) -> None:
    """A stale invalid shade/tilt pairing cannot crash or move a cover."""
    config = _config(["cover.shade"])
    config["device_settings"]["cover.shade"]["control_as"] = "shade"
    controller = make_controller(config)
    hass.states.async_set("cover.shade", "open", {"current_tilt_position": 50})
    service_recorder.register(
        hass,
        "cover",
        "open_cover",
        "set_cover_position",
        "set_cover_tilt_position",
    )

    await controller._async_apply_target(
        "cover.shade",
        {"state": "tilt", "tilt_position": 15},
        0,
        False,
        Context(),
        True,
    )

    assert service_recorder.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entity_id", "target", "domain", "services"),
    [
        ("cover.blind", {"state": "position"}, "cover", ["set_cover_position"]),
        (
            "fan.ceiling",
            {"state": "on", "percentage": float("nan")},
            "fan",
            ["turn_on"],
        ),
        (
            "light.lamp",
            {"state": "on", "rgb_color": [1, 2]},
            "light",
            ["turn_on"],
        ),
    ],
)
async def test_malformed_command_targets_never_move_a_device(
    hass: HomeAssistant,
    make_controller: Any,
    service_recorder: ServiceRecorder,
    entity_id: str,
    target: dict[str, Any],
    domain: str,
    services: list[str],
) -> None:
    """Manual/stale configuration errors are diagnostics, not commands or crashes."""
    controller = make_controller(_config([entity_id]))
    hass.states.async_set(entity_id, "off")
    service_recorder.register(hass, domain, *services)

    await controller._async_apply_target(entity_id, target, 0, False, Context(), True)

    assert service_recorder.calls == []
    assert controller.status["device_errors"][entity_id].startswith("Invalid target:")


@pytest.mark.asyncio
async def test_import_revision_discards_replaced_entry_runtime(
    make_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement import never inherits the prior room's live jobs or flags."""
    controller: RoomLightingController = make_controller(
        _config(
            import_metadata={
                "source": "hubitat",
                "initially_paused": True,
                "runtime_revision": "new-import",
            }
        )
    )
    controller._store = MemoryStore(
        {
            "runtime_revision": "old-import",
            "flags": {"activated": True, "paused": False},
            "timers": {"elapsed_off": {"deadline": "2099-01-01T00:00:00+00:00"}},
            "transition": {"old": "command stream"},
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

    assert controller.flags.paused is True
    assert controller.flags.activated is False
    assert controller.flags.last_reason == "Imported configuration starts paused"
    restore_timers.assert_not_called()
    restore_transition.assert_not_called()
    assert controller._storage_payload()["runtime_revision"] == "new-import"


def test_running_stay_counts_only_for_the_current_generation(
    make_controller: Any,
) -> None:
    """A dequeued stay remains pending, while a superseded callback does not."""
    controller = make_controller(_config())
    controller._timer_generations["stay_motion"] = 4
    controller._running_timer_actions.add(("stay_motion", 4))
    assert controller.pending_stays is True

    controller._timer_generations["stay_motion"] = 5
    assert controller.pending_stays is False


@pytest.mark.asyncio
async def test_simultaneous_toggles_choose_direction_under_one_lock(
    make_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two concurrent toggles serialize into Activation followed by Turn Off."""
    controller = make_controller(_config())
    entered = asyncio.Event()
    release = asyncio.Event()
    order: list[str] = []

    async def activate(**_kwargs: Any) -> bool:
        order.append("activate")
        entered.set()
        await release.wait()
        controller.flags.activated = True
        return True

    async def turn_off(**_kwargs: Any) -> bool:
        order.append("turn_off")
        controller.flags.activated = False
        return True

    monkeypatch.setattr(controller, "_async_activate_locked", activate)
    monkeypatch.setattr(controller, "_async_turn_off_locked", turn_off)

    first = asyncio.create_task(controller.async_toggle(reason="first"))
    await entered.wait()
    second = asyncio.create_task(controller.async_toggle(reason="second"))
    await asyncio.sleep(0)
    release.set()

    assert await asyncio.gather(first, second) == [True, True]
    assert order == ["activate", "turn_off"]
    assert controller.flags.activated is False


@pytest.mark.asyncio
async def test_unload_persists_due_timer_dequeued_behind_operation_lock(
    make_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A due reducer queued at unload is restored later instead of disappearing."""
    controller = make_controller(_config())
    store = MemoryStore()
    controller._store = store
    controller._started = True
    callbacks: list[Any] = []

    def call_later(_hass: HomeAssistant, _seconds: float, callback: Any) -> Mock:
        callbacks.append(callback)
        return Mock()

    monkeypatch.setattr(controller_module, "async_call_later", call_later)
    controller._schedule(
        "activation_delay",
        5,
        lambda: controller._async_delayed_activation(
            "persist me", None, None, None, None, "motion"
        ),
        "motion",
        payload={"reason": "persist me", "source_kind": "motion"},
    )

    async with controller._lock:
        callbacks[0](controller_module.dt_util.utcnow())
        await asyncio.sleep(0)
        stop_task = asyncio.create_task(controller.async_stop())
        await asyncio.sleep(0)
        assert controller._stopping is True

    await stop_task

    assert len(store.saved) == 1
    saved = store.saved[0]["timers"]["activation_delay"]
    assert saved["source"] == "motion"
    assert saved["payload"] == {"reason": "persist me", "source_kind": "motion"}


def test_malformed_numeric_state_attributes_fail_closed() -> None:
    """Bad driver attributes cannot crash capture or satisfy a target."""
    malformed_cover = State(
        "cover.shade",
        "closed",
        {"current_position": "not-a-number"},
    )
    malformed_light = State(
        "light.lamp",
        "on",
        {
            "brightness": "nan",
            "rgb_color": [1, "inf"],
            "color_temp_kelvin": "unknown",
        },
    )

    assert is_on_state(malformed_cover) is False
    assert capture_target(malformed_light) == {"state": "on"}
    assert (
        states_match_target(malformed_light, {"state": "on", "brightness_pct": 50})
        is False
    )
    assert (
        states_match_target(
            State("light.lamp", "on", {"rgb_color": [1]}),
            {"state": "on", "rgb_color": [1, 2, 3]},
        )
        is False
    )
    assert (
        states_match_target(
            State("cover.shade", "open", {"current_position": 50}),
            {"state": "position"},
        )
        is False
    )

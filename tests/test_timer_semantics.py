"""Regression tests for pending-work and device-command semantics."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.room_lighting.controller import RoomLightingController
from custom_components.room_lighting.model import normalize_config

from .conftest import ServiceRecorder


def _config(
    entities: list[str] | None = None,
    *,
    behavior: dict[str, Any] | None = None,
    turn_off: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entity_ids = entities or []
    return normalize_config(
        {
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
            "turn_off": turn_off or {},
        }
    )


@pytest.mark.asyncio
async def test_accepted_already_active_event_cancels_stale_stay_work(
    make_controller: Any,
) -> None:
    """A fresh qualifying event cancels pending stay-based Turn Off work."""
    controller = make_controller(_config())
    controller.flags.activated = True
    cancelled: list[str] = []
    for name in ("stay_motion", "stay_contact", "stay_both"):
        controller._timers[name] = lambda key=name: cancelled.append(key)
    controller._stay_started_at = {
        "motion": dt_util.utcnow(),
        "contact": dt_util.utcnow(),
    }

    assert await controller.async_activate(reason="fresh activity") is False

    assert sorted(cancelled) == ["stay_both", "stay_contact", "stay_motion"]
    assert controller._stay_started_at == {}


def test_wait_for_both_preserves_each_conditions_elapsed_time(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Staggered motion/contact readiness does not restart the longer stay."""
    controller = RoomLightingController(
        hass,
        SimpleNamespace(entry_id="staggered-room"),
        _config(
            behavior={"wait_for_both": True},
            turn_off={
                "all_motion_entities": ["binary_sensor.motion"],
                "motion_stay_seconds": 10,
                "all_contact_entities": ["binary_sensor.contact"],
                "contact_stay_seconds": 30,
            },
        ),
    )
    hass.states.async_set("binary_sensor.motion", "off")
    hass.states.async_set("binary_sensor.contact", "off")
    now = dt_util.utcnow()
    controller._stay_started_at = {
        "motion": now - timedelta(seconds=20),
        "contact": now - timedelta(seconds=5),
    }
    scheduled: dict[str, Any] = {}

    def capture_schedule(
        name: str,
        seconds: float,
        _action: Any,
        source: str,
        **kwargs: Any,
    ) -> None:
        scheduled.update(name=name, seconds=seconds, source=source, kwargs=kwargs)

    monkeypatch.setattr(controller, "_schedule", capture_schedule)

    controller._update_stays_timers()

    assert scheduled["name"] == "stay_both"
    assert scheduled["source"] == "combined_stay"
    assert scheduled["seconds"] == pytest.approx(25, abs=0.2)


def test_profile_duration_retimes_inflight_stay_from_original_start(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new profile duration adopts the already elapsed stay interval."""
    config = _config(
        turn_off={
            "all_motion_entities": ["binary_sensor.motion"],
            "motion_stay_seconds": 10,
        }
    )
    config["profiles"]["night"] = {
        "name": "Night",
        "activation_targets": {},
        "off_targets": {},
        "device_settings": {},
        "motion_stay_seconds": 20,
    }
    controller = RoomLightingController(
        hass, SimpleNamespace(entry_id="retimed-room"), config
    )
    controller.flags.active_profile = "night"
    hass.states.async_set("binary_sensor.motion", "off")
    controller._stay_started_at = {"motion": dt_util.utcnow() - timedelta(seconds=4)}
    scheduled: dict[str, Any] = {}

    def capture_schedule(
        name: str,
        seconds: float,
        _action: Any,
        source: str,
        **_kwargs: Any,
    ) -> None:
        scheduled.update(name=name, seconds=seconds, source=source)

    monkeypatch.setattr(controller, "_schedule", capture_schedule)

    controller._update_stays_timers()

    assert scheduled["name"] == "stay_motion"
    assert scheduled["seconds"] == pytest.approx(16, abs=0.2)
    assert controller._storage_payload()["stay_started_at"]["motion"]


@pytest.mark.asyncio
async def test_delayed_callbacks_are_gated_during_unload(
    make_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A callback queued before stop cannot command devices after unload starts."""
    controller = make_controller(_config())
    activation = AsyncMock()
    turn_off = AsyncMock()
    monkeypatch.setattr(controller, "_async_execute_activation", activation)
    monkeypatch.setattr(controller, "_async_execute_turn_off", turn_off)
    controller._stopping = True

    await controller._async_delayed_activation("queued", None, None, None, None)
    await controller._async_delayed_turn_off("queued", None, None, "motion_stay")

    activation.assert_not_awaited()
    turn_off.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_activating_light_limits_targets_even_when_act_is_disabled(
    make_controller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Light-domain switch means never fall back to activating every member."""
    config = _config(
        ["light.trigger", "light.other"],
        behavior={"activate_only_triggering_switch": True},
    )
    controller = make_controller(config)
    apply_targets = AsyncMock()
    monkeypatch.setattr(controller, "_async_apply_targets", apply_targets)

    await controller._async_execute_activation(
        reason="light switch",
        transition=None,
        context=None,
        source_entity="light.trigger",
        genuine_transition=True,
        force_operation=False,
    )
    assert set(apply_targets.await_args.args[0]) == {"light.trigger"}

    controller.config["device_settings"]["light.trigger"]["activate"] = False
    apply_targets.reset_mock()
    await controller._async_execute_activation(
        reason="Act-disabled light switch",
        transition=None,
        context=None,
        source_entity="light.trigger",
        genuine_transition=False,
        force_operation=False,
    )
    assert apply_targets.await_args.args[0] == {}


@pytest.mark.asyncio
async def test_light_controlled_as_switch_never_receives_fade_payload(
    hass: HomeAssistant,
    service_recorder: ServiceRecorder,
) -> None:
    """The Type=Switch coercion sends plain on/off despite a room fade time."""
    config = _config(["light.plug"])
    config["device_settings"]["light.plug"].update(
        {
            "control_as": "switch",
            "target": {"state": "on", "brightness_pct": 75},
        }
    )
    controller = RoomLightingController(
        hass, SimpleNamespace(entry_id="switch-coercion-room"), config
    )
    service_recorder.register(hass, "light", "turn_on", "turn_off")
    hass.states.async_set("light.plug", "off")

    await controller._async_apply_target(
        "light.plug",
        {"state": "on", "brightness_pct": 75},
        8,
        False,
        Context(),
        False,
    )

    assert len(service_recorder.calls) == 1
    assert service_recorder.calls[0].service == "turn_on"
    assert service_recorder.calls[0].data == {"entity_id": "light.plug"}

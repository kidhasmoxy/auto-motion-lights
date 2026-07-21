"""Hubitat-style per-device setup probe tests."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType

from custom_components.room_lighting.config_flow import (
    RoomLightingOptionsFlow,
    _probe_status_label,
)
from custom_components.room_lighting.controller import (
    RoomLightingController,
    RoomLightingRuntime,
)
from custom_components.room_lighting.model import normalize_config

from .conftest import MemoryStore


def _config(entity_id: str) -> dict[str, Any]:
    """Build one normalized controlled-device row."""
    return normalize_config(
        {
            "name": "Probe room",
            "controlled_entities": [entity_id],
            "device_settings": {
                entity_id: {
                    "activate": True,
                    "turn_off": True,
                    "force": False,
                    "control_as": "auto",
                    "target": {"state": "on"},
                    "off_target": {"state": "off"},
                }
            },
        }
    )


@pytest.mark.asyncio
async def test_stateful_probe_toggles_restores_and_persists_report_status(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """A matching state report earns a check and the original state is restored."""
    controller = make_controller(_config("light.lamp"))
    store = MemoryStore()
    controller._store = store
    calls: list[str] = []
    hass.states.async_set("light.lamp", "off")

    async def update_state(call: ServiceCall) -> None:
        calls.append(call.service)
        hass.states.async_set(
            "light.lamp",
            "on" if call.service == "turn_on" else "off",
            context=call.context,
        )

    hass.services.async_register("light", "turn_on", update_state)
    hass.services.async_register("light", "turn_off", update_state)

    result = await controller.async_probe_device("light.lamp", report_timeout=0.2)

    assert calls == ["turn_on", "turn_off"]
    assert result["result"] == "success"
    assert result["reported_state"] == "on"
    assert result["restoration"] == "success"
    assert result["report_timeout_seconds"] == 0.2
    assert hass.states.get("light.lamp").state == "off"
    assert controller.status["device_probes"]["light.lamp"] == result
    assert controller.status["device_no_report"] == []
    assert store.saved[-1]["device_probes"]["light.lamp"] == result


@pytest.mark.asyncio
async def test_probe_records_x_when_commands_produce_no_report(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """A command accepted without a state/report event persists an X equivalent."""
    controller = make_controller(_config("switch.plug"))
    controller._store = MemoryStore()
    hass.states.async_set("switch.plug", "off")
    calls: list[str] = []

    async def accept_without_report(call: ServiceCall) -> None:
        calls.append(call.service)

    hass.services.async_register("switch", "turn_on", accept_without_report)
    hass.services.async_register("switch", "turn_off", accept_without_report)

    result = await controller.async_probe_device("switch.plug", report_timeout=0.01)

    assert calls == ["turn_on", "turn_off"]
    assert result["result"] == "no_report"
    assert result["restoration"] == "no_report"
    assert controller.status["device_no_report"] == ["switch.plug"]
    assert _probe_status_label(result) == "X no report"


@pytest.mark.asyncio
async def test_probe_accepts_an_unchanged_state_report(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Repeated reports count even when HA correctly omits state_changed."""
    controller = make_controller(_config("light.lamp"))
    hass.states.async_set("light.lamp", "on")

    async def repeat_current_state(call: ServiceCall) -> None:
        hass.states.async_set("light.lamp", "on", context=call.context)

    hass.services.async_register("light", "turn_on", repeat_current_state)

    reported, state, error = await controller._async_command_and_wait_for_report(
        "light.lamp", {"state": "on"}, report_timeout=0.2
    )

    assert (reported, state, error) == (True, "on", None)


@pytest.mark.asyncio
async def test_cover_probe_uses_nearby_position_and_restores(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Cover testing is observable while limiting travel and preserving position."""
    controller = make_controller(_config("cover.blind"))
    controller._store = MemoryStore()
    hass.states.async_set("cover.blind", "open", {"current_position": 40})
    positions: list[int] = []

    async def move_cover(call: ServiceCall) -> None:
        position = int(call.data["position"])
        positions.append(position)
        hass.states.async_set(
            "cover.blind",
            "open" if position else "closed",
            {"current_position": position},
            context=call.context,
        )

    hass.services.async_register("cover", "set_cover_position", move_cover)

    result = await controller.async_probe_device("cover.blind", report_timeout=0.2)

    assert positions == [45, 40]
    assert result["result"] == "success"
    assert result["expected"] == {"state": "position", "position": 45}
    assert result["restoration"] == "success"
    assert hass.states.get("cover.blind").attributes["current_position"] == 40


@pytest.mark.asyncio
async def test_stateless_button_probe_is_not_applicable_and_never_presses(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """The setup circle is an on/off report test, not a stateless button action."""
    controller = make_controller(_config("button.scene"))
    controller._store = MemoryStore()
    hass.states.async_set("button.scene", "2026-07-19T12:00:00+00:00")
    press = AsyncMock()
    hass.services.async_register("button", "press", press)

    result = await controller.async_probe_device("button.scene", report_timeout=0.01)

    assert result["result"] == "not_applicable"
    assert result["restoration"] == "not_applicable"
    press.assert_not_awaited()
    assert _probe_status_label(result) == "\u2014 not applicable"


@pytest.mark.asyncio
async def test_probe_status_restores_from_runtime_storage(
    hass: HomeAssistant,
) -> None:
    """Saved report markers survive an entry/controller restart."""
    entry = SimpleNamespace(entry_id="restored-probe-room")
    controller = RoomLightingController(hass, entry, _config("light.lamp"))
    controller._store = MemoryStore(
        {
            "device_probes": {
                "light.lamp": {
                    "result": "no_report",
                    "tested_at": "2026-07-19T12:00:00+00:00",
                    "detail": "No matching device report before timeout",
                },
                "light.no_longer_controlled": {"result": "success"},
            }
        }
    )
    hass.states.async_set("light.lamp", "off")

    await controller.async_start()

    assert set(controller.status["device_probes"]) == {"light.lamp"}
    assert controller.status["device_no_report"] == ["light.lamp"]
    await controller.async_stop()


@pytest.mark.asyncio
async def test_options_menu_runs_probe_and_shows_persisted_result(
    hass: HomeAssistant,
) -> None:
    """The room GUI exposes device testing and a result/details screen."""
    config = _config("light.lamp")
    probe = AsyncMock(
        return_value={
            "result": "no_report",
            "tested_at": "2026-07-19T12:00:00+00:00",
            "detail": "No matching device report before timeout",
            "restoration": "success",
            "report_timeout_seconds": 3.0,
        }
    )
    fake_controller = SimpleNamespace(
        status={"device_probes": {"light.lamp": {"result": "success"}}},
        async_probe_device=probe,
    )
    entry = SimpleNamespace(runtime_data=RoomLightingRuntime(fake_controller))

    class TestOptionsFlow(RoomLightingOptionsFlow):
        @property
        def config_entry(self) -> Any:
            return entry

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = config
    hass.states.async_set("light.lamp", "off", {"friendly_name": "Lamp"})

    menu = await flow.async_step_init()
    assert menu["type"] is FlowResultType.MENU
    assert "device_probe" in menu["menu_options"]

    selection = await flow.async_step_device_probe()
    assert selection["type"] is FlowResultType.FORM
    assert selection["step_id"] == "device_probe"
    device_selector = next(iter(selection["data_schema"].schema.values()))
    assert device_selector.config["options"][0]["label"] == ("Lamp — ✓ report received")

    result = await flow.async_step_device_probe({"entity_id": "light.lamp"})
    probe.assert_awaited_once_with("light.lamp")
    assert result["step_id"] == "device_probe_result"
    assert result["description_placeholders"] == {
        "entity_id": "light.lamp",
        "result": "X no report",
        "detail": "No matching device report before timeout",
        "restoration": "success",
        "report_timeout": "3 seconds",
        "tested_at": "2026-07-19T12:00:00+00:00",
    }

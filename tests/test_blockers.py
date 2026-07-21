"""First-class Hubitat-style blocker tests."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from homeassistant.core import HomeAssistant, State

from custom_components.room_lighting import const
from custom_components.room_lighting.config_flow import _blocker_schema
from custom_components.room_lighting.controller import RoomLightingController

from .conftest import ServiceRecorder


def _config(
    *,
    activation_blockers: dict[str, object] | None = None,
    off_blockers: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "name": "Blocker test",
        "controlled_entities": ["light.lamp"],
        "device_settings": {
            "light.lamp": {
                "activate": True,
                "turn_off": True,
                "force": False,
                "control_as": "auto",
                "target": {"state": "on"},
                "off_target": {"state": "off"},
            }
        },
        "activation_blockers": activation_blockers or {},
        "off_blockers": off_blockers or {},
    }


def test_blocker_schemas_accept_every_guided_family() -> None:
    """Both forms retain the values needed by the exact blocker menus."""
    activation = _blocker_schema({}, turning_off=False)(
        {
            const.CONF_SWITCH_ON_ENTITIES: ["switch.block"],
            const.CONF_CONTACT_CLOSE_ENTITIES: ["binary_sensor.door"],
            const.CONF_ILLUMINANCE_ENTITIES: ["sensor.lux"],
            const.CONF_ILLUMINANCE_ABOVE: 100,
            const.CONF_PRESENCE_ENTITIES: ["person.alex"],
            const.CONF_TIME_START: "22:00:00",
            const.CONF_TIME_END: "06:00:00",
            const.CONF_WEEKDAYS: ["mon", "fri"],
            const.CONF_MODE_VALUES: ["Night"],
            const.CONF_MANUAL_OFF: True,
        }
    )
    assert activation[const.CONF_ILLUMINANCE_ABOVE] == 100
    assert activation[const.CONF_MANUAL_OFF] is True

    turn_off = _blocker_schema({}, turning_off=True)(
        {
            const.CONF_MOTION_ENTITIES: ["binary_sensor.motion"],
            const.CONF_ILLUMINANCE_BELOW: 20,
            const.CONF_STAYS_PENDING: True,
        }
    )
    assert turn_off[const.CONF_MOTION_ENTITIES] == ["binary_sensor.motion"]
    assert turn_off[const.CONF_STAYS_PENDING] is True


@pytest.mark.asyncio
async def test_any_true_guided_activation_blocker_blocks_the_operation(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Blocker rows have OR semantics and do not require inverted HA conditions."""
    controller = make_controller(
        _config(
            activation_blockers={
                const.CONF_SWITCH_ON_ENTITIES: ["switch.block"],
                const.CONF_CONTACT_CLOSE_ENTITIES: ["binary_sensor.door"],
            }
        )
    )
    service_recorder.register(hass, "light", "turn_on")
    hass.states.async_set("light.lamp", "off")
    hass.states.async_set("switch.block", "on")
    hass.states.async_set("binary_sensor.door", "on")

    assert await controller.async_activate(reason="motion") is False
    assert service_recorder.calls == []
    assert "selected switch is on" in controller.flags.last_reason

    hass.states.async_set("switch.block", "off")
    assert await controller.async_activate(reason="motion") is True
    assert len(service_recorder.calls) == 1


@pytest.mark.asyncio
async def test_presence_and_motion_blockers_use_current_state_only_when_requested(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """No-one-home blocks Activation and active motion blocks Turn Off."""
    controller = make_controller(
        _config(
            activation_blockers={
                const.CONF_PRESENCE_ENTITIES: ["person.alex"],
            },
            off_blockers={
                const.CONF_MOTION_ENTITIES: ["binary_sensor.motion"],
            },
        )
    )
    service_recorder.register(hass, "light", "turn_on", "turn_off")
    hass.states.async_set("light.lamp", "off")
    hass.states.async_set("person.alex", "not_home")
    assert await controller.async_activate(reason="motion") is False

    hass.states.async_set("person.alex", "home")
    assert await controller.async_activate(reason="motion") is True
    hass.states.async_set("light.lamp", "on")
    hass.states.async_set("binary_sensor.motion", "on")
    assert await controller.async_turn_off(reason="elapsed") is False

    hass.states.async_set("binary_sensor.motion", "off")
    assert await controller.async_turn_off(reason="elapsed") is True


@pytest.mark.asyncio
async def test_manual_off_blocker_latches_from_external_turn_off(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """The guided manual-off condition owns the latch even without legacy behavior."""
    controller = make_controller(
        _config(activation_blockers={const.CONF_MANUAL_OFF: True})
    )
    controller.flags.activated = True
    controller._handle_external_control_change(
        "light.lamp",
        State("light.lamp", "on"),
        State("light.lamp", "off"),
    )

    assert controller.flags.manual_off_latched is True
    assert await controller.async_activate(reason="motion") is False
    assert "runtime latch" in controller.flags.last_reason


@pytest.mark.asyncio
async def test_unknown_presence_never_proves_everyone_absent(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
) -> None:
    """Missing/unknown reports are fail-safe, not silently treated as away."""
    controller = make_controller(
        _config(
            activation_blockers={
                const.CONF_PRESENCE_ENTITIES: ["person.alex", "person.sam"],
            }
        )
    )
    hass.states.async_set("person.alex", "not_home")
    hass.states.async_set("person.sam", "unknown")

    assert controller._guided_blocker_reason(turning_off=False) is None

    hass.states.async_set("person.sam", "not_home")
    assert controller._guided_blocker_reason(turning_off=False) == "no one is home"


@pytest.mark.asyncio
async def test_activator_condition_bypass_applies_to_guided_manual_off_only(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Ignoring conditions does not accidentally bypass the legacy safety latch."""
    service_recorder.register(hass, "light", "turn_on")
    hass.states.async_set("light.lamp", "off")
    controller = make_controller(
        {
            **_config(
                activation_blockers={const.CONF_MANUAL_OFF: True},
            ),
            "behavior": {const.CONF_ACTIVATOR_IGNORE_ACTIVATION_CONDITIONS: True},
        }
    )
    controller.flags.manual_off_latched = True

    assert (
        await controller.async_activate(
            reason="activator",
            source_kind="activator",
            command_target={"state": "on"},
        )
        is True
    )

    strict = make_controller(
        {
            **_config(
                activation_blockers={const.CONF_MANUAL_OFF: True},
            ),
            "behavior": {
                const.CONF_ACTIVATOR_IGNORE_ACTIVATION_CONDITIONS: True,
                const.CONF_MANUAL_OFF_LOCKOUT: True,
            },
        }
    )
    strict.flags.manual_off_latched = True
    assert (
        await strict.async_activate(
            reason="activator",
            source_kind="activator",
            command_target={"state": "on"},
        )
        is False
    )

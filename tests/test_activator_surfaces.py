"""Typed Room Lights Activator surface and command-family tests."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol
from homeassistant.components.cover import CoverEntityFeature
from homeassistant.components.fan import FanEntityFeature
from homeassistant.components.light import ColorMode, LightEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory

from custom_components.room_lighting import const
from custom_components.room_lighting.button import RoomActivatorButton
from custom_components.room_lighting.button import (
    async_setup_entry as async_setup_button_entry,
)
from custom_components.room_lighting.config_flow import _behavior_schema
from custom_components.room_lighting.controller import (
    RoomLightingController,
    RoomLightingRuntime,
)
from custom_components.room_lighting.cover import RoomActivatorCover
from custom_components.room_lighting.cover import (
    async_setup_entry as async_setup_cover_entry,
)
from custom_components.room_lighting.light import RoomActivatorLight
from custom_components.room_lighting.light import (
    async_setup_entry as async_setup_light_entry,
)
from custom_components.room_lighting.model import normalize_config
from custom_components.room_lighting.switch import RoomActivatorSwitch
from custom_components.room_lighting.switch import (
    async_setup_entry as async_setup_switch_entry,
)

from .conftest import ServiceRecorder


def _controller(
    hass: HomeAssistant,
    activator_type: str,
    *,
    create_activator: bool = True,
) -> RoomLightingController:
    """Build one typed Activator controller."""
    return RoomLightingController(
        hass,
        SimpleNamespace(entry_id="typed-room"),
        {
            "name": "Typed room",
            "behavior": {
                "create_activator": create_activator,
                "activator_name": "Typed Activator",
                "activator_type": activator_type,
            },
        },
    )


async def _platform_entities(
    setup: object, controller: RoomLightingController
) -> list[object]:
    """Collect entities emitted by a platform setup callback."""
    added: list[object] = []
    entry = SimpleNamespace(
        entry_id="typed-room", runtime_data=RoomLightingRuntime(controller)
    )
    await setup(None, entry, added.extend)  # type: ignore[operator]
    return added


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("activator_type", "light_count", "cover_count", "switch_count"),
    [
        (const.ACTIVATOR_TYPE_SWITCH, 0, 0, 2),
        (const.ACTIVATOR_TYPE_DIMMER, 1, 0, 1),
        (const.ACTIVATOR_TYPE_BULB, 1, 0, 1),
        (const.ACTIVATOR_TYPE_SHADE, 0, 1, 1),
        (const.ACTIVATOR_TYPE_FULL, 1, 1, 2),
    ],
)
async def test_exact_ha_surfaces_for_every_activator_type(
    hass: HomeAssistant,
    activator_type: str,
    light_count: int,
    cover_count: int,
    switch_count: int,
) -> None:
    """Project Hubitat capabilities into separate valid HA domains."""
    controller = _controller(hass, activator_type)
    lights = await _platform_entities(async_setup_light_entry, controller)
    covers = await _platform_entities(async_setup_cover_entry, controller)
    switches = await _platform_entities(async_setup_switch_entry, controller)
    buttons = await _platform_entities(async_setup_button_entry, controller)

    assert len(lights) == light_count
    assert len(covers) == cover_count
    assert len(switches) == switch_count  # Includes Activation-enabled control.
    activator_buttons = [
        entity for entity in buttons if isinstance(entity, RoomActivatorButton)
    ]
    assert len(activator_buttons) == 1
    assert activator_buttons[0].entity_category is None

    facets = [
        entity
        for entity in [*lights, *covers, *switches, *buttons]
        if isinstance(
            entity,
            (
                RoomActivatorLight,
                RoomActivatorCover,
                RoomActivatorSwitch,
                RoomActivatorButton,
            ),
        )
    ]
    assert facets
    assert {next(iter(entity.device_info["identifiers"])) for entity in facets} == {
        (const.DOMAIN, "typed-room_activator")
    }
    assert {entity.device_info["name"] for entity in facets} == {"Typed Activator"}
    assert len({entity.unique_id for entity in facets}) == len(facets)

    names = {type(entity): entity.name for entity in facets}
    expected_names: dict[type[object], str | None] = {
        RoomActivatorButton: "Push",
    }
    if activator_type == const.ACTIVATOR_TYPE_FULL:
        expected_names.update(
            {
                RoomActivatorLight: "Light",
                RoomActivatorCover: "Shade",
                RoomActivatorSwitch: "Switch",
            }
        )
    elif activator_type in {const.ACTIVATOR_TYPE_DIMMER, const.ACTIVATOR_TYPE_BULB}:
        expected_names[RoomActivatorLight] = None
    elif activator_type == const.ACTIVATOR_TYPE_SHADE:
        expected_names[RoomActivatorCover] = None
    else:
        expected_names[RoomActivatorSwitch] = None
    assert names == expected_names


@pytest.mark.asyncio
async def test_disabled_activator_emits_no_capability_surfaces(
    hass: HomeAssistant,
) -> None:
    """Keep existing room controls while omitting every optional Activator facet."""
    controller = _controller(hass, const.ACTIVATOR_TYPE_FULL, create_activator=False)
    assert await _platform_entities(async_setup_light_entry, controller) == []
    assert await _platform_entities(async_setup_cover_entry, controller) == []
    switches = await _platform_entities(async_setup_switch_entry, controller)
    buttons = await _platform_entities(async_setup_button_entry, controller)
    assert not any(isinstance(entity, RoomActivatorSwitch) for entity in switches)
    assert not any(isinstance(entity, RoomActivatorButton) for entity in buttons)


def test_activator_type_schema_and_legacy_default() -> None:
    """Expose every type while retaining bulb for configurations that predate it."""
    assert normalize_config({})["behavior"]["activator_type"] == "bulb"
    schema = _behavior_schema({})
    for activator_type in const.ACTIVATOR_TYPES:
        result = schema({"activator_type": activator_type})
        assert result["activator_type"] == activator_type
    with pytest.raises(vol.Invalid):
        schema({"activator_type": "not-a-driver"})


@pytest.mark.asyncio
async def test_dimmer_and_ordinary_push_semantics(hass: HomeAssistant) -> None:
    """A dimmer is brightness-only and push is normal, non-forced Activation."""
    controller = _controller(hass, const.ACTIVATOR_TYPE_DIMMER)
    light = RoomActivatorLight(SimpleNamespace(entry_id="typed-room"), controller)
    button = RoomActivatorButton(SimpleNamespace(entry_id="typed-room"), controller)
    controller.async_activate = AsyncMock(return_value=True)  # type: ignore[method-assign]

    assert light.supported_color_modes == {ColorMode.BRIGHTNESS}
    assert light.supported_features == LightEntityFeature.TRANSITION
    await light.async_turn_on(brightness=128, rgb_color=(1, 2, 3))
    assert controller.async_activate.await_args.kwargs["command_target"] == {
        "state": "on",
        "brightness_pct": 50.2,
    }

    await button.async_press()
    push_kwargs = controller.async_activate.await_args.kwargs
    assert push_kwargs["source_kind"] == "activator"
    assert push_kwargs["command_target"] is None
    assert "force" not in push_kwargs
    assert button.entity_category is not EntityCategory.CONFIG


def test_bulb_effect_surface_requires_reported_compatible_effects(
    hass: HomeAssistant,
) -> None:
    """Never advertise an Activator effect command that cannot reach a member."""
    controller = RoomLightingController(
        hass,
        SimpleNamespace(entry_id="effect-room"),
        {
            "controlled_entities": ["light.color", "light.switch_type"],
            "device_settings": {
                "light.color": {
                    "activate": True,
                    "control_as": "rgb",
                    "target": {"state": "on"},
                },
                "light.switch_type": {
                    "activate": True,
                    "control_as": "switch",
                    "target": {"state": "on"},
                },
            },
            "behavior": {
                "create_activator": True,
                "activator_type": const.ACTIVATOR_TYPE_BULB,
            },
        },
    )
    light = RoomActivatorLight(SimpleNamespace(entry_id="effect-room"), controller)
    assert light.effect_list is None
    assert light.supported_features == LightEntityFeature.TRANSITION

    hass.states.async_set(
        "light.color",
        "on",
        {
            "supported_features": int(LightEntityFeature.EFFECT),
            "supported_color_modes": ["rgb"],
            "effect_list": ["rainbow", "pulse", "rainbow"],
        },
    )
    hass.states.async_set(
        "light.switch_type",
        "on",
        {
            "supported_features": int(LightEntityFeature.EFFECT),
            "supported_color_modes": ["rgb"],
            "effect_list": ["must-not-leak"],
        },
    )

    assert light.effect_list == ["pulse", "rainbow"]
    assert light.supported_features == (
        LightEntityFeature.TRANSITION | LightEntityFeature.EFFECT
    )


@pytest.mark.asyncio
async def test_cover_surface_routes_position_tilt_and_off_normally(
    hass: HomeAssistant,
) -> None:
    """Shade commands use Activator Activation except close, which uses Turn Off."""
    controller = _controller(hass, const.ACTIVATOR_TYPE_SHADE)
    cover = RoomActivatorCover(SimpleNamespace(entry_id="typed-room"), controller)
    controller.async_activate = AsyncMock(return_value=True)  # type: ignore[method-assign]
    controller.async_turn_off = AsyncMock(return_value=True)  # type: ignore[method-assign]

    await cover.async_set_cover_position(position=37)
    assert controller.async_activate.await_args.kwargs["command_target"] == {
        "state": "position",
        "position": 37,
    }
    await cover.async_set_cover_tilt_position(tilt_position=61)
    assert controller.async_activate.await_args.kwargs["command_target"] == {
        "state": "tilt",
        "tilt_position": 61,
    }
    await cover.async_close_cover()
    assert controller.async_turn_off.await_args.kwargs["source_kind"] == "activator"


@pytest.mark.asyncio
async def test_direct_command_fanout_is_filtered_by_capability_family(
    hass: HomeAssistant,
    service_recorder: ServiceRecorder,
) -> None:
    """Level/color/shade commands never trigger unsupported member families."""
    entities = [
        "light.color",
        "light.binary",
        "fan.ceiling",
        "cover.blind",
        "switch.plug",
        "button.scene",
    ]
    config = {
        "name": "Full room",
        "controlled_entities": entities,
        "device_settings": {
            entity_id: {
                "activate": True,
                "turn_off": True,
                "target": {"state": "press"}
                if entity_id.startswith("button.")
                else {"state": "on"},
            }
            for entity_id in entities
        },
    }
    controller = RoomLightingController(
        hass, SimpleNamespace(entry_id="full-room"), config
    )
    hass.states.async_set("light.color", "off", {"supported_color_modes": ["rgb"]})
    hass.states.async_set("light.binary", "off", {"supported_color_modes": ["onoff"]})
    hass.states.async_set(
        "fan.ceiling",
        "off",
        {"supported_features": int(FanEntityFeature.SET_SPEED)},
    )
    hass.states.async_set(
        "cover.blind",
        "closed",
        {
            "supported_features": int(
                CoverEntityFeature.OPEN
                | CoverEntityFeature.SET_POSITION
                | CoverEntityFeature.SET_TILT_POSITION
            )
        },
    )
    hass.states.async_set("switch.plug", "off")
    hass.states.async_set("button.scene", "unknown")
    service_recorder.register(hass, "light", "turn_on")
    service_recorder.register(hass, "fan", "turn_on")
    service_recorder.register(hass, "cover", "set_cover_position", "open_cover")
    service_recorder.register(hass, "switch", "turn_on")
    service_recorder.register(hass, "button", "press")

    await controller.async_activate(
        source_kind="activator",
        command_target={"state": "on", "brightness_pct": 42},
    )
    assert [(call.domain, call.service) for call in service_recorder.calls] == [
        ("light", "turn_on"),
        ("fan", "turn_on"),
        ("cover", "set_cover_position"),
    ]

    service_recorder.calls.clear()
    await controller.async_activate(
        source_kind="activator",
        command_target={"state": "on", "rgb_color": [1, 2, 3]},
    )
    assert [(call.domain, call.service) for call in service_recorder.calls] == [
        ("light", "turn_on")
    ]

    service_recorder.calls.clear()
    await controller.async_activate(
        source_kind="activator", command_target={"state": "open"}
    )
    assert [(call.domain, call.service) for call in service_recorder.calls] == [
        ("cover", "open_cover")
    ]
    assert controller.flags.activator_position == 100

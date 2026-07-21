"""Conservative activator-only Home Assistant group-transport tests."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.room_lighting.controller import RoomLightingController
from custom_components.room_lighting.model import normalize_config

from .conftest import ServiceRecorder


def _config(
    *,
    targets: Mapping[str, Mapping[str, Any]] | None = None,
    off_targets: Mapping[str, Mapping[str, Any]] | None = None,
    row_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    group_entity: str | None = "light.room_group",
    declared_members: Sequence[str] = ("light.one", "light.two"),
    behavior: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build two controlled lights and optional declared group membership."""
    entity_ids = ["light.one", "light.two"]
    targets = targets or {
        entity_id: {"state": "on", "brightness_pct": 40} for entity_id in entity_ids
    }
    off_targets = off_targets or {
        entity_id: {"state": "off"} for entity_id in entity_ids
    }
    row_overrides = row_overrides or {}
    settings: dict[str, Any] = {}
    for entity_id in entity_ids:
        settings[entity_id] = {
            "activate": True,
            "turn_off": True,
            "force": False,
            "control_as": "auto",
            "target": dict(targets[entity_id]),
            "off_target": dict(off_targets[entity_id]),
            **dict(row_overrides.get(entity_id, {})),
        }
    return normalize_config(
        {
            "name": "Grouped room",
            "controlled_entities": entity_ids,
            "device_settings": settings,
            "behavior": {
                "zigbee_group_entity": group_entity,
                "zigbee_group_members": list(declared_members),
                **dict(behavior or {}),
            },
        }
    )


def _set_group_state(
    hass: HomeAssistant,
    *,
    reported_members: Sequence[str] | None,
    supported_color_modes: Sequence[str] = ("brightness",),
) -> None:
    """Publish a group state with optional HA-reported member entity IDs."""
    attributes: dict[str, Any] = {"supported_color_modes": list(supported_color_modes)}
    if reported_members is not None:
        attributes["entity_id"] = list(reported_members)
    hass.states.async_set("light.room_group", "off", attributes)


def _set_member_states(
    hass: HomeAssistant,
    *,
    one_modes: Sequence[str] = ("brightness",),
    two_modes: Sequence[str] | None = None,
) -> None:
    """Publish explicit member capabilities for direct Activator overrides."""
    hass.states.async_set(
        "light.one", "off", {"supported_color_modes": list(one_modes)}
    )
    hass.states.async_set(
        "light.two",
        "off",
        {"supported_color_modes": list(two_modes or one_modes)},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["activate", "turn_off"])
async def test_ordinary_operations_always_stay_on_member_commands(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
    operation: str,
) -> None:
    """ZGM is tied to activator commands, not ordinary room means/services."""
    controller = make_controller(_config())
    initial_state = "off" if operation == "activate" else "on"
    service = "turn_on" if operation == "activate" else "turn_off"
    service_recorder.register(hass, "light", service)
    hass.states.async_set("light.one", initial_state)
    hass.states.async_set("light.two", initial_state)
    _set_group_state(hass, reported_members=("light.one", "light.two"))

    if operation == "activate":
        assert await controller.async_activate(reason="ordinary motion") is True
    else:
        controller.flags.activated = True
        assert await controller.async_turn_off(reason="ordinary vacancy") is True

    assert [call.data["entity_id"] for call in service_recorder.calls] == [
        "light.one",
        "light.two",
    ]
    diagnostics = controller.status["group_transport"]
    assert diagnostics["last_path"] == "members"
    assert "only to activator commands" in diagnostics["last_fallback_reason"]


@pytest.mark.asyncio
async def test_direct_activator_level_command_uses_hybrid_group_and_member_path(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Confirmed ZGM members group while nonmembers receive identical commands."""
    controller = make_controller(_config(declared_members=("light.one",)))
    service_recorder.register(hass, "light", "turn_on")
    _set_member_states(hass)
    _set_group_state(hass, reported_members=("light.one",))

    assert (
        await controller.async_activate(
            reason="activator level",
            source_kind="activator",
            command_target={"state": "on", "brightness_pct": 25},
        )
        is True
    )

    assert [dict(call.data) for call in service_recorder.calls] == [
        {"entity_id": "light.room_group", "brightness_pct": 25},
        {"entity_id": "light.two", "brightness_pct": 25},
    ]
    diagnostics = controller.status["group_transport"]
    assert diagnostics["last_path"] == "hybrid"
    assert diagnostics["last_group_member_count"] == 1
    assert diagnostics["last_individual_member_count"] == 1
    assert diagnostics["last_membership_basis"] == "reported_entity_ids"
    assert diagnostics["transport_scope"] == "Home Assistant entity service call only"
    assert diagnostics["radio_multicast_verified"] is False
    assert diagnostics["radio_membership_verified"] is False
    assert diagnostics["acknowledgements_verified"] is False
    assert diagnostics["retry_policy_verified"] is False


@pytest.mark.asyncio
async def test_plain_activator_on_keeps_captured_table_with_group_transport(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """ZGM changes transport, not plain-On captured-table target semantics."""
    controller = make_controller(_config())
    service_recorder.register(hass, "light", "turn_on")
    _set_member_states(hass)
    _set_group_state(hass, reported_members=("light.one", "light.two"))

    assert (
        await controller.async_activate(
            reason="activator on",
            source_kind="activator",
            command_target={"state": "on"},
        )
        is True
    )

    assert [dict(call.data) for call in service_recorder.calls] == [
        {"entity_id": "light.room_group", "brightness_pct": 40}
    ]
    assert controller.status["group_transport"]["last_path"] == "group"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attribute", "value", "supported_mode"),
    [
        ("rgb_color", (10, 20, 30), "rgb"),
        ("color_temp_kelvin", 3200, "color_temp"),
        ("hs_color", (210.0, 70.0), "hs"),
        ("xy_color", (0.25, 0.4), "xy"),
    ],
)
async def test_activator_color_families_use_confirmed_capable_group(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
    attribute: str,
    value: Any,
    supported_mode: str,
) -> None:
    """Color and Kelvin commands select the matching group capability."""
    controller = make_controller(_config())
    service_recorder.register(hass, "light", "turn_on")
    _set_member_states(
        hass,
        one_modes=(supported_mode,),
        two_modes=(supported_mode,),
    )
    _set_group_state(
        hass,
        reported_members=("light.one", "light.two"),
        supported_color_modes=(supported_mode,),
    )

    assert (
        await controller.async_activate(
            reason=f"activator {attribute}",
            source_kind="activator",
            command_target={"state": "on", attribute: value},
        )
        is True
    )

    assert [dict(call.data) for call in service_recorder.calls] == [
        {"entity_id": "light.room_group", attribute: value}
    ]
    assert controller.status["group_transport"]["last_path"] == "group"


@pytest.mark.asyncio
async def test_activator_group_on_sends_plain_on_without_zgm(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """The separate Group On option changes targets even without ZGM."""
    controller = make_controller(
        _config(
            group_entity=None,
            declared_members=(),
            behavior={"activator_group_on": True},
        )
    )
    service_recorder.register(hass, "light", "turn_on")
    _set_member_states(hass)

    assert (
        await controller.async_activate(
            reason="plain group on",
            source_kind="activator",
            command_target={"state": "on"},
        )
        is True
    )

    assert [dict(call.data) for call in service_recorder.calls] == [
        {"entity_id": "light.one"},
        {"entity_id": "light.two"},
    ]


@pytest.mark.asyncio
async def test_activator_off_uses_hybrid_path_only_for_off_participants(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Confirmed grouped Off members and nonmembers use separate safe paths."""
    controller = make_controller(_config(declared_members=("light.one",)))
    controller.flags.activated = True
    service_recorder.register(hass, "light", "turn_off")
    hass.states.async_set("light.one", "on")
    hass.states.async_set("light.two", "on")
    _set_group_state(hass, reported_members=("light.one",))

    assert (
        await controller.async_turn_off(reason="activator off", source_kind="activator")
        is True
    )

    assert [dict(call.data) for call in service_recorder.calls] == [
        {"entity_id": "light.room_group"},
        {"entity_id": "light.two"},
    ]
    assert controller.status["group_transport"]["last_path"] == "hybrid"


@pytest.mark.asyncio
async def test_group_member_excluded_from_off_forces_safe_member_fallback(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """A group command never reaches a member whose Off row is disabled."""
    controller = make_controller(
        _config(row_overrides={"light.two": {"turn_off": False}})
    )
    controller.flags.activated = True
    service_recorder.register(hass, "light", "turn_off")
    hass.states.async_set("light.one", "on")
    hass.states.async_set("light.two", "on")
    _set_group_state(hass, reported_members=("light.one", "light.two"))

    assert (
        await controller.async_turn_off(reason="activator off", source_kind="activator")
        is True
    )

    assert [call.data["entity_id"] for call in service_recorder.calls] == ["light.one"]
    reason = controller.status["group_transport"]["last_fallback_reason"]
    assert "Off-excluded" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("declared", "reported", "reason_fragment"),
    [
        (
            (),
            ("light.one", "light.two", "light.extra"),
            "non-controlled entities",
        ),
        (
            ("light.one", "light.two"),
            ("light.one",),
            "do not match",
        ),
        ((), None, "membership is not exposed"),
    ],
)
async def test_extra_missing_or_unknown_membership_never_uses_group(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
    declared: tuple[str, ...],
    reported: tuple[str, ...] | None,
    reason_fragment: str,
) -> None:
    """Unknown or conflicting group membership fails closed to members."""
    controller = make_controller(_config(declared_members=declared))
    service_recorder.register(hass, "light", "turn_on")
    _set_member_states(hass)
    _set_group_state(hass, reported_members=reported)

    assert (
        await controller.async_activate(
            reason="unsafe membership",
            source_kind="activator",
            command_target={"state": "on", "brightness_pct": 25},
        )
        is True
    )

    assert [call.data["entity_id"] for call in service_recorder.calls] == [
        "light.one",
        "light.two",
    ]
    diagnostics = controller.status["group_transport"]
    assert diagnostics["last_path"] == "members"
    assert reason_fragment in diagnostics["last_fallback_reason"]


@pytest.mark.asyncio
async def test_user_declared_members_enable_hybrid_when_group_exposes_none(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Explicit declarations are usable but diagnosed as user-declared only."""
    controller = make_controller(_config(declared_members=("light.one",)))
    service_recorder.register(hass, "light", "turn_on")
    _set_member_states(hass)
    _set_group_state(hass, reported_members=None)

    assert (
        await controller.async_activate(
            reason="declared membership",
            source_kind="activator",
            command_target={"state": "on", "brightness_pct": 25},
        )
        is True
    )

    diagnostics = controller.status["group_transport"]
    assert diagnostics["last_path"] == "hybrid"
    assert diagnostics["last_membership_basis"] == "user_declared_entity_ids"
    assert diagnostics["radio_membership_verified"] is False


@pytest.mark.asyncio
async def test_target_or_group_capability_difference_forces_member_fallback(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Post-coercion differences and unsupported group attributes fail closed."""
    controller = make_controller(
        _config(row_overrides={"light.two": {"control_as": "switch"}})
    )
    service_recorder.register(hass, "light", "turn_on")
    _set_member_states(hass, two_modes=("onoff",))
    _set_group_state(
        hass,
        reported_members=("light.one", "light.two"),
        supported_color_modes=("onoff",),
    )

    assert (
        await controller.async_activate(
            reason="coercion",
            source_kind="activator",
            command_target={"state": "on", "brightness_pct": 25},
        )
        is True
    )

    assert [call.data["entity_id"] for call in service_recorder.calls] == [
        "light.one",
        "light.two",
    ]
    reason = controller.status["group_transport"]["last_fallback_reason"]
    assert "targets or control-as coercions" in reason


@pytest.mark.asyncio
async def test_unsupported_group_capability_forces_member_fallback(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """A homogeneous attribute is grouped only when the entity reports support."""
    controller = make_controller(_config())
    service_recorder.register(hass, "light", "turn_on")
    _set_member_states(hass)
    _set_group_state(
        hass,
        reported_members=("light.one", "light.two"),
        supported_color_modes=("onoff",),
    )

    assert (
        await controller.async_activate(
            reason="unsupported level",
            source_kind="activator",
            command_target={"state": "on", "brightness_pct": 25},
        )
        is True
    )

    assert [call.data["entity_id"] for call in service_recorder.calls] == [
        "light.one",
        "light.two",
    ]
    reason = controller.status["group_transport"]["last_fallback_reason"]
    assert "does not report brightness support" in reason


@pytest.mark.asyncio
async def test_activator_transition_forces_member_commands(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    service_recorder: ServiceRecorder,
) -> None:
    """Transition semantics are not collapsed into one group-entity call."""
    controller = make_controller(_config())
    service_recorder.register(hass, "light", "turn_on")
    _set_member_states(hass)
    _set_group_state(hass, reported_members=("light.one", "light.two"))

    assert (
        await controller.async_activate(
            reason="activator fade",
            source_kind="activator",
            command_target={"state": "on", "brightness_pct": 25},
            transition=2,
        )
        is True
    )

    assert [call.data["entity_id"] for call in service_recorder.calls] == [
        "light.one",
        "light.two",
    ]
    assert all(call.data["transition"] == 2 for call in service_recorder.calls)
    assert (
        "transitions require member commands"
        in controller.status["group_transport"]["last_fallback_reason"]
    )

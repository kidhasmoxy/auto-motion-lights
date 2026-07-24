"""Singleton root lifecycle and room entity ownership tests."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

import custom_components.room_lighting.manager as manager_module
from custom_components.room_lighting import (
    async_setup_entry,
    async_unload_entry,
    button,
    cover,
    light,
    sensor,
    switch,
)
from custom_components.room_lighting.const import DOMAIN
from custom_components.room_lighting.controller import RoomLightingController
from custom_components.room_lighting.manager import (
    RoomLightingManager,
    RoomRuntime,
    room_config_from_subentry,
    room_id_for_subentry,
)
from custom_components.room_lighting.model import normalize_config

from .config_entry_helpers import install_config_entries, make_root_entry


def _room(name: str, entity_id: str) -> dict[str, Any]:
    return normalize_config(
        {
            "name": name,
            "controlled_entities": [entity_id],
            "behavior": {
                "create_activator": True,
                "create_capture_device": True,
                "activator_type": "full",
            },
        }
    )


class _LifecycleController:
    """Controller double for testing root setup ownership boundaries."""

    starts: ClassVar[list[str]] = []
    stops: ClassVar[list[str]] = []

    def __init__(
        self,
        _hass: HomeAssistant,
        _entry: Any,
        config: Mapping[str, Any],
        *,
        room_id: str,
        **_kwargs: Any,
    ) -> None:
        self.room_id = room_id
        self.config = dict(config)
        self.name = str(config["name"])
        self.status = {"room_id": room_id}

    async def async_start(self) -> None:
        self.__class__.starts.append(self.room_id)

    async def async_stop(self) -> None:
        self.__class__.stops.append(self.room_id)


def _entity_collector(
    additions: list[tuple[list[Any], str | None]],
) -> Any:
    """Build a platform callback bound to one collection."""

    def add_entities(
        entities: list[Any], *, config_subentry_id: str | None = None
    ) -> None:
        additions.append((entities, config_subentry_id))

    return add_entities


@pytest.mark.asyncio
async def test_root_setup_creates_one_manager_and_subentry_owned_room_devices(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = make_root_entry(
        [
            ("sub-kitchen", "stable-kitchen", _room("Kitchen", "light.kitchen")),
            ("sub-office", "stable-office", _room("Office", "light.office")),
        ]
    )
    config_entries = await install_config_entries(hass, [root])
    _LifecycleController.starts = []
    _LifecycleController.stops = []
    monkeypatch.setattr(manager_module, "RoomLightingController", _LifecycleController)
    forward = AsyncMock()
    unload = AsyncMock(return_value=True)
    monkeypatch.setattr(config_entries, "async_forward_entry_setups", forward)
    monkeypatch.setattr(config_entries, "async_unload_platforms", unload)

    assert await async_setup_entry(hass, root) is True

    assert isinstance(root.runtime_data, RoomLightingManager)
    assert list(root.runtime_data.rooms) == ["stable-kitchen", "stable-office"]
    assert _LifecycleController.starts == ["stable-kitchen", "stable-office"]
    forward.assert_awaited_once()
    devices = {
        next(iter(device.identifiers))[1]: device
        for device in dr.async_get(hass).devices.values()
        if any(identifier[0] == DOMAIN for identifier in device.identifiers)
    }
    assert set(devices) == {"stable-kitchen", "stable-office"}
    assert devices["stable-kitchen"].config_entries == {root.entry_id}
    assert devices["stable-kitchen"].config_entries_subentries[root.entry_id] == {
        "sub-kitchen"
    }
    assert devices["stable-office"].config_entries_subentries[root.entry_id] == {
        "sub-office"
    }

    assert await async_unload_entry(hass, root) is True
    assert _LifecycleController.stops == ["stable-office", "stable-kitchen"]
    assert root.runtime_data.rooms == {}


@pytest.mark.asyncio
async def test_every_platform_adds_entities_with_correct_room_subentry(
    hass: HomeAssistant,
) -> None:
    room_configs = [
        ("sub-a", "stable-a", _room("A", "light.a")),
        ("sub-b", "stable-b", _room("B", "switch.b")),
    ]
    root = make_root_entry(room_configs)
    manager = RoomLightingManager(hass, root)
    for subentry in root.subentries.values():
        room_id = room_id_for_subentry(subentry)
        controller = RoomLightingController(
            hass,
            root,
            room_config_from_subentry(subentry),
            room_id=room_id,
            command_tracker=manager.command_origins,
            command_coordinator=manager.shared_devices,
        )
        manager.rooms[room_id] = RoomRuntime(root, subentry, room_id, controller)
    root.runtime_data = manager

    for platform in (switch, button, light, cover, sensor):
        additions: list[tuple[list[Any], str | None]] = []
        await platform.async_setup_entry(hass, root, _entity_collector(additions))

        assert [subentry_id for _entities, subentry_id in additions] == [
            "sub-a",
            "sub-b",
        ]
        for entities, subentry_id in additions:
            expected_room_id = "stable-a" if subentry_id == "sub-a" else "stable-b"
            assert entities
            for entity in entities:
                assert entity.unique_id.startswith(f"{expected_room_id}_")
                identifiers = entity.device_info.get("identifiers", set())
                via_device = entity.device_info.get("via_device")
                assert (DOMAIN, expected_room_id) in identifiers or (
                    DOMAIN,
                    f"{expected_room_id}_activator",
                ) in identifiers
                if via_device is not None:
                    assert via_device == (DOMAIN, expected_room_id)

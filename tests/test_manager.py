"""Central Room Lighting manager and shared-device coordination tests."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any, ClassVar

import pytest
from homeassistant.core import HomeAssistant

import custom_components.room_lighting.manager as manager_module
from custom_components.room_lighting.manager import (
    RoomLightingManager,
    SharedDeviceCoordinator,
    consume_handled_entry_update,
    mark_entry_update_handled,
    room_config_from_subentry,
)
from custom_components.room_lighting.model import normalize_config

from .config_entry_helpers import install_config_entries, make_root_entry


def _room(name: str, entities: list[str] | None = None) -> dict[str, Any]:
    return normalize_config(
        {
            "name": name,
            "controlled_entities": entities or [],
        }
    )


class _FakeController:
    """Small controller double that exposes manager wiring and lifecycle."""

    instances: ClassVar[list[_FakeController]] = []
    events: ClassVar[list[str]] = []
    fail_room_id: str | None = None

    def __init__(
        self,
        hass: HomeAssistant,
        entry: Any,
        config: Mapping[str, Any],
        *,
        room_id: str,
        command_tracker: Any,
        command_coordinator: Any,
        config_updated: Any,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.config = dict(config)
        self.room_id = room_id
        self.name = str(config["name"])
        self.status = {"room_id": room_id}
        self.command_tracker = command_tracker
        self.command_coordinator = command_coordinator
        self.config_updated = config_updated
        self.__class__.instances.append(self)

    async def async_start(self) -> None:
        self.__class__.events.append(f"start:{self.room_id}")
        if self.room_id == self.__class__.fail_room_id:
            raise RuntimeError("intentional start failure")

    async def async_stop(self) -> None:
        self.__class__.events.append(f"stop:{self.room_id}")


@pytest.fixture
def fake_controllers(monkeypatch: pytest.MonkeyPatch) -> type[_FakeController]:
    """Replace room controllers while retaining real manager logic."""
    _FakeController.instances = []
    _FakeController.events = []
    _FakeController.fail_room_id = None
    monkeypatch.setattr(manager_module, "RoomLightingController", _FakeController)
    return _FakeController


@pytest.mark.asyncio
async def test_manager_owns_all_rooms_shared_provenance_and_lifecycle(
    hass: HomeAssistant,
    fake_controllers: type[_FakeController],
) -> None:
    root = make_root_entry(
        [
            ("sub-a", "legacy-a", _room("Same title", ["light.shared"])),
            ("sub-b", "legacy-b", _room("Same title", ["light.shared"])),
        ]
    )
    manager = RoomLightingManager(hass, root)

    await manager.async_start()

    assert list(manager.rooms) == ["legacy-a", "legacy-b"]
    assert manager.room_for_id("sub-b").room_id == "legacy-b"
    assert all(
        controller.command_tracker is manager.command_origins
        for controller in fake_controllers.instances
    )
    assert all(
        controller.command_coordinator is manager.shared_devices
        for controller in fake_controllers.instances
    )
    assert manager.shared_entity_owners() == {"light.shared": ["legacy-a", "legacy-b"]}

    await manager.async_stop()

    assert fake_controllers.events[-2:] == ["stop:legacy-b", "stop:legacy-a"]
    assert manager.rooms == {}


@pytest.mark.asyncio
async def test_manager_unwinds_started_controllers_on_partial_failure(
    hass: HomeAssistant,
    fake_controllers: type[_FakeController],
) -> None:
    root = make_root_entry(
        [
            ("sub-a", "room-a", _room("A")),
            ("sub-b", "room-b", _room("B")),
        ]
    )
    fake_controllers.fail_room_id = "room-b"
    manager = RoomLightingManager(hass, root)

    with pytest.raises(RuntimeError, match="intentional start failure"):
        await manager.async_start()

    assert fake_controllers.events == [
        "start:room-a",
        "start:room-b",
        "stop:room-a",
    ]
    assert manager.rooms == {}


@pytest.mark.asyncio
async def test_manager_rejects_duplicate_stable_room_ids_before_duplicate_runtime(
    hass: HomeAssistant,
    fake_controllers: type[_FakeController],
) -> None:
    root = make_root_entry(
        [
            ("sub-a", "duplicate", _room("A")),
            ("sub-b", "duplicate", _room("B")),
        ]
    )
    manager = RoomLightingManager(hass, root)

    with pytest.raises(ValueError, match="Duplicate stable"):
        await manager.async_start()

    assert fake_controllers.events == ["start:duplicate", "stop:duplicate"]
    assert manager.rooms == {}


@pytest.mark.asyncio
async def test_manager_capture_persists_only_the_room_subentry(
    hass: HomeAssistant,
    fake_controllers: type[_FakeController],
) -> None:
    root = make_root_entry([("sub-a", "room-a", _room("Before"))])
    await install_config_entries(hass, [root])
    manager = RoomLightingManager(hass, root)
    await manager.async_start()
    updated = _room("After", ["light.new"])

    await manager.async_persist_controller_config("room-a", updated)

    subentry = root.subentries["sub-a"]
    assert subentry.title == "After"
    assert room_config_from_subentry(subentry) == updated
    assert consume_handled_entry_update(hass, root) is True
    await manager.async_stop()


def test_manager_owned_rapid_updates_are_consumed_one_for_one(
    hass: HomeAssistant,
) -> None:
    """Listeners scheduled by rapid writes must not collapse by entry state."""
    root = make_root_entry([])

    mark_entry_update_handled(hass, root)
    mark_entry_update_handled(hass, root)

    assert consume_handled_entry_update(hass, root) is True
    assert consume_handled_entry_update(hass, root) is True
    assert consume_handled_entry_update(hass, root) is False


@pytest.mark.asyncio
async def test_shared_commands_are_globally_request_ordered_and_report_conflicts() -> (
    None
):
    coordinator = SharedDeviceCoordinator()
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    events: list[str] = []

    async def first() -> None:
        async with coordinator.serialize(
            room_id="room-a",
            targets={"light.shared": {"state": "on", "brightness_pct": 20}},
            operation="activate",
        ) as sequence:
            events.append(f"a:{sequence}")
            first_entered.set()
            await release_first.wait()

    async def second() -> None:
        async with coordinator.serialize(
            room_id="room-b",
            targets={"light.shared": {"state": "off"}},
            operation="turn_off",
        ) as sequence:
            events.append(f"b:{sequence}")

    first_task = asyncio.create_task(first())
    await first_entered.wait()
    second_task = asyncio.create_task(second())
    await asyncio.sleep(0)
    assert events == ["a:1"]
    release_first.set()
    await asyncio.gather(first_task, second_task)

    assert events == ["a:1", "b:2"]
    diagnostics = coordinator.diagnostics()
    latest = diagnostics["latest_commands"]["light.shared"]
    assert latest["room_id"] == "room-b"
    assert latest["sequence"] == 2
    assert diagnostics["hidden_priorities"] is False
    assert diagnostics["conflicts"][0]["resolution"] == (
        "serialized_latest_command_wins"
    )


@pytest.mark.asyncio
async def test_failed_shared_command_does_not_replace_latest_successful_decision() -> (
    None
):
    coordinator = SharedDeviceCoordinator()
    async with coordinator.serialize(
        room_id="room-a",
        targets={"switch.shared": {"state": "on"}},
        operation="activate",
    ):
        pass

    with pytest.raises(RuntimeError, match="service failed"):
        async with coordinator.serialize(
            room_id="room-b",
            targets={"switch.shared": {"state": "off"}},
            operation="turn_off",
        ):
            raise RuntimeError("service failed")

    diagnostics = coordinator.diagnostics()
    assert diagnostics["latest_commands"]["switch.shared"]["room_id"] == "room-a"
    assert diagnostics["conflicts"] == []
    assert diagnostics["failures"] == [
        {
            "sequence": 2,
            "room_id": "room-b",
            "entity_ids": ["switch.shared"],
            "operation": "turn_off",
            "issued_at": diagnostics["failures"][0]["issued_at"],
            "error": "RuntimeError",
        }
    ]

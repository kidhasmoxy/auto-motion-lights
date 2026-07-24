"""Root runtime manager for the Room Lighting application."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant

from .const import DOMAIN, SUBENTRY_TYPE_ROOM
from .controller import (
    RoomLightingController,
    _SharedCommandOriginTracker,
)
from .model import normalize_config

ROOM_ID_KEY = "room_id"
ROOM_SCHEMA_VERSION_KEY = "room_schema_version"
ROOM_SCHEMA_VERSION = 1
_HANDLED_UPDATES_KEY = "handled_entry_updates"
_MAX_CONFLICTS = 100


def room_id_for_subentry(subentry: ConfigSubentry) -> str:
    """Return the stable room identifier stored by a room subentry."""
    value = subentry.data.get(ROOM_ID_KEY)
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(subentry.unique_id, str) and subentry.unique_id.strip():
        return subentry.unique_id.strip()
    return subentry.subentry_id


def room_config_from_subentry(subentry: ConfigSubentry) -> dict[str, Any]:
    """Return only controller configuration from a room subentry."""
    raw = {
        key: deepcopy(value)
        for key, value in subentry.data.items()
        if key not in {ROOM_ID_KEY, ROOM_SCHEMA_VERSION_KEY}
    }
    return normalize_config(raw)


def room_subentry_data(room_id: str, config: Mapping[str, Any]) -> dict[str, Any]:
    """Build the canonical, flat room-subentry storage representation."""
    return {
        ROOM_ID_KEY: room_id,
        ROOM_SCHEMA_VERSION_KEY: ROOM_SCHEMA_VERSION,
        **normalize_config(config),
    }


def mark_entry_update_handled(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Account for one manager-owned update-listener notification.

    Config-entry listeners receive the mutable current entry rather than the
    particular revision that scheduled them.  A counter is therefore required:
    rapid subentry writes can schedule several listeners that all observe the
    same final entry state.
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    handled = domain_data.setdefault(_HANDLED_UPDATES_KEY, {})
    handled[entry.entry_id] = handled.get(entry.entry_id, 0) + 1


def consume_handled_entry_update(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Consume one manager-owned root update-listener notification."""
    handled = hass.data.setdefault(DOMAIN, {}).setdefault(_HANDLED_UPDATES_KEY, {})
    remaining = handled.get(entry.entry_id, 0)
    if remaining <= 0:
        return False
    if remaining == 1:
        handled.pop(entry.entry_id, None)
    else:
        handled[entry.entry_id] = remaining - 1
    return True


@dataclass(slots=True)
class SharedCommandRecord:
    """One serialized command issued by a room."""

    sequence: int
    room_id: str
    entity_id: str
    operation: str
    target: dict[str, Any]
    issued_at: str
    completed_at: str

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-safe diagnostic record."""
        return {
            "sequence": self.sequence,
            "room_id": self.room_id,
            "entity_id": self.entity_id,
            "operation": self.operation,
            "target": deepcopy(self.target),
            "issued_at": self.issued_at,
            "completed_at": self.completed_at,
        }


class SharedDeviceCoordinator:
    """Serialize shared-device commands and retain deterministic diagnostics."""

    def __init__(self) -> None:
        """Initialize empty command state."""
        self._sequence = 0
        # A single fair asyncio lock gives commands one deterministic request
        # order even when two overlapping multi-entity target sets have
        # different first entity IDs. Room Lighting commands are intentionally
        # low volume, so correctness is worth serializing non-overlapping
        # commands too.
        self._command_lock = asyncio.Lock()
        self._latest: dict[str, SharedCommandRecord] = {}
        self._conflicts: deque[dict[str, Any]] = deque(maxlen=_MAX_CONFLICTS)
        self._failures: deque[dict[str, Any]] = deque(maxlen=_MAX_CONFLICTS)

    @asynccontextmanager
    async def serialize(
        self,
        *,
        room_id: str,
        targets: Mapping[str, Mapping[str, Any]],
        operation: str,
    ) -> AsyncIterator[int]:
        """Serialize a command against every affected physical entity.

        One fair application-wide lock prevents overlapping multi-entity
        commands from deadlocking or overtaking one another. Commands run in
        request order and the last successful completed command is the latest
        decision. No room has a hidden priority.
        """
        entity_targets = {
            entity_id: deepcopy(dict(targets[entity_id]))
            for entity_id in sorted(set(targets))
        }
        self._sequence += 1
        sequence = self._sequence
        issued_at = datetime.now(UTC).isoformat()
        await self._command_lock.acquire()
        try:
            try:
                yield sequence
            except BaseException as err:
                self._failures.append(
                    {
                        "sequence": sequence,
                        "room_id": room_id,
                        "entity_ids": list(entity_targets),
                        "operation": operation,
                        "issued_at": issued_at,
                        "error": type(err).__name__,
                    }
                )
                raise
            completed_at = datetime.now(UTC).isoformat()
            for entity_id, target in entity_targets.items():
                previous = self._latest.get(entity_id)
                record = SharedCommandRecord(
                    sequence=sequence,
                    room_id=room_id,
                    entity_id=entity_id,
                    operation=operation,
                    target=target,
                    issued_at=issued_at,
                    completed_at=completed_at,
                )
                if (
                    previous is not None
                    and previous.room_id != room_id
                    and (previous.operation != operation or previous.target != target)
                ):
                    self._conflicts.append(
                        {
                            "entity_id": entity_id,
                            "previous": previous.as_dict(),
                            "latest": record.as_dict(),
                            "resolution": "serialized_latest_command_wins",
                        }
                    )
                self._latest[entity_id] = record
        finally:
            self._command_lock.release()

    def diagnostics(self) -> dict[str, Any]:
        """Return bounded shared-device command diagnostics."""
        return {
            "policy": (
                "global serialized request order; latest successful completed "
                "command wins"
            ),
            "hidden_priorities": False,
            "latest_commands": {
                entity_id: record.as_dict()
                for entity_id, record in sorted(self._latest.items())
            },
            "conflicts": list(self._conflicts),
            "failures": list(self._failures),
        }


@dataclass(slots=True)
class RoomRuntime:
    """Runtime ownership metadata for one room subentry."""

    root_entry: ConfigEntry
    subentry: ConfigSubentry
    room_id: str
    controller: RoomLightingController

    @property
    def entry_id(self) -> str:
        """Compatibility identity used by existing entity constructors."""
        return self.room_id

    @property
    def subentry_id(self) -> str:
        """Return the Home Assistant config-subentry identifier."""
        return self.subentry.subentry_id


class RoomLightingManager:
    """Own all room controllers and shared Room Lighting infrastructure."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize a stopped root manager."""
        self.hass = hass
        self.entry = entry
        self.rooms: dict[str, RoomRuntime] = {}
        self._subentry_rooms: dict[str, str] = {}
        self.command_origins = _SharedCommandOriginTracker()
        self.shared_devices = SharedDeviceCoordinator()
        self._started = False

    @property
    def controllers(self) -> dict[str, RoomLightingController]:
        """Return the public room-id to controller mapping."""
        return {room_id: room.controller for room_id, room in self.rooms.items()}

    def room_for_id(self, room_id: str) -> RoomRuntime | None:
        """Return a room by stable room ID or config-subentry ID."""
        if room_id in self.rooms:
            return self.rooms[room_id]
        stable_id = self._subentry_rooms.get(room_id)
        return self.rooms.get(stable_id) if stable_id is not None else None

    async def async_start(self) -> None:
        """Create and start every room controller as one application."""
        if self._started:
            return
        started: list[RoomLightingController] = []
        try:
            for subentry in self.entry.get_subentries_of_type(SUBENTRY_TYPE_ROOM):
                room_id = room_id_for_subentry(subentry)
                if room_id in self.rooms:
                    raise ValueError(
                        f"Duplicate stable Room Lighting room ID: {room_id}"
                    )
                controller = RoomLightingController(
                    self.hass,
                    self.entry,
                    room_config_from_subentry(subentry),
                    room_id=room_id,
                    command_tracker=self.command_origins,
                    command_coordinator=self.shared_devices,
                    config_updated=self._config_updated_callback(room_id),
                )
                room = RoomRuntime(self.entry, subentry, room_id, controller)
                self.rooms[room_id] = room
                self._subentry_rooms[subentry.subentry_id] = room_id
                await controller.async_start()
                started.append(controller)
        except Exception:
            for controller in reversed(started):
                await controller.async_stop()
            self.rooms.clear()
            self._subentry_rooms.clear()
            raise
        self._started = True

    async def async_stop(self) -> None:
        """Stop all controllers and release integration-wide runtime state."""
        if not self._started and not self.rooms:
            return
        for room in reversed(tuple(self.rooms.values())):
            await room.controller.async_stop()
        self.rooms.clear()
        self._subentry_rooms.clear()
        self._started = False

    def _config_updated_callback(self, room_id: str):
        async def persist(config: Mapping[str, Any]) -> None:
            await self.async_persist_controller_config(room_id, config)

        return persist

    async def async_persist_controller_config(
        self, room_id: str, config: Mapping[str, Any]
    ) -> None:
        """Persist a controller-owned capture without restarting the room."""
        room = self.rooms[room_id]
        changed = self.hass.config_entries.async_update_subentry(
            self.entry,
            room.subentry,
            title=str(config.get("name") or room.subentry.title),
            data=room_subentry_data(room_id, config),
        )
        if changed:
            mark_entry_update_handled(self.hass, self.entry)

    def shared_entity_owners(self) -> dict[str, list[str]]:
        """Return only controlled entities configured by multiple rooms."""
        owners: dict[str, list[str]] = {}
        for room_id, room in self.rooms.items():
            for entity_id in room.controller.config["controlled_entities"]:
                owners.setdefault(entity_id, []).append(room_id)
        return {
            entity_id: room_ids
            for entity_id, room_ids in sorted(owners.items())
            if len(room_ids) > 1
        }

    def diagnostics(self, room_id: str | None = None) -> dict[str, Any]:
        """Return application or room-scoped diagnostics."""
        room = self.room_for_id(room_id) if room_id is not None else None
        return {
            "root_entry_id": self.entry.entry_id,
            "room_count": len(self.rooms),
            "shared_entity_owners": self.shared_entity_owners(),
            "shared_device_commands": self.shared_devices.diagnostics(),
            "room": (
                {
                    "room_id": room.room_id,
                    "subentry_id": room.subentry_id,
                    "status": deepcopy(room.controller.status),
                }
                if room is not None
                else None
            ),
        }

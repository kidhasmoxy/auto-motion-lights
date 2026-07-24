"""Diagnostics support for Room Lighting."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .manager import (
    RoomLightingManager,
    room_config_from_subentry,
    room_id_for_subentry,
)


async def async_get_config_entry_diagnostics(
    _hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return normalized configuration and JSON-safe runtime status."""
    runtime = getattr(entry, "runtime_data", None)
    manager_diagnostics: dict[str, Any] | None = None
    if isinstance(runtime, RoomLightingManager):
        manager_diagnostics = deepcopy(runtime.diagnostics())

    return {
        "config_entry": {
            "entry_id": entry.entry_id,
            "title": entry.title,
            "version": entry.version,
            "minor_version": entry.minor_version,
            "state": entry.state.value,
        },
        "global_settings": deepcopy(dict(entry.data.get("global_settings") or {})),
        "rooms": [
            {
                "room_id": room_id_for_subentry(subentry),
                "subentry_id": subentry.subentry_id,
                "title": subentry.title,
                "config": room_config_from_subentry(subentry),
            }
            for subentry in entry.subentries.values()
        ],
        "manager": manager_diagnostics,
    }

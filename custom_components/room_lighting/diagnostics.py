"""Diagnostics support for Room Lighting."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .controller import RoomLightingRuntime
from .model import normalize_config


async def async_get_config_entry_diagnostics(
    _hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return normalized configuration and JSON-safe runtime status."""
    raw_config = dict(entry.data)
    raw_config.update(dict(entry.options))

    runtime = getattr(entry, "runtime_data", None)
    controller_status: dict[str, Any] | None = None
    if isinstance(runtime, RoomLightingRuntime):
        controller_status = deepcopy(runtime.controller.status)

    return {
        "config_entry": {
            "entry_id": entry.entry_id,
            "title": entry.title,
            "version": entry.version,
            "minor_version": entry.minor_version,
            "state": entry.state.value,
        },
        "normalized_config": normalize_config(raw_config),
        "controller_status": controller_status,
    }

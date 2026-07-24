"""Real Home Assistant config-entry helpers for architecture tests."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any

from homeassistant import loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.room_lighting.const import (
    CONF_ENTRY_KIND,
    CONF_GLOBAL_SETTINGS,
    CONFIG_ENTRY_KIND_ROOT,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    ROOT_UNIQUE_ID,
    SUBENTRY_TYPE_ROOM,
)
from custom_components.room_lighting.manager import room_subentry_data


def make_legacy_entry(
    entry_id: str,
    config: Mapping[str, Any],
    *,
    title: str | None = None,
    data: Mapping[str, Any] | None = None,
) -> ConfigEntry:
    """Build a version-one room config entry without loading it."""
    return ConfigEntry(
        data=data or {},
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id=entry_id,
        minor_version=1,
        options=dict(config),
        source="user",
        subentries_data=None,
        title=title or str(config.get("name") or entry_id),
        unique_id=None,
        version=1,
    )


def make_root_entry(
    rooms: Iterable[tuple[str, str, Mapping[str, Any]]] = (),
    *,
    entry_id: str = "workspace-root",
    version: int = CONFIG_ENTRY_VERSION,
    marked_root: bool = True,
) -> ConfigEntry:
    """Build a root or partially migrated entry with real room subentries."""
    subentries = [
        {
            "subentry_id": subentry_id,
            "data": room_subentry_data(room_id, config),
            "subentry_type": SUBENTRY_TYPE_ROOM,
            "title": str(config["name"]),
            "unique_id": room_id,
        }
        for subentry_id, room_id, config in rooms
    ]
    data = (
        {
            CONF_ENTRY_KIND: CONFIG_ENTRY_KIND_ROOT,
            CONF_GLOBAL_SETTINGS: {},
        }
        if marked_root
        else {}
    )
    return ConfigEntry(
        data=data,
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        entry_id=entry_id,
        minor_version=CONFIG_ENTRY_MINOR_VERSION if marked_root else 1,
        options={},
        source="user",
        subentries_data=subentries,
        title="Room Lighting",
        unique_id=ROOT_UNIQUE_ID if marked_root else None,
        version=version,
    )


async def install_config_entries(
    hass: HomeAssistant, entries: Iterable[ConfigEntry]
) -> ConfigEntries:
    """Install real ConfigEntries storage without setting integrations up."""
    config_entries = ConfigEntries(hass, {})
    hass.config_entries = config_entries
    if loader.DATA_INTEGRATIONS not in hass.data:
        loader.async_setup(hass)
    await config_entries.async_initialize()
    if ar.DATA_REGISTRY not in hass.data:
        await ar.async_load(hass, load_empty=True)
    if dr.DATA_REGISTRY not in hass.data:
        dr.async_setup(hass)
        await dr.async_load(hass, load_empty=True)
    if er.DATA_REGISTRY not in hass.data:
        await er.async_load(hass, load_empty=True)
    for entry in entries:
        config_entries._entries[entry.entry_id] = entry
    return config_entries

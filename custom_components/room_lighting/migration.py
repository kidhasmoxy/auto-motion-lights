"""Idempotent legacy config-entry consolidation for Room Lighting."""

from __future__ import annotations

import logging
from copy import deepcopy
from types import MappingProxyType
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from .const import (
    CONF_ENTRY_KIND,
    CONF_GLOBAL_SETTINGS,
    CONFIG_ENTRY_KIND_ROOT,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    MIGRATION_STORAGE_KEY,
    MIGRATION_STORAGE_VERSION,
    NAME,
    ROOM_STORAGE_KEY_PREFIX,
    ROOT_UNIQUE_ID,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
    SUBENTRY_TYPE_ROOM,
)
from .manager import (
    room_config_from_subentry,
    room_id_for_subentry,
    room_subentry_data,
)
from .model import normalize_config

_LOGGER = logging.getLogger(__name__)


class MigrationError(HomeAssistantError):
    """Raised when legacy entries cannot be consolidated without guessing."""


def is_root_entry(entry: ConfigEntry) -> bool:
    """Return whether an entry represents the singleton application root."""
    return (
        entry.data.get(CONF_ENTRY_KIND) == CONFIG_ENTRY_KIND_ROOT
        or getattr(entry, "version", 1) >= CONFIG_ENTRY_VERSION
        or bool(
            entry.get_subentries_of_type(SUBENTRY_TYPE_ROOM)
            if hasattr(entry, "get_subentries_of_type")
            else []
        )
    )


def root_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """Return the singleton root, rejecting conflicting roots."""
    roots = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if is_root_entry(entry)
    ]
    if len(roots) > 1:
        raise MigrationError(
            "Multiple Room Lighting workspace roots exist; migration cannot choose one"
        )
    return roots[0] if roots else None


def _legacy_config(entry: ConfigEntry) -> dict[str, Any]:
    """Read one old data-plus-options room without dropping values."""
    raw = dict(entry.data)
    raw.update(dict(entry.options))
    raw_name = raw.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise MigrationError(f"Legacy room {entry.entry_id} has no valid room name")
    raw_controlled = raw.get("controlled_entities", [])
    if not isinstance(raw_controlled, list) or not all(
        isinstance(entity_id, str) and valid_entity_id(entity_id)
        for entity_id in raw_controlled
    ):
        raise MigrationError(
            f"Legacy room {entry.entry_id} has corrupt controlled-entity data"
        )
    raw_profiles = raw.get("profiles", {})
    if not isinstance(raw_profiles, dict):
        raise MigrationError(f"Legacy room {entry.entry_id} has corrupt profiles")
    config = normalize_config(raw)
    controlled = config.get("controlled_entities")
    if not isinstance(controlled, list):
        raise MigrationError(
            f"Legacy room {entry.entry_id} has corrupt controlled-entity data"
        )
    if not isinstance(config.get("profiles"), dict):
        raise MigrationError(f"Legacy room {entry.entry_id} has corrupt profiles")
    return config


def _migration_plan(
    entries: list[ConfigEntry], selected_root: ConfigEntry
) -> list[tuple[ConfigEntry, str, dict[str, Any]]]:
    """Validate the complete migration before performing any writes."""
    existing: dict[str, ConfigSubentry] = {}
    for subentry in selected_root.get_subentries_of_type(SUBENTRY_TYPE_ROOM):
        room_id = room_id_for_subentry(subentry)
        if room_id in existing:
            raise MigrationError(f"Duplicate migrated room ID {room_id}")
        existing[room_id] = subentry

    plan: list[tuple[ConfigEntry, str, dict[str, Any]]] = []
    for entry in entries:
        if (
            entry is selected_root
            and entry.data.get(CONF_ENTRY_KIND) == CONFIG_ENTRY_KIND_ROOT
        ):
            continue
        # A partially migrated root still contains its original legacy room
        # until the root marker is committed. Preserve that room exactly once.
        if entry is not selected_root and is_root_entry(entry):
            continue
        room_id = entry.entry_id
        config = _legacy_config(entry)
        if current := existing.get(room_id):
            if room_config_from_subentry(current) != config:
                raise MigrationError(
                    f"Room {room_id} conflicts with a partially migrated subentry"
                )
        plan.append((entry, room_id, config))
    return plan


async def _copy_runtime_snapshot(hass: HomeAssistant, room_id: str) -> bool:
    """Copy and verify a legacy snapshot under the stable room-key namespace."""
    legacy = Store[dict[str, Any]](
        hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}.{room_id}"
    )
    target = Store[dict[str, Any]](
        hass, STORAGE_VERSION, f"{ROOM_STORAGE_KEY_PREFIX}.{room_id}"
    )
    old_payload = await legacy.async_load()
    if old_payload is None:
        return False
    new_payload = await target.async_load()
    if new_payload is not None and new_payload != old_payload:
        raise MigrationError(
            f"Room {room_id} has conflicting legacy and migrated runtime snapshots"
        )
    if new_payload is None:
        await target.async_save(deepcopy(old_payload))
    if await target.async_load() != old_payload:
        raise MigrationError(f"Room {room_id} runtime snapshot verification failed")
    return True


async def _remove_verified_legacy_snapshots(
    hass: HomeAssistant,
    root: ConfigEntry,
    room_ids: list[str],
) -> None:
    """Remove old keys only when every payload has a verified room-key copy."""
    valid_room_ids = {
        room_id_for_subentry(subentry)
        for subentry in root.get_subentries_of_type(SUBENTRY_TYPE_ROOM)
    }
    for room_id in room_ids:
        if room_id not in valid_room_ids:
            raise MigrationError(f"Migration journal references unknown room {room_id}")
        legacy = Store[dict[str, Any]](
            hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}.{room_id}"
        )
        old_payload = await legacy.async_load()
        if old_payload is None:
            continue
        target = Store[dict[str, Any]](
            hass, STORAGE_VERSION, f"{ROOM_STORAGE_KEY_PREFIX}.{room_id}"
        )
        if await target.async_load() != old_payload:
            raise MigrationError(
                f"Room {room_id} runtime snapshot is not verified for cleanup"
            )
        await legacy.async_remove()


def _migrate_registry_ownership(
    hass: HomeAssistant,
    *,
    legacy_entry: ConfigEntry,
    root: ConfigEntry,
    subentry: ConfigSubentry,
) -> None:
    """Move entity/device ownership without changing their stable identities."""
    entity_registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(
        entity_registry, legacy_entry.entry_id
    ):
        entity_registry.async_update_entity(
            entity.entity_id,
            config_entry_id=root.entry_id,
            config_subentry_id=subentry.subentry_id,
        )

    device_registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(
        device_registry, legacy_entry.entry_id
    ):
        # Add and remove associations in separate calls. Home Assistant 2026.6
        # evaluates removal against the pre-update mapping, so combining these
        # operations can retain the new root in ``config_entries`` while
        # accidentally discarding its ``config_entries_subentries`` mapping.
        device_registry.async_update_device(
            device.id,
            add_config_entry_id=root.entry_id,
            add_config_subentry_id=subentry.subentry_id,
        )
        if legacy_entry.entry_id != root.entry_id:
            device_registry.async_update_device(
                device.id,
                remove_config_entry_id=legacy_entry.entry_id,
            )
        else:
            # The selected legacy entry becomes the root itself. Remove only
            # its old unscoped (None) association after adding the room scope.
            device_registry.async_update_device(
                device.id,
                remove_config_entry_id=root.entry_id,
                remove_config_subentry_id=None,
            )


async def async_migrate_legacy_entries(hass: HomeAssistant) -> ConfigEntry | None:
    """Consolidate every legacy room entry into one root and room subentries.

    This runs from integration setup before any room controller is started.
    Every phase is idempotent; an interrupted run resumes by matching stable
    room IDs and verified snapshot copies.
    """
    entries = list(hass.config_entries.async_entries(DOMAIN))
    if not entries:
        return None

    migration_store = Store[dict[str, Any]](
        hass, MIGRATION_STORAGE_VERSION, MIGRATION_STORAGE_KEY
    )
    journal = await migration_store.async_load() or {}
    selected_root = root_entry(hass)
    if selected_root is None:
        journal_root_id = journal.get("root_entry_id")
        selected_root = next(
            (entry for entry in entries if entry.entry_id == journal_root_id),
            None,
        )
    if selected_root is None:
        selected_root = min(
            entries,
            key=lambda entry: (
                str(getattr(entry, "created_at", "")),
                entry.entry_id,
            ),
        )

    plan = _migration_plan(entries, selected_root)
    if not plan and selected_root.data.get(CONF_ENTRY_KIND) == CONFIG_ENTRY_KIND_ROOT:
        # A stop after legacy entries were removed but before old snapshot and
        # journal cleanup leaves no migration plan. Finish that verified final
        # phase instead of returning with obsolete state indefinitely.
        if journal.get("root_entry_id") == selected_root.entry_id and journal.get(
            "phase"
        ) in {"validated", "rooms_verified"}:
            journal_room_ids = [
                room_id
                for room_id in journal.get("room_ids", [])
                if isinstance(room_id, str)
            ]
            await _remove_verified_legacy_snapshots(
                hass, selected_root, journal_room_ids
            )
            await migration_store.async_remove()
        return selected_root

    await migration_store.async_save(
        {
            "version": 1,
            "phase": "validated",
            "root_entry_id": selected_root.entry_id,
            "room_ids": [room_id for _entry, room_id, _config in plan],
        }
    )

    by_room_id = {
        room_id_for_subentry(subentry): subentry
        for subentry in selected_root.get_subentries_of_type(SUBENTRY_TYPE_ROOM)
    }
    copied_snapshots = {
        room_id
        for room_id in journal.get("copied_snapshots", [])
        if isinstance(room_id, str)
    }
    for legacy_entry, room_id, config in plan:
        subentry = by_room_id.get(room_id)
        if subentry is None:
            subentry = ConfigSubentry(
                data=MappingProxyType(room_subentry_data(room_id, config)),
                subentry_type=SUBENTRY_TYPE_ROOM,
                title=config["name"],
                unique_id=room_id,
            )
            hass.config_entries.async_add_subentry(selected_root, subentry)
            by_room_id[room_id] = subentry
        if await _copy_runtime_snapshot(hass, room_id):
            copied_snapshots.add(room_id)
        _migrate_registry_ownership(
            hass,
            legacy_entry=legacy_entry,
            root=selected_root,
            subentry=subentry,
        )

    await migration_store.async_save(
        {
            "version": 1,
            "phase": "rooms_verified",
            "root_entry_id": selected_root.entry_id,
            "room_ids": list(by_room_id),
            "copied_snapshots": sorted(copied_snapshots),
        }
    )

    root_data = {
        CONF_ENTRY_KIND: CONFIG_ENTRY_KIND_ROOT,
        CONF_GLOBAL_SETTINGS: {},
        "migration": {
            "from_legacy_entries": True,
            "room_count": len(by_room_id),
            "snapshot_count": len(copied_snapshots),
            "one_way": True,
        },
    }
    hass.config_entries.async_update_entry(
        selected_root,
        title=NAME,
        data=root_data,
        options={},
        unique_id=ROOT_UNIQUE_ID,
        version=CONFIG_ENTRY_VERSION,
        minor_version=CONFIG_ENTRY_MINOR_VERSION,
    )

    for legacy_entry, _room_id, _config in plan:
        if legacy_entry.entry_id == selected_root.entry_id:
            continue
        await hass.config_entries.async_remove(legacy_entry.entry_id)

    # Obsolete snapshot keys are removed only after subentries, registry
    # ownership, and target snapshots have all been verified. Journal room IDs
    # include entries removed during an earlier interrupted finalization pass.
    await _remove_verified_legacy_snapshots(hass, selected_root, list(by_room_id))

    await migration_store.async_remove()
    _LOGGER.info(
        "Migrated %d Room Lighting rooms into workspace %s",
        len(by_room_id),
        selected_root.entry_id,
    )
    return selected_root

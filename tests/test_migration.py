"""Legacy config-entry to room-subentry migration tests."""

from __future__ import annotations

from copy import deepcopy
from types import MappingProxyType
from typing import Any

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from custom_components.room_lighting.const import (
    CONF_ENTRY_KIND,
    CONFIG_ENTRY_KIND_ROOT,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    MIGRATION_STORAGE_KEY,
    MIGRATION_STORAGE_VERSION,
    ROOM_STORAGE_KEY_PREFIX,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
    SUBENTRY_TYPE_ROOM,
)
from custom_components.room_lighting.manager import (
    room_config_from_subentry,
    room_id_for_subentry,
    room_subentry_data,
)
from custom_components.room_lighting.migration import (
    MigrationError,
    async_migrate_legacy_entries,
)
from custom_components.room_lighting.model import normalize_config

from .config_entry_helpers import (
    install_config_entries,
    make_legacy_entry,
    make_root_entry,
)


def _room(
    name: str,
    entity_id: str,
    *,
    imported: bool = False,
) -> dict[str, Any]:
    config = normalize_config(
        {
            "name": name,
            "controlled_entities": [entity_id],
            "device_settings": {
                entity_id: {
                    "activate": True,
                    "turn_off": True,
                    "force": False,
                    "control_as": "auto",
                    "target": {"state": "on"},
                    "off_target": {"state": "off"},
                }
            },
            "activation": {"motion_entities": [f"binary_sensor.{name.lower()}_motion"]},
            "import_metadata": (
                {
                    "initially_paused": True,
                    "source": "hubitat",
                    "warnings": ["ambiguous legacy field"],
                }
                if imported
                else {}
            ),
        }
    )
    return config


def _legacy_store(hass: HomeAssistant, room_id: str) -> Store[dict[str, Any]]:
    return Store(
        hass,
        STORAGE_VERSION,
        f"{STORAGE_KEY_PREFIX}.{room_id}",
    )


def _room_store(hass: HomeAssistant, room_id: str) -> Store[dict[str, Any]]:
    return Store(
        hass,
        STORAGE_VERSION,
        f"{ROOM_STORAGE_KEY_PREFIX}.{room_id}",
    )


def _migration_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    return Store(hass, MIGRATION_STORAGE_VERSION, MIGRATION_STORAGE_KEY)


@pytest.mark.asyncio
async def test_one_legacy_room_preserves_config_snapshot_and_registry_identity(
    hass: HomeAssistant,
) -> None:
    config = _room("Living Room", "light.unavailable_lamp", imported=True)
    legacy = make_legacy_entry("legacy-living", config)
    await install_config_entries(hass, [legacy])
    runtime_snapshot = {
        "flags": {
            "paused": True,
            "activated": False,
            "activation_disabled": True,
            "off_disabled": False,
        },
        "deadlines": {"motion_stay": "2026-07-22T19:30:00+00:00"},
        "timer_sources": {"motion_stay": "binary_sensor.living_room_motion"},
        "prior_snapshot": {
            "light.unavailable_lamp": {"state": "on", "brightness_pct": 42}
        },
    }
    await _legacy_store(hass, legacy.entry_id).async_save(runtime_snapshot)

    device_registry = dr.async_get(hass)
    old_device = device_registry.async_get_or_create(
        config_entry_id=legacy.entry_id,
        identifiers={(DOMAIN, legacy.entry_id)},
        name="Living Room",
    )
    entity_registry = er.async_get(hass)
    old_entity = entity_registry.async_get_or_create(
        "switch",
        DOMAIN,
        f"{legacy.entry_id}_automatic_activation",
        suggested_object_id="living_room_automatic_activation",
        config_entry=legacy,
        device_id=old_device.id,
    )

    root = await async_migrate_legacy_entries(hass)

    assert root is legacy
    assert root.version == CONFIG_ENTRY_VERSION
    assert root.data[CONF_ENTRY_KIND] == CONFIG_ENTRY_KIND_ROOT
    assert root.options == {}
    assert len(root.subentries) == 1
    subentry = next(iter(root.subentries.values()))
    assert room_id_for_subentry(subentry) == "legacy-living"
    assert room_config_from_subentry(subentry) == config
    assert await _room_store(hass, legacy.entry_id).async_load() == runtime_snapshot
    assert await _legacy_store(hass, legacy.entry_id).async_load() is None
    assert await _migration_store(hass).async_load() is None

    migrated_entity = entity_registry.async_get(old_entity.entity_id)
    assert migrated_entity.id == old_entity.id
    assert migrated_entity.unique_id == old_entity.unique_id
    assert migrated_entity.entity_id == old_entity.entity_id
    assert migrated_entity.config_entry_id == root.entry_id
    assert migrated_entity.config_subentry_id == subentry.subentry_id
    migrated_device = device_registry.async_get(old_device.id)
    assert migrated_device.identifiers == old_device.identifiers
    assert migrated_device.config_entries == {root.entry_id}
    assert migrated_device.config_entries_subentries[root.entry_id] == {
        subentry.subentry_id
    }


@pytest.mark.asyncio
async def test_several_legacy_rooms_allow_duplicate_titles_and_missing_entities(
    hass: HomeAssistant,
) -> None:
    configs = [
        _room("Duplicate", "light.first_missing"),
        _room("Duplicate", "switch.second_missing"),
        _room("Third", "fan.third_missing"),
    ]
    entries = [
        make_legacy_entry(f"legacy-{index}", config, title=config["name"])
        for index, config in enumerate(configs, start=1)
    ]
    await install_config_entries(hass, entries)
    device_registry = dr.async_get(hass)
    legacy_devices = {
        entry.entry_id: device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
        )
        for entry in entries
    }

    root = await async_migrate_legacy_entries(hass)

    assert [entry.entry_id for entry in hass.config_entries.async_entries(DOMAIN)] == [
        root.entry_id
    ]
    assert len(root.subentries) == 3
    by_id = {
        room_id_for_subentry(subentry): room_config_from_subentry(subentry)
        for subentry in root.subentries.values()
    }
    assert set(by_id) == {entry.entry_id for entry in entries}
    assert [config["name"] for config in by_id.values()].count("Duplicate") == 2
    assert by_id["legacy-2"]["controlled_entities"] == ["switch.second_missing"]
    subentries_by_room = {
        room_id_for_subentry(subentry): subentry
        for subentry in root.subentries.values()
    }
    for room_id, old_device in legacy_devices.items():
        migrated_device = device_registry.async_get(old_device.id)
        assert migrated_device.config_entries == {root.entry_id}
        assert migrated_device.config_entries_subentries[root.entry_id] == {
            subentries_by_room[room_id].subentry_id
        }


@pytest.mark.asyncio
async def test_already_migrated_workspace_is_idempotent(hass: HomeAssistant) -> None:
    config = _room("Office", "light.office")
    root = make_root_entry([("sub-office", "stable-office", config)])
    await install_config_entries(hass, [root])
    before = deepcopy(root.as_dict())

    first = await async_migrate_legacy_entries(hass)
    second = await async_migrate_legacy_entries(hass)

    assert first is root and second is root
    assert root.as_dict() == before
    assert await _migration_store(hass).async_load() is None


@pytest.mark.asyncio
async def test_partially_added_subentry_resumes_without_duplication(
    hass: HomeAssistant,
) -> None:
    root_config = _room("Root room", "light.root")
    other_config = _room("Other room", "light.other")
    selected = make_legacy_entry("legacy-root", root_config)
    other = make_legacy_entry("legacy-other", other_config)
    await install_config_entries(hass, [selected, other])
    partial_subentry = ConfigSubentry(
        data=MappingProxyType(room_subentry_data(selected.entry_id, root_config)),
        subentry_id="partial-root-subentry",
        subentry_type=SUBENTRY_TYPE_ROOM,
        title=root_config["name"],
        unique_id=selected.entry_id,
    )
    hass.config_entries.async_add_subentry(selected, partial_subentry)
    await _migration_store(hass).async_save(
        {
            "version": 1,
            "phase": "validated",
            "root_entry_id": selected.entry_id,
            "room_ids": [selected.entry_id, other.entry_id],
        }
    )

    root = await async_migrate_legacy_entries(hass)

    assert root is selected
    room_ids = [room_id_for_subentry(item) for item in root.subentries.values()]
    assert sorted(room_ids) == ["legacy-other", "legacy-root"]
    assert room_ids.count("legacy-root") == 1
    assert hass.config_entries.async_get_entry(other.entry_id) is None


@pytest.mark.asyncio
async def test_interrupted_final_cleanup_resumes_after_legacy_entries_are_gone(
    hass: HomeAssistant,
) -> None:
    config = _room("Finalizing", "light.finalizing")
    root = make_root_entry([("sub-final", "legacy-final", config)])
    await install_config_entries(hass, [root])
    snapshot = {"flags": {"paused": True}, "deadlines": {"off": "future"}}
    await _legacy_store(hass, "legacy-final").async_save(snapshot)
    await _room_store(hass, "legacy-final").async_save(snapshot)
    await _migration_store(hass).async_save(
        {
            "version": 1,
            "phase": "rooms_verified",
            "root_entry_id": root.entry_id,
            "room_ids": ["legacy-final"],
            "copied_snapshots": ["legacy-final"],
        }
    )

    migrated = await async_migrate_legacy_entries(hass)

    assert migrated is root
    assert await _legacy_store(hass, "legacy-final").async_load() is None
    assert await _room_store(hass, "legacy-final").async_load() == snapshot
    assert await _migration_store(hass).async_load() is None


@pytest.mark.asyncio
async def test_conflicting_partial_snapshot_aborts_safely_and_can_resume(
    hass: HomeAssistant,
) -> None:
    config = _room("Conflict", "light.conflict")
    legacy = make_legacy_entry("legacy-conflict", config)
    await install_config_entries(hass, [legacy])
    old_snapshot = {"flags": {"paused": True}, "deadlines": {"motion": "old"}}
    conflicting = {"flags": {"paused": False}, "deadlines": {}}
    await _legacy_store(hass, legacy.entry_id).async_save(old_snapshot)
    await _room_store(hass, legacy.entry_id).async_save(conflicting)

    with pytest.raises(MigrationError, match="conflicting legacy and migrated"):
        await async_migrate_legacy_entries(hass)

    assert legacy.version == 1
    assert hass.config_entries.async_get_entry(legacy.entry_id) is legacy
    assert await _legacy_store(hass, legacy.entry_id).async_load() == old_snapshot
    assert await _room_store(hass, legacy.entry_id).async_load() == conflicting
    # The only partial write is a stable-ID subentry. Replacing the conflicting
    # target lets the idempotent migration resume without duplicating it.
    await _room_store(hass, legacy.entry_id).async_save(old_snapshot)
    root = await async_migrate_legacy_entries(hass)
    assert len(root.subentries) == 1
    assert await _room_store(hass, legacy.entry_id).async_load() == old_snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "corrupt_config",
    [
        {"controlled_entities": ["light.missing_name"]},
        {"name": "Bad scope", "controlled_entities": "light.not_a_list"},
        {"name": "Bad entity", "controlled_entities": ["not_an_entity"]},
        {"name": "Bad profiles", "profiles": []},
    ],
)
async def test_corrupt_legacy_data_aborts_before_writes(
    hass: HomeAssistant,
    corrupt_config: dict[str, Any],
) -> None:
    legacy = make_legacy_entry("legacy-corrupt", corrupt_config)
    await install_config_entries(hass, [legacy])

    with pytest.raises(MigrationError):
        await async_migrate_legacy_entries(hass)

    assert legacy.version == 1
    assert legacy.subentries == {}
    assert await _migration_store(hass).async_load() is None


@pytest.mark.asyncio
async def test_multiple_workspace_roots_are_reported_without_guessing(
    hass: HomeAssistant,
) -> None:
    first = make_root_entry(entry_id="root-a")
    second = make_root_entry(entry_id="root-b")
    await install_config_entries(hass, [first, second])

    with pytest.raises(MigrationError, match="Multiple Room Lighting workspace roots"):
        await async_migrate_legacy_entries(hass)

    assert hass.config_entries.async_get_entry("root-a") is first
    assert hass.config_entries.async_get_entry("root-b") is second
    assert await _migration_store(hass).async_load() is None

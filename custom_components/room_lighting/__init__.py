"""Room Lighting custom integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store

from .const import (
    ATTR_CAPTURE_OFF,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_PROFILE,
    ATTR_ROOM_ID,
    ATTR_TRANSITION,
    CONF_ENTRY_KIND,
    CONF_FORCE,
    CONFIG_ENTRY_KIND_ROOT,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    MIGRATION_STORAGE_KEY,
    MIGRATION_STORAGE_VERSION,
    NAME,
    PLATFORMS,
    ROOM_STORAGE_KEY_PREFIX,
    SERVICE_ACTIVATE,
    SERVICE_CAPTURE,
    SERVICE_DISABLE,
    SERVICE_ENABLE,
    SERVICE_EVALUATE,
    SERVICE_STOP_TRANSITION,
    SERVICE_TEST_ACTIVATE,
    SERVICE_TEST_TURN_OFF,
    SERVICE_TOGGLE,
    SERVICE_TURN_OFF,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
    VERSION,
)
from .controller import RoomLightingController, RoomLightingRuntime
from .manager import (
    RoomLightingManager,
    consume_handled_entry_update,
    room_id_for_subentry,
)
from .migration import MigrationError, async_migrate_legacy_entries, is_root_entry
from .panel import async_register_frontend

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _require_room_selector(value: dict[str, Any]) -> dict[str, Any]:
    """Require exactly one current or legacy room selector."""
    present = [key for key in (ATTR_ROOM_ID, ATTR_CONFIG_ENTRY_ID) if key in value]
    if len(present) != 1:
        raise vol.Invalid("Specify exactly one room_id")
    return value


def _room_schema(extra: dict[vol.Marker, Any] | None = None) -> vol.Schema:
    values: dict[vol.Marker, Any] = {
        vol.Optional(ATTR_ROOM_ID): cv.string,
        # Kept as a compatibility alias so existing service calls survive the
        # one-way config-entry migration. Its value is the stable legacy room
        # ID, not the new root config-entry ID.
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
    values.update(extra or {})
    return vol.Schema(vol.All(values, _require_room_selector))


OPERATION_SERVICE_SCHEMA = _room_schema(
    {
        vol.Optional(CONF_FORCE, default=False): cv.boolean,
        vol.Optional(ATTR_TRANSITION): vol.All(vol.Coerce(float), vol.Range(min=0)),
    }
)
TOGGLE_SERVICE_SCHEMA = _room_schema(
    {vol.Optional(CONF_FORCE, default=False): cv.boolean}
)
TEST_SERVICE_SCHEMA = _room_schema(
    {vol.Optional(ATTR_TRANSITION): vol.All(vol.Coerce(float), vol.Range(min=0))}
)
ROOM_ONLY_SERVICE_SCHEMA = _room_schema()
CAPTURE_SERVICE_SCHEMA = _room_schema(
    {
        vol.Optional(ATTR_PROFILE): cv.string,
        vol.Optional(ATTR_CAPTURE_OFF, default=False): cv.boolean,
    }
)


def _loaded_manager_for_room(
    hass: HomeAssistant, requested_room_id: str
) -> tuple[ConfigEntry, RoomLightingManager, RoomLightingController] | None:
    """Resolve a stable room ID across the singleton root runtime."""
    legacy_entry = hass.config_entries.async_get_entry(requested_room_id)
    if legacy_entry is not None and legacy_entry.state is ConfigEntryState.LOADED:
        legacy_runtime = getattr(legacy_entry, "runtime_data", None)
        if isinstance(legacy_runtime, RoomLightingRuntime):
            return legacy_entry, legacy_runtime, legacy_runtime.controller  # type: ignore[return-value]
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        manager = getattr(entry, "runtime_data", None)
        if not isinstance(manager, RoomLightingManager):
            continue
        room = manager.room_for_id(requested_room_id)
        if room is not None:
            return entry, manager, room.controller
    return None


async def async_setup(hass: HomeAssistant, _config: dict[str, Any]) -> bool:
    """Consolidate legacy entries, then register the application surface."""
    if hasattr(hass.config_entries, "async_entries"):
        try:
            await async_migrate_legacy_entries(hass)
        except MigrationError:
            _LOGGER.exception(
                "Room Lighting legacy migration stopped before controllers were started"
            )
            return False

    if getattr(hass, "http", None) is not None:
        await async_register_frontend(hass)

    def controller_for(call: ServiceCall) -> RoomLightingController:
        room_id = str(
            call.data.get(ATTR_ROOM_ID) or call.data.get(ATTR_CONFIG_ENTRY_ID)
        )
        resolved = _loaded_manager_for_room(hass, room_id)
        if resolved is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_config_entry",
                translation_placeholders={"config_entry_id": room_id},
            )
        return resolved[2]

    async def handle_activate(call: ServiceCall) -> None:
        await controller_for(call).async_activate(
            reason="Room Lighting activate action",
            force=call.data[CONF_FORCE],
            transition=call.data.get(ATTR_TRANSITION),
            context=call.context,
            source_kind="service",
        )

    async def handle_turn_off(call: ServiceCall) -> None:
        await controller_for(call).async_turn_off(
            reason="Room Lighting turn off action",
            force=call.data[CONF_FORCE],
            transition=call.data.get(ATTR_TRANSITION),
            context=call.context,
            source_kind="service",
        )

    async def handle_toggle(call: ServiceCall) -> None:
        await controller_for(call).async_toggle(
            reason="Room Lighting toggle action",
            force=call.data[CONF_FORCE],
            context=call.context,
            source_kind="service",
        )

    async def handle_test_activate(call: ServiceCall) -> None:
        await controller_for(call).async_activate(
            reason="Room Lighting test Activate",
            force=True,
            transition=call.data.get(ATTR_TRANSITION),
            context=call.context,
            source_kind="test",
        )

    async def handle_test_turn_off(call: ServiceCall) -> None:
        await controller_for(call).async_turn_off(
            reason="Room Lighting test Turn Off",
            force=True,
            transition=call.data.get(ATTR_TRANSITION),
            context=call.context,
            source_kind="test",
        )

    async def handle_enable(call: ServiceCall) -> None:
        await controller_for(call).async_set_paused(False)

    async def handle_disable(call: ServiceCall) -> None:
        await controller_for(call).async_set_paused(True)

    async def handle_evaluate(call: ServiceCall) -> None:
        await controller_for(call).async_evaluate()

    async def handle_stop_transition(call: ServiceCall) -> None:
        await controller_for(call).async_stop_transition(
            "Room Lighting stop transition action"
        )

    async def handle_capture(call: ServiceCall) -> None:
        await controller_for(call).async_capture_profile(
            call.data.get(ATTR_PROFILE),
            turning_off=call.data[ATTR_CAPTURE_OFF],
        )

    registrations = (
        (SERVICE_ACTIVATE, handle_activate, OPERATION_SERVICE_SCHEMA),
        (SERVICE_TURN_OFF, handle_turn_off, OPERATION_SERVICE_SCHEMA),
        (SERVICE_TOGGLE, handle_toggle, TOGGLE_SERVICE_SCHEMA),
        (SERVICE_TEST_ACTIVATE, handle_test_activate, TEST_SERVICE_SCHEMA),
        (SERVICE_TEST_TURN_OFF, handle_test_turn_off, TEST_SERVICE_SCHEMA),
        (SERVICE_ENABLE, handle_enable, ROOM_ONLY_SERVICE_SCHEMA),
        (SERVICE_DISABLE, handle_disable, ROOM_ONLY_SERVICE_SCHEMA),
        (SERVICE_EVALUATE, handle_evaluate, ROOM_ONLY_SERVICE_SCHEMA),
        (SERVICE_STOP_TRANSITION, handle_stop_transition, ROOM_ONLY_SERVICE_SCHEMA),
        (SERVICE_CAPTURE, handle_capture, CAPTURE_SERVICE_SCHEMA),
    )
    for service, handler, schema in registrations:
        hass.services.async_register(DOMAIN, service, handler, schema=schema)
    return True


async def _async_root_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload changes made outside the manager-owned panel operations."""
    if consume_handled_entry_update(hass, entry):
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the singleton application root and all room subentries."""
    if (
        not is_root_entry(entry)
        or entry.data.get(CONF_ENTRY_KIND) != CONFIG_ENTRY_KIND_ROOT
    ):
        # Lightweight compatibility path for focused legacy tests. Normal Home
        # Assistant startup consolidates every such entry in async_setup before
        # this callback can run.
        raw_config = dict(entry.data)
        raw_config.update(dict(entry.options))
        controller = RoomLightingController(hass, entry, raw_config)
        entry.runtime_data = RoomLightingRuntime(controller)
        entry.async_on_unload(controller.async_stop)
        try:
            await controller.async_start()
            device_registry = dr.async_get(hass)
            device_registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, entry.entry_id)},
                name=controller.name,
                manufacturer=NAME,
                model="Room controller",
                sw_version=VERSION,
                entry_type=dr.DeviceEntryType.SERVICE,
            )
            await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        except Exception:
            await controller.async_stop()
            raise
        return True

    manager = RoomLightingManager(hass, entry)
    entry.runtime_data = manager
    await manager.async_start()
    try:
        device_registry = dr.async_get(hass)
        for room in manager.rooms.values():
            room_device = device_registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                config_subentry_id=room.subentry_id,
                identifiers={(DOMAIN, room.room_id)},
                name=room.controller.name,
                manufacturer=NAME,
                model="Room controller",
                sw_version=VERSION,
                entry_type=dr.DeviceEntryType.SERVICE,
            )
            selected_areas = room.controller.config.get("area_id") or []
            area_ids = (
                [selected_areas] if isinstance(selected_areas, str) else selected_areas
            )
            if len(area_ids) == 1 and room_device.area_id is None:
                device_registry.async_update_device(room_device.id, area_id=area_ids[0])
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        await manager.async_stop()
        raise
    entry.async_on_unload(entry.add_update_listener(_async_root_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload all room entity platforms and controllers together."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and isinstance(entry.runtime_data, RoomLightingManager):
        await entry.runtime_data.async_stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove root-owned or obsolete legacy runtime storage."""
    if is_root_entry(entry):
        for subentry in entry.subentries.values():
            room_id = room_id_for_subentry(subentry)
            await Store[dict[str, Any]](
                hass,
                STORAGE_VERSION,
                f"{ROOM_STORAGE_KEY_PREFIX}.{room_id}",
            ).async_remove()
        await Store[dict[str, Any]](
            hass, MIGRATION_STORAGE_VERSION, MIGRATION_STORAGE_KEY
        ).async_remove()
        return
    await Store[dict[str, Any]](
        hass,
        STORAGE_VERSION,
        f"{STORAGE_KEY_PREFIX}.{entry.entry_id}",
    ).async_remove()


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Verify the integration-level consolidation produced the target schema."""
    if (
        entry.version == CONFIG_ENTRY_VERSION
        and entry.minor_version == CONFIG_ENTRY_MINOR_VERSION
        and entry.data.get(CONF_ENTRY_KIND) == CONFIG_ENTRY_KIND_ROOT
    ):
        return True
    # Normal Home Assistant setup calls async_setup first, where all legacy
    # entries are consolidated before any individual entry migration begins.
    # Keep a single-entry fallback for direct migration tests and recovery.
    await async_migrate_legacy_entries(hass)
    current = hass.config_entries.async_get_entry(entry.entry_id)
    return bool(
        current is not None
        and current.version == CONFIG_ENTRY_VERSION
        and current.data.get(CONF_ENTRY_KIND) == CONFIG_ENTRY_KIND_ROOT
    )

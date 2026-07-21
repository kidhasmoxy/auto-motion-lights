"""Room Lighting custom integration."""

from __future__ import annotations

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
    ATTR_TRANSITION,
    CONF_FORCE,
    DOMAIN,
    NAME,
    PLATFORMS,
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
from .panel import async_register_frontend

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

OPERATION_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(CONF_FORCE, default=False): cv.boolean,
        vol.Optional(ATTR_TRANSITION): vol.All(vol.Coerce(float), vol.Range(min=0)),
    }
)

TOGGLE_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(CONF_FORCE, default=False): cv.boolean,
    }
)

TEST_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_TRANSITION): vol.All(vol.Coerce(float), vol.Range(min=0)),
    }
)

ENTRY_ONLY_SERVICE_SCHEMA = vol.Schema({vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string})

CAPTURE_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_PROFILE): cv.string,
        vol.Optional(ATTR_CAPTURE_OFF, default=False): cv.boolean,
    }
)


async def async_setup(hass: HomeAssistant, _config: dict[str, Any]) -> bool:
    """Register Room Lighting actions once for the integration."""

    # The manifest guarantees HTTP/WebSocket availability in Home Assistant.
    # The attribute guard keeps lightweight unit-test HomeAssistant objects usable.
    if getattr(hass, "http", None) is not None:
        await async_register_frontend(hass)

    def controller_for(call: ServiceCall) -> RoomLightingController:
        entry_id: str = call.data[ATTR_CONFIG_ENTRY_ID]
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_config_entry",
                translation_placeholders={"config_entry_id": entry_id},
            )
        if entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="config_entry_not_loaded",
                translation_placeholders={"name": entry.title},
            )
        runtime: RoomLightingRuntime = entry.runtime_data
        return runtime.controller

    async def handle_activate(call: ServiceCall) -> None:
        controller = controller_for(call)
        await controller.async_activate(
            reason="Room Lighting activate action",
            force=call.data[CONF_FORCE],
            transition=call.data.get(ATTR_TRANSITION),
            context=call.context,
            source_kind="service",
        )

    async def handle_turn_off(call: ServiceCall) -> None:
        controller = controller_for(call)
        await controller.async_turn_off(
            reason="Room Lighting turn off action",
            force=call.data[CONF_FORCE],
            transition=call.data.get(ATTR_TRANSITION),
            context=call.context,
            source_kind="service",
        )

    async def handle_toggle(call: ServiceCall) -> None:
        controller = controller_for(call)
        await controller.async_toggle(
            reason="Room Lighting toggle action",
            force=call.data[CONF_FORCE],
            context=call.context,
            source_kind="service",
        )

    async def handle_test_activate(call: ServiceCall) -> None:
        controller = controller_for(call)
        await controller.async_activate(
            reason="Room Lighting test Activate",
            force=True,
            transition=call.data.get(ATTR_TRANSITION),
            context=call.context,
            source_kind="test",
        )

    async def handle_test_turn_off(call: ServiceCall) -> None:
        controller = controller_for(call)
        await controller.async_turn_off(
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

    hass.services.async_register(
        DOMAIN, SERVICE_ACTIVATE, handle_activate, schema=OPERATION_SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_TURN_OFF, handle_turn_off, schema=OPERATION_SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_TOGGLE, handle_toggle, schema=TOGGLE_SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_TEST_ACTIVATE, handle_test_activate, schema=TEST_SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_TEST_TURN_OFF, handle_test_turn_off, schema=TEST_SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_ENABLE, handle_enable, schema=ENTRY_ONLY_SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DISABLE, handle_disable, schema=ENTRY_ONLY_SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_EVALUATE, handle_evaluate, schema=ENTRY_ONLY_SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_STOP_TRANSITION,
        handle_stop_transition,
        schema=ENTRY_ONLY_SERVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CAPTURE, handle_capture, schema=CAPTURE_SERVICE_SCHEMA
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one room from a config entry."""
    raw_config = dict(entry.data)
    raw_config.update(dict(entry.options))
    controller = RoomLightingController(hass, entry, raw_config)
    entry.runtime_data = RoomLightingRuntime(controller)
    entry.async_on_unload(controller.async_stop)
    try:
        await controller.async_start()
        device_registry = dr.async_get(hass)
        room_device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name=controller.name,
            manufacturer=NAME,
            model="Room controller",
            sw_version=VERSION,
            entry_type=dr.DeviceEntryType.SERVICE,
        )
        selected_areas = controller.config.get("area_id") or []
        area_ids = (
            [selected_areas] if isinstance(selected_areas, str) else selected_areas
        )
        if len(area_ids) == 1 and room_device.area_id is None:
            device_registry.async_update_device(room_device.id, area_id=area_ids[0])
        # Activator platforms are forwarded concurrently and their child device
        # declares this integration device as `via_device`.  Registering the
        # parent first prevents a setup-order race in the device registry.
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        await controller.async_stop()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload one room; entry on-unload callbacks stop its controller."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the runtime snapshot after a room entry is deleted."""
    store: Store[dict[str, Any]] = Store(
        hass,
        STORAGE_VERSION,
        f"{STORAGE_KEY_PREFIX}.{entry.entry_id}",
    )
    await store.async_remove()


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate older entry layouts."""
    if entry.version != 1 or entry.minor_version > 2:
        return False

    if entry.minor_version < 2:
        hass.config_entries.async_update_entry(entry, minor_version=2)
    return True

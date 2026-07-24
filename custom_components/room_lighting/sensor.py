"""Diagnostic status sensor for Room Lighting."""

from __future__ import annotations

from typing import Any, ClassVar

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .controller import RoomLightingController, RoomLightingRuntime
from .entity import room_device_info
from .manager import RoomLightingManager, RoomRuntime


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one current-profile status sensor."""
    runtime = entry.runtime_data
    if isinstance(runtime, RoomLightingManager):
        for room in runtime.rooms.values():
            async_add_entities(
                [RoomLightingStatusSensor(room, room.controller)],
                config_subentry_id=room.subentry_id,
            )
        return
    legacy: RoomLightingRuntime = runtime
    async_add_entities([RoomLightingStatusSensor(entry, legacy.controller)])


class RoomLightingStatusSensor(SensorEntity):
    """Expose current profile and state-machine diagnostics."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options: ClassVar[list[str]] = ["activated", "off", "paused"]

    def __init__(
        self, entry: ConfigEntry | RoomRuntime, controller: RoomLightingController
    ) -> None:
        """Initialize the room status sensor."""
        self.controller = controller
        self._attr_unique_id = f"{entry.entry_id}_status"
        self._attr_name = None
        self._attr_translation_key = "status"
        self._attr_device_info = room_device_info(entry.entry_id, controller)

    @property
    def native_value(self) -> str:
        """Return a compact state suitable for dashboards."""
        if self.controller.flags.paused:
            return "paused"
        if self.controller.flags.activated:
            return "activated"
        return "off"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose full controller status for troubleshooting."""
        return self.controller.status

    async def async_added_to_hass(self) -> None:
        """Subscribe to controller state changes."""
        await super().async_added_to_hass()
        self.async_on_remove(self.controller.add_listener(self.async_write_ha_state))

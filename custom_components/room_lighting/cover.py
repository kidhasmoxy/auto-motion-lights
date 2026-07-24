"""Shade capability surface for Room Lights Activators."""

from __future__ import annotations

from typing import Any

from homeassistant.components.cover import (
    ATTR_POSITION,
    ATTR_TILT_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .activator import activator_has_surface, activator_surface_name
from .const import CONF_CREATE_ACTIVATOR
from .controller import RoomLightingController, RoomLightingRuntime
from .entity import activator_device_info
from .manager import RoomLightingManager, RoomRuntime


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up a shade Activator surface when selected."""
    runtime = entry.runtime_data
    if isinstance(runtime, RoomLightingManager):
        for room in runtime.rooms.values():
            if room.controller.config["behavior"].get(
                CONF_CREATE_ACTIVATOR, False
            ) and activator_has_surface(room.controller, "cover"):
                async_add_entities(
                    [RoomActivatorCover(room, room.controller)],
                    config_subentry_id=room.subentry_id,
                )
        return
    legacy: RoomLightingRuntime = runtime
    if legacy.controller.config["behavior"].get(
        CONF_CREATE_ACTIVATOR, False
    ) and activator_has_surface(legacy.controller, "cover"):
        async_add_entities([RoomActivatorCover(entry, legacy.controller)])


class RoomActivatorCover(CoverEntity):
    """Forward open, close, position, and tilt as ordinary Activator commands."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_class = CoverDeviceClass.SHADE
    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.SET_POSITION
        | CoverEntityFeature.OPEN_TILT
        | CoverEntityFeature.CLOSE_TILT
        | CoverEntityFeature.SET_TILT_POSITION
    )

    def __init__(
        self, entry: ConfigEntry | RoomRuntime, controller: RoomLightingController
    ) -> None:
        """Initialize the Activator shade surface."""
        self.controller = controller
        self._attr_unique_id = f"{entry.entry_id}_activator_shade"
        configured_name = activator_surface_name(controller, "Shade")
        self._attr_name = configured_name
        self._attr_translation_key = None
        self._attr_device_info = activator_device_info(entry.entry_id, controller)

    async def async_added_to_hass(self) -> None:
        """Subscribe to push updates from the room controller."""
        await super().async_added_to_hass()
        self.async_on_remove(self.controller.add_listener(self.async_write_ha_state))

    @property
    def is_closed(self) -> bool:
        """Use the configured Activator indicator as the shade open/closed state."""
        if self.controller.flags.activator_position is not None:
            return self.controller.flags.activator_position == 0
        return not self.controller.is_active

    @property
    def current_cover_position(self) -> int | None:
        """Return the last position commanded through an Activator surface."""
        position = self.controller.flags.activator_position
        if position is not None:
            return position
        return 100 if self.controller.is_active else 0

    @property
    def current_cover_tilt_position(self) -> int | None:
        """Return the last tilt position commanded through this Activator."""
        return self.controller.flags.activator_tilt_position

    async def _async_activate_target(self, target: dict[str, Any], reason: str) -> None:
        """Forward a shade command through normal Activator restrictions."""
        await self.controller.async_activate(
            reason=reason,
            context=self._context,
            source_kind="activator",
            command_target=target,
        )

    async def async_open_cover(self, **_kwargs: Any) -> None:
        """Forward an Activator open command to Act-enabled members."""
        await self._async_activate_target({"state": "open"}, "Activator shade opened")

    async def async_close_cover(self, **_kwargs: Any) -> None:
        """Run normal Activator Turn Off, preserving Off participation."""
        await self.controller.async_turn_off(
            reason="Activator shade closed",
            context=self._context,
            source_kind="activator",
        )

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Forward a position command to Act-enabled cover members."""
        position = int(kwargs[ATTR_POSITION])
        await self._async_activate_target(
            {"state": "position", "position": position},
            "Activator shade position changed",
        )

    async def async_open_cover_tilt(self, **_kwargs: Any) -> None:
        """Forward a fully-open tilt command."""
        await self._async_activate_target(
            {"state": "tilt", "tilt_position": 100},
            "Activator shade tilt opened",
        )

    async def async_close_cover_tilt(self, **_kwargs: Any) -> None:
        """Forward a fully-closed tilt command."""
        await self._async_activate_target(
            {"state": "tilt", "tilt_position": 0},
            "Activator shade tilt closed",
        )

    async def async_set_cover_tilt_position(self, **kwargs: Any) -> None:
        """Forward an arbitrary tilt-position command."""
        tilt_position = int(kwargs[ATTR_TILT_POSITION])
        await self._async_activate_target(
            {"state": "tilt", "tilt_position": tilt_position},
            "Activator shade tilt changed",
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose logical state without conflating it with the indicator."""
        return {
            "logical_active": self.controller.flags.activated,
            "profile": self.controller.active_profile,
            "last_reason": self.controller.flags.last_reason,
        }

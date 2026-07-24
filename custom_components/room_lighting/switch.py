"""Switch entities for Room Lighting."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .activator import activator_has_surface, activator_surface_name
from .const import CONF_CREATE_ACTIVATOR
from .controller import RoomLightingController, RoomLightingRuntime
from .entity import activator_device_info, room_device_info
from .manager import RoomLightingManager, RoomRuntime


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Activation-pause and optional Activator switches."""
    runtime = entry.runtime_data
    if isinstance(runtime, RoomLightingManager):
        for room in runtime.rooms.values():
            entities = _entities_for_room(room, room.controller)
            async_add_entities(entities, config_subentry_id=room.subentry_id)
        return
    legacy: RoomLightingRuntime = runtime
    async_add_entities(_entities_for_room(entry, legacy.controller))


def _entities_for_room(
    owner: ConfigEntry | RoomRuntime, controller: RoomLightingController
) -> list[SwitchEntity]:
    """Build switch surfaces for one stable room identity."""
    entities: list[SwitchEntity] = [RoomAutomaticActivationSwitch(owner, controller)]
    if controller.config["behavior"].get(
        CONF_CREATE_ACTIVATOR, False
    ) and activator_has_surface(controller, "switch"):
        entities.append(RoomActivatorSwitch(owner, controller))
    return entities


class RoomLightingSwitchBase(SwitchEntity):
    """Common push-updated room switch."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(
        self,
        entry: ConfigEntry | RoomRuntime,
        controller: RoomLightingController,
        key: str,
    ) -> None:
        """Initialize a room switch."""
        self.controller = controller
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = None
        self._attr_translation_key = key
        self._attr_device_info = room_device_info(entry.entry_id, controller)

    async def async_added_to_hass(self) -> None:
        """Subscribe to controller state updates."""
        await super().async_added_to_hass()
        self.async_on_remove(self.controller.add_listener(self.async_write_ha_state))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the most useful Room Lighting diagnostic state."""
        return {
            "profile": self.controller.active_profile,
            "logical_active": self.controller.flags.activated,
            "last_reason": self.controller.flags.last_reason,
        }


class RoomAutomaticActivationSwitch(RoomLightingSwitchBase):
    """Pause or resume the room's automatic Activation and Turn Off behavior."""

    def __init__(
        self, entry: ConfigEntry | RoomRuntime, controller: RoomLightingController
    ) -> None:
        """Initialize the pause switch."""
        super().__init__(
            entry,
            controller,
            "automatic_activation",
        )

    @property
    def is_on(self) -> bool:
        """Return whether Activation is not paused."""
        return not self.controller.flags.paused

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Resume future automatic Activation and Turn Off behavior."""
        await self.controller.async_set_paused(False)

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Pause future automatic Activation and Turn Off behavior."""
        await self.controller.async_set_paused(True)


class RoomActivatorSwitch(RoomLightingSwitchBase):
    """Expose the Activator's ordinary switch capability."""

    def __init__(
        self, entry: ConfigEntry | RoomRuntime, controller: RoomLightingController
    ) -> None:
        """Initialize the Activator switch surface."""
        super().__init__(entry, controller, "activator_switch")
        self._attr_translation_key = None
        if configured_name := activator_surface_name(controller, "Switch"):
            self._attr_name = configured_name
        self._attr_device_info = activator_device_info(entry.entry_id, controller)

    @property
    def is_on(self) -> bool:
        """Return the configured Activator indicator state."""
        return self.controller.is_active

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Run normal Activation as an Activator on command."""
        await self.controller.async_activate(
            reason="Activator switch turned on",
            context=self._context,
            source_kind="activator",
            command_target={"state": "on"},
        )

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Run normal Turn Off as an Activator off command."""
        await self.controller.async_turn_off(
            reason="Activator switch turned off",
            context=self._context,
            source_kind="activator",
        )

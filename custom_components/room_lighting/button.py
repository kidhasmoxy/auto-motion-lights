"""Button entities for Room Lighting."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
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
    """Set up Hubitat-style test and update buttons."""
    runtime = entry.runtime_data
    if isinstance(runtime, RoomLightingManager):
        for room in runtime.rooms.values():
            async_add_entities(
                _entities_for_room(room, room.controller),
                config_subentry_id=room.subentry_id,
            )
        return
    legacy: RoomLightingRuntime = runtime
    async_add_entities(_entities_for_room(entry, legacy.controller))


def _entities_for_room(
    owner: ConfigEntry | RoomRuntime, controller: RoomLightingController
) -> list[ButtonEntity]:
    """Build button surfaces for one stable room identity."""
    entities: list[ButtonEntity] = [
        RoomTestActivateButton(owner, controller),
        RoomTestTurnOffButton(owner, controller),
        RoomUpdateButton(owner, controller),
        RoomStopTransitionButton(owner, controller),
    ]
    if controller.config["behavior"].get("create_capture_device", False):
        entities.append(RoomCaptureButton(owner, controller))
    if controller.config["behavior"].get(
        CONF_CREATE_ACTIVATOR, False
    ) and activator_has_surface(controller, "button"):
        entities.append(RoomActivatorButton(owner, controller))
    return entities


class RoomLightingButtonBase(ButtonEntity):
    """Common room button properties."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        entry: ConfigEntry | RoomRuntime,
        controller: RoomLightingController,
        key: str,
    ) -> None:
        """Initialize a room button."""
        self.controller = controller
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = None
        self._attr_translation_key = key
        self._attr_device_info = room_device_info(entry.entry_id, controller)


class RoomTestActivateButton(RoomLightingButtonBase):
    """Bypass restrictions like Hubitat's in-app Activate test button."""

    def __init__(
        self, entry: ConfigEntry | RoomRuntime, controller: RoomLightingController
    ) -> None:
        """Initialize the Activate test button."""
        super().__init__(
            entry,
            controller,
            "test_activate",
        )

    async def async_press(self) -> None:
        """Force a test Activation."""
        await self.controller.async_activate(
            reason="Test Activate button", force=True, source_kind="test"
        )


class RoomTestTurnOffButton(RoomLightingButtonBase):
    """Bypass restrictions like Hubitat's in-app Turn Off test button."""

    def __init__(
        self, entry: ConfigEntry | RoomRuntime, controller: RoomLightingController
    ) -> None:
        """Initialize the Turn Off test button."""
        super().__init__(
            entry,
            controller,
            "test_turn_off",
        )

    async def async_press(self) -> None:
        """Force a test Turn Off."""
        await self.controller.async_turn_off(
            reason="Test Turn Off button", force=True, source_kind="test"
        )


class RoomUpdateButton(RoomLightingButtonBase):
    """Rebuild subscriptions and scheduled jobs like Hubitat's Update action."""

    def __init__(
        self, entry: ConfigEntry | RoomRuntime, controller: RoomLightingController
    ) -> None:
        """Initialize the evaluate button."""
        super().__init__(
            entry,
            controller,
            "update",
        )

    async def async_press(self) -> None:
        """Rebuild subscriptions and then re-evaluate current room truth."""
        await self.controller.async_update()


class RoomCaptureButton(RoomLightingButtonBase):
    """Capture current values for the active profile."""

    def __init__(
        self, entry: ConfigEntry | RoomRuntime, controller: RoomLightingController
    ) -> None:
        """Initialize the Capture button."""
        super().__init__(entry, controller, "capture")

    async def async_press(self) -> None:
        """Capture current values into the active Activation table."""
        await self.controller.async_capture_profile()


class RoomStopTransitionButton(RoomLightingButtonBase):
    """Stop a running software transition."""

    def __init__(
        self, entry: ConfigEntry | RoomRuntime, controller: RoomLightingController
    ) -> None:
        """Initialize the Stop Transition button."""
        super().__init__(entry, controller, "stop_transition")

    async def async_press(self) -> None:
        """Stop a running transition at its current values."""
        await self.controller.async_stop_transition("Stop Transition button")


class RoomActivatorButton(RoomLightingButtonBase):
    """Expose the full Activator's ordinary push capability."""

    _attr_entity_category = None

    def __init__(
        self, entry: ConfigEntry | RoomRuntime, controller: RoomLightingController
    ) -> None:
        """Initialize the ordinary Activator push button."""
        super().__init__(entry, controller, "activator_push")
        self._attr_translation_key = None
        if configured_name := activator_surface_name(controller, "Push"):
            self._attr_name = configured_name
        self._attr_device_info = activator_device_info(entry.entry_id, controller)

    async def async_press(self) -> None:
        """Run normal Activation without the test button's force bypass."""
        await self.controller.async_activate(
            reason="Activator button pressed",
            context=self._context,
            source_kind="activator",
            command_target=None,
        )

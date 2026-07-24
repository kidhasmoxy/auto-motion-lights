"""Room Lights Activator entity with command forwarding."""

from __future__ import annotations

from typing import Any, ClassVar

from homeassistant.components.light import ColorMode, LightEntity, LightEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .activator import (
    activator_has_surface,
    activator_surface_name,
    configured_activator_type,
)
from .const import ACTIVATOR_TYPE_DIMMER
from .controller import RoomLightingController, RoomLightingRuntime
from .entity import activator_device_info
from .manager import RoomLightingManager, RoomRuntime


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Room Lights Activator equivalent."""
    runtime = entry.runtime_data
    if isinstance(runtime, RoomLightingManager):
        for room in runtime.rooms.values():
            if room.controller.config["behavior"].get(
                "create_activator", False
            ) and activator_has_surface(room.controller, "light"):
                async_add_entities(
                    [RoomActivatorLight(room, room.controller)],
                    config_subentry_id=room.subentry_id,
                )
        return
    legacy: RoomLightingRuntime = runtime
    if legacy.controller.config["behavior"].get(
        "create_activator", False
    ) and activator_has_surface(legacy.controller, "light"):
        async_add_entities([RoomActivatorLight(entry, legacy.controller)])


class RoomActivatorLight(LightEntity):
    """Forward switch, level, color, and color-temperature commands."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_supported_color_modes: ClassVar[set[ColorMode]] = {
        ColorMode.COLOR_TEMP,
        ColorMode.HS,
        ColorMode.RGB,
        ColorMode.XY,
    }
    _attr_supported_features = LightEntityFeature.TRANSITION
    _attr_min_color_temp_kelvin = 1000
    _attr_max_color_temp_kelvin = 12000

    def __init__(
        self, entry: ConfigEntry | RoomRuntime, controller: RoomLightingController
    ) -> None:
        """Initialize an activator for one Room Lighting entry."""
        self.controller = controller
        self._activator_type = configured_activator_type(controller)
        if self._activator_type == ACTIVATOR_TYPE_DIMMER:
            self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
        self._attr_unique_id = f"{entry.entry_id}_activator"
        self._attr_name = activator_surface_name(controller, "Light")
        self._attr_translation_key = None
        self._attr_device_info = activator_device_info(entry.entry_id, controller)

    async def async_added_to_hass(self) -> None:
        """Subscribe to push updates from the room controller."""
        await super().async_added_to_hass()
        self.async_on_remove(self.controller.add_listener(self.async_write_ha_state))

    @property
    def is_on(self) -> bool:
        """Return the configured Hubitat-style indicator state."""
        return self.controller.is_active

    @property
    def brightness(self) -> int | None:
        """Return the last activator level command."""
        return self.controller.flags.activator_brightness

    @property
    def color_mode(self) -> ColorMode | None:
        """Return the last activator color command family."""
        if self._activator_type == ACTIVATOR_TYPE_DIMMER:
            return ColorMode.BRIGHTNESS if self.is_on else None
        configured_mode = self.controller.flags.activator_color_mode
        if configured_mode is not None:
            try:
                return ColorMode(configured_mode)
            except ValueError:
                pass
        # Infer old stored state written before color_mode was persisted.
        if self.controller.flags.activator_color_temp_kelvin is not None:
            return ColorMode.COLOR_TEMP
        if self.controller.flags.activator_rgb_color is not None:
            return ColorMode.RGB
        if self.controller.flags.activator_hs_color is not None:
            return ColorMode.HS
        if self.controller.flags.activator_xy_color is not None:
            return ColorMode.XY
        return ColorMode.RGB if self.is_on else None

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the last activator color-temperature command."""
        if self._activator_type == ACTIVATOR_TYPE_DIMMER:
            return None
        return self.controller.flags.activator_color_temp_kelvin

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        """Return the last activator RGB command."""
        if self._activator_type == ACTIVATOR_TYPE_DIMMER:
            return None
        value = self.controller.flags.activator_rgb_color
        return tuple(value) if value is not None else None

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """Return the last activator hue/saturation command."""
        if self._activator_type == ACTIVATOR_TYPE_DIMMER:
            return None
        value = self.controller.flags.activator_hs_color
        return tuple(value) if value is not None else None

    @property
    def xy_color(self) -> tuple[float, float] | None:
        """Return the last activator XY command."""
        if self._activator_type == ACTIVATOR_TYPE_DIMMER:
            return None
        value = self.controller.flags.activator_xy_color
        return tuple(value) if value is not None else None

    @property
    def effect(self) -> str | None:
        """Return the last activator effect command."""
        if self._activator_type == ACTIVATOR_TYPE_DIMMER:
            return None
        return self.controller.flags.activator_effect

    @property
    def effect_list(self) -> list[str] | None:
        """Expose only effects reported by compatible controlled lights."""
        if self._activator_type == ACTIVATOR_TYPE_DIMMER:
            return None
        return self.controller.activator_effects or None

    @property
    def supported_features(self) -> LightEntityFeature:
        """Advertise the provisional effect command only when it is actionable."""
        features = LightEntityFeature.TRANSITION
        if self.effect_list:
            features |= LightEntityFeature.EFFECT
        return features

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Activate, forwarding supplied attributes over captured targets."""
        target: dict[str, Any] = {"state": "on"}
        if "brightness" in kwargs:
            target["brightness_pct"] = round(float(kwargs["brightness"]) * 100 / 255, 1)
        if self._activator_type != ACTIVATOR_TYPE_DIMMER:
            for key in (
                "color_temp_kelvin",
                "rgb_color",
                "hs_color",
                "xy_color",
                "effect",
            ):
                if key in kwargs:
                    target[key] = kwargs[key]
        await self.controller.async_activate(
            reason="Activator light command",
            transition=kwargs.get("transition"),
            context=self._context,
            source_kind="activator",
            command_target=target,
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn Off through normal activator rules."""
        await self.controller.async_turn_off(
            reason="Activator light turned off",
            transition=kwargs.get("transition"),
            context=self._context,
            source_kind="activator",
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose logical state without conflating it with the indicator."""
        return {
            "logical_active": self.controller.flags.activated,
            "profile": self.controller.active_profile,
            "last_reason": self.controller.flags.last_reason,
        }

"""Shared helpers for Home Assistant Activator capability surfaces."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Literal

from .const import (
    ACTIVATOR_TYPE_BULB,
    ACTIVATOR_TYPE_DIMMER,
    ACTIVATOR_TYPE_FULL,
    ACTIVATOR_TYPE_SHADE,
    ACTIVATOR_TYPE_SWITCH,
    ACTIVATOR_TYPES,
    CONF_ACTIVATOR_TYPE,
)

if TYPE_CHECKING:
    from .controller import RoomLightingController

ActivatorSurface = Literal["light", "cover", "switch", "button"]

_SURFACES: Final[dict[str, frozenset[ActivatorSurface]]] = {
    ACTIVATOR_TYPE_SWITCH: frozenset({"switch", "button"}),
    ACTIVATOR_TYPE_DIMMER: frozenset({"light", "button"}),
    ACTIVATOR_TYPE_BULB: frozenset({"light", "button"}),
    ACTIVATOR_TYPE_SHADE: frozenset({"cover", "button"}),
    # Hubitat's full Activator driver combines capabilities in one device.
    # Home Assistant represents those capabilities as separate domain entities.
    ACTIVATOR_TYPE_FULL: frozenset({"light", "cover", "switch", "button"}),
}


def configured_activator_type(controller: RoomLightingController) -> str:
    """Return a supported Activator type, retaining the legacy bulb default."""
    configured = str(
        controller.config["behavior"].get(CONF_ACTIVATOR_TYPE, ACTIVATOR_TYPE_BULB)
    )
    return configured if configured in ACTIVATOR_TYPES else ACTIVATOR_TYPE_BULB


def activator_has_surface(
    controller: RoomLightingController, surface: ActivatorSurface
) -> bool:
    """Return whether the selected Activator type exposes one HA domain surface."""
    return surface in _SURFACES[configured_activator_type(controller)]


def activator_surface_name(
    controller: RoomLightingController, suffix: str
) -> str | None:
    """Return only a facet role; the child device owns the configured name."""
    if configured_activator_type(controller) == ACTIVATOR_TYPE_FULL or suffix == "Push":
        return suffix
    return None

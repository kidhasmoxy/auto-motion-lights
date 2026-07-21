"""Shared entity metadata for Room Lighting."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .activator import configured_activator_type
from .const import CONF_ACTIVATOR_NAME, DOMAIN, VERSION
from .controller import RoomLightingController


def room_device_info(entry_id: str, controller: RoomLightingController) -> DeviceInfo:
    """Describe the virtual room controller shared by every room entity."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry_id)},
        name=controller.name,
        manufacturer="Room Lighting",
        model="Room controller",
        sw_version=VERSION,
        entry_type=DeviceEntryType.SERVICE,
    )


def activator_device_info(
    entry_id: str, controller: RoomLightingController
) -> DeviceInfo:
    """Describe the virtual Hubitat-style Activator child device."""
    name = controller.config["behavior"].get(CONF_ACTIVATOR_NAME)
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry_id}_activator")},
        name=str(name or f"{controller.name} Activator"),
        manufacturer="Room Lighting",
        model=f"{configured_activator_type(controller).title()} Activator",
        sw_version=VERSION,
        via_device=(DOMAIN, entry_id),
    )

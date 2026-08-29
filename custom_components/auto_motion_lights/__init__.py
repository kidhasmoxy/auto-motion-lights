"""Auto Motion Lights v2 integration with an ephemeral command pilot."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
from .http import (
    AutoMotionLightsCatalogView,
    AutoMotionLightsDeviceTriggersView,
    AutoMotionLightsEventsView,
    AutoMotionLightsPilotRuleView,
    AutoMotionLightsPilotView,
    AutoMotionLightsRulesView,
    AutoMotionLightsRuleValidateView,
    AutoMotionLightsSimulateView,
    AutoMotionLightsTriggerDevicesView,
)
from .runtime import AutoMotionLightsRuntime

PLATFORMS = [Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
_HTTP_REGISTERED = f"{__package__}_http_registered"


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reconcile the inert runtime and sensors after a subentry change."""

    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup(hass: HomeAssistant, _config: dict[str, object]) -> bool:
    """Set up the integration namespace."""

    if not hass.data.get(_HTTP_REGISTERED):
        hass.http.register_view(AutoMotionLightsCatalogView)
        hass.http.register_view(AutoMotionLightsTriggerDevicesView)
        hass.http.register_view(AutoMotionLightsDeviceTriggersView)
        hass.http.register_view(AutoMotionLightsEventsView)
        hass.http.register_view(AutoMotionLightsPilotView)
        hass.http.register_view(AutoMotionLightsPilotRuleView)
        hass.http.register_view(AutoMotionLightsRuleValidateView)
        hass.http.register_view(AutoMotionLightsRulesView)
        hass.http.register_view(AutoMotionLightsSimulateView)
        hass.data[_HTTP_REGISTERED] = True
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Load the reducer, default-unarmed command bridge, and status entities."""

    runtime = await AutoMotionLightsRuntime.async_from_entry(hass, entry)
    entry.runtime_data = runtime
    try:
        await runtime.async_start()
        entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        await runtime.async_stop()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Quiesce commands before unloading every status entity."""

    runtime: AutoMotionLightsRuntime = entry.runtime_data
    await runtime.async_disarm_pilot("entry_unload")
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await runtime.async_stop()
        await runtime.async_flush()
    return unloaded

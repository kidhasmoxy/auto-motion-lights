"""Workspace and per-rule status sensors for Auto Motion Lights."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import const
from .runtime import AutoMotionLightsRuntime, LiveShadowRule


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Expose the workspace immediately and one controller sensor per rule."""

    runtime: AutoMotionLightsRuntime = entry.runtime_data
    async_add_entities([AutoMotionLightsWorkspaceSensor(entry, runtime)])
    for rule in runtime.rules.values():
        async_add_entities(
            [AutoMotionLightsRuleSensor(entry, rule, runtime)],
            config_subentry_id=rule.subentry_id,
        )


class AutoMotionLightsWorkspaceSensor(SensorEntity):
    """Make the integration visible before the first rule is created."""

    _attr_has_entity_name = True
    _attr_name = "Status"
    _attr_icon = "mdi:motion-sensor"

    def __init__(self, entry: ConfigEntry, runtime: AutoMotionLightsRuntime) -> None:
        self._runtime = runtime
        self._attr_unique_id = f"{entry.entry_id}_workspace_status"
        self._attr_device_info = DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(const.DOMAIN, entry.entry_id)},
            name=const.NAME,
            manufacturer=const.NAME,
            model="Controller workspace",
            sw_version=const.VERSION,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._runtime.add_status_observer(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        status = self._runtime.control_status()
        if int(status["rule_count"]) == 0:
            return "ready"
        if bool(status["commands_enabled"]):
            return "active"
        return "disabled"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self._runtime.control_status())


class AutoMotionLightsRuleSensor(SensorEntity):
    """Expose one rule's runtime and command status."""

    _attr_has_entity_name = True
    _attr_name = "Controller status"
    _attr_icon = "mdi:motion-sensor"

    def __init__(
        self,
        entry: ConfigEntry,
        rule: LiveShadowRule,
        runtime: AutoMotionLightsRuntime,
    ) -> None:
        self._rule = rule
        self._runtime = runtime
        self._attr_unique_id = f"{rule.rule_id}_controller_status"
        self._attr_device_info = DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(const.DOMAIN, rule.rule_id)},
            name=str(rule.config[const.CONF_NAME]),
            manufacturer=const.NAME,
            model="Motion-light controller",
            sw_version=const.VERSION,
            via_device=(const.DOMAIN, entry.entry_id),
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._rule.add_observer(self._handle_update))
        self.async_on_remove(self._runtime.add_status_observer(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        if not self._rule.enabled:
            return "disabled"
        if self._rule.last_error:
            return "error"
        return "active"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        config = self._rule.config
        summary = self._rule.summary_payload()
        control = self._runtime.control_status()
        return {
            "rule_id": self._rule.rule_id,
            "enabled": self._rule.enabled,
            "commands_enabled": self._rule.enabled,
            "controlled_entities": list(config[const.CONF_CONTROLLED_ENTITIES]),
            "activation_means": sum(
                len(config[key])
                for key in (
                    const.CONF_ACTIVATION_MOTION_ENTITIES,
                    const.CONF_ACTIVATION_CONTACT_OPEN_ENTITIES,
                    const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES,
                    const.CONF_ACTIVATION_PRESENCE_ENTITIES,
                    const.CONF_ACTIVATION_SWITCH_ON_ENTITIES,
                    const.CONF_ACTIVATION_SWITCH_OFF_ENTITIES,
                    const.CONF_ACTIVATION_TRIGGERS,
                )
            ),
            "turn_off_means": sum(
                len(config[key])
                for key in (
                    const.CONF_TURN_OFF_MOTION_ENTITIES,
                    const.CONF_TURN_OFF_CONTACT_CLOSED_ENTITIES,
                    const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES,
                    const.CONF_TURN_OFF_PRESENCE_ENTITIES,
                    const.CONF_TURN_OFF_SWITCH_ON_ENTITIES,
                    const.CONF_TURN_OFF_SWITCH_OFF_ENTITIES,
                    const.CONF_TURN_OFF_TRIGGERS,
                )
            ),
            "timer_mode": summary["timer_mode"],
            "autonomous_timers": summary["autonomous_timers"],
            "total_records": summary["total_records"],
            "retained_records": summary["retained_records"],
            "last_sequence": summary["last_sequence"],
            "last_event_id": summary["last_event_id"],
            "last_observed_at": summary["last_observed_at"],
            "runtime_state": summary["runtime_state"],
            "error_count": summary["error_count"],
            "last_error": summary["last_error"],
            "workspace_command_count": control["command_count"],
            "workspace_last_command_at": control["last_command_at"],
        }

"""Shadow status sensors for Auto Motion Lights rules."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import const
from .runtime import AutoMotionLightsRuntime, LiveShadowRule, ShadowRule


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Expose one read-only shadow status sensor per configured rule."""

    runtime: AutoMotionLightsRuntime = entry.runtime_data
    for rule in runtime.rules.values():
        async_add_entities(
            [AutoMotionLightsShadowSensor(rule, runtime=runtime)],
            config_subentry_id=rule.subentry_id,
        )


class AutoMotionLightsShadowSensor(SensorEntity):
    """Expose reducer and guarded-pilot safety state in Home Assistant."""

    _attr_has_entity_name = True
    _attr_name = "Controller status"
    _attr_icon = "mdi:motion-sensor-off"

    def __init__(
        self,
        rule: ShadowRule | LiveShadowRule,
        *,
        runtime: AutoMotionLightsRuntime | None = None,
    ) -> None:
        self._live_rule = rule if isinstance(rule, LiveShadowRule) else None
        self._rule = rule.rule if self._live_rule is not None else rule
        self._runtime = runtime
        self._attr_unique_id = f"{rule.rule_id}_shadow_status"
        self._attr_device_info = DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(const.DOMAIN, rule.rule_id)},
            name=str(rule.config[const.CONF_NAME]),
            manufacturer="Auto Motion Lights",
            model="Shadow rule",
            sw_version=const.VERSION,
        )

    async def async_added_to_hass(self) -> None:
        """Refresh the entity after each retained live transition."""

        await super().async_added_to_hass()
        if self._live_rule is not None:
            self.async_on_remove(self._live_rule.add_observer(self._handle_update))
        if self._runtime is not None:
            self.async_on_remove(self._runtime.add_pilot_observer(self._handle_update))

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        if self._pilot_selected():
            return "command_pilot_armed"
        return "shadow_only"

    def _pilot_status(self) -> dict[str, object]:
        return self._runtime.pilot_status() if self._runtime is not None else {}

    def _pilot_selected(self, pilot: dict[str, object] | None = None) -> bool:
        current = pilot if pilot is not None else self._pilot_status()
        return (
            bool(current.get("armed")) and current.get("rule_id") == self._rule.rule_id
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        config = self._rule.config
        pilot = self._pilot_status()
        pilot_selected = self._pilot_selected(pilot)
        attributes: dict[str, Any] = {
            "rule_id": self._rule.rule_id,
            "commands_enabled": pilot_selected,
            "reducer_effects_suppressed": True,
            "command_pilot_armed": bool(pilot.get("armed")),
            "command_pilot_selected": pilot_selected,
            "command_pilot_rule_id": pilot.get("rule_id"),
            "command_pilot_expires_at": (
                pilot.get("expires_at") if pilot_selected else None
            ),
            "command_pilot_command_count": (
                pilot.get("command_count", 0) if pilot_selected else 0
            ),
            "command_pilot_last_error": pilot.get("last_error"),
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
        }
        if self._live_rule is not None:
            summary = self._live_rule.summary_payload()
            attributes.update(
                {
                    "timer_mode": summary["timer_mode"],
                    "autonomous_timers": summary["autonomous_timers"],
                    "total_records": summary["total_records"],
                    "retained_records": summary["retained_records"],
                    "dropped_records": summary["dropped_records"],
                    "last_sequence": summary["last_sequence"],
                    "last_event_id": summary["last_event_id"],
                    "last_observed_at": summary["last_observed_at"],
                    "runtime_state": summary["runtime_state"],
                    "effects_suppressed": True,
                }
            )
        return attributes

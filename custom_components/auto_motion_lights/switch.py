"""Per-rule enable switches for Auto Motion Lights."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import const
from .drafts import RuleDraftError, update_rule_subentry, validate_rule_draft
from .runtime import AutoMotionLightsRuntime, LiveShadowRule


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Expose a normal enable switch for every configured rule."""

    runtime: AutoMotionLightsRuntime = entry.runtime_data
    for rule in runtime.rules.values():
        async_add_entities(
            [AutoMotionLightsRuleSwitch(hass, entry, rule)],
            config_subentry_id=rule.subentry_id,
        )


class AutoMotionLightsRuleSwitch(SwitchEntity):
    """Enable or disable one persisted motion-light controller."""

    _attr_has_entity_name = True
    _attr_name = "Enabled"
    _attr_icon = "mdi:motion-sensor"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        rule: LiveShadowRule,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._rule = rule
        self._attr_unique_id = f"{rule.rule_id}_enabled"
        self._attr_device_info = DeviceInfo(
            entry_type=DeviceEntryType.SERVICE,
            identifiers={(const.DOMAIN, rule.rule_id)},
            name=str(rule.config[const.CONF_NAME]),
            manufacturer=const.NAME,
            model="Motion-light controller",
            sw_version=const.VERSION,
            via_device=(const.DOMAIN, entry.entry_id),
        )

    @property
    def is_on(self) -> bool:
        return self._rule.enabled

    async def async_turn_on(self, **_kwargs: object) -> None:
        await self._async_set_enabled(True)

    async def async_turn_off(self, **_kwargs: object) -> None:
        await self._async_set_enabled(False)

    async def _async_set_enabled(self, enabled: bool) -> None:
        subentry = self._entry.subentries.get(self._rule.subentry_id)
        if subentry is None:
            raise HomeAssistantError("The Auto Motion Lights rule no longer exists")
        draft = dict(self._rule.config)
        draft.pop(const.CONF_RULE_ID, None)
        draft.pop(const.CONF_DEVICE_ROWS, None)
        draft[const.CONF_ENABLED] = enabled
        try:
            validated = validate_rule_draft(
                self._hass,
                self._entry,
                draft,
                except_subentry_id=subentry.subentry_id,
            )
        except RuleDraftError as err:
            raise HomeAssistantError(str(err)) from err
        update_rule_subentry(self._hass, self._entry, subentry, validated.config)

"""Native, selector-first configuration flow for Auto Motion Lights v2."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any
from uuid import uuid4

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from . import const
from .drafts import RuleDraftError, validate_rule_draft
from .model import normalize_rule


def _entities(
    *,
    domains: Sequence[str] | None = None,
    device_classes: Sequence[str] | None = None,
    filters: Sequence[selector.EntityFilterSelectorConfig] | None = None,
    include_entities: Iterable[str] | None = None,
) -> selector.EntitySelector:
    """Build a reordered multi-entity selector with default capability filters."""

    entity_filter: selector.EntityFilterSelectorConfig = {}
    config: selector.EntitySelectorConfig = {"multiple": True, "reorder": True}
    if filters:
        config["filter"] = list(filters)
    else:
        if domains:
            entity_filter["domain"] = list(domains)
        if device_classes:
            entity_filter["device_class"] = list(device_classes)
    if entity_filter and not filters:
        config["filter"] = entity_filter
    if include_entities is not None:
        config["include_entities"] = list(include_entities)
    return selector.EntitySelector(config)


def _illuminance_threshold() -> selector.NumberSelector:
    """Return a nonnegative lux box; cross-field requirements validate later."""

    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=0,
            step=1,
            mode=selector.NumberSelectorMode.BOX,
            unit_of_measurement="lx",
        )
    )


def _origin_policy() -> selector.SelectSelector:
    """Return the explicit Hubitat-style event-origin policy selector."""

    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=const.ORIGIN_POLICIES,
            mode=selector.SelectSelectorMode.DROPDOWN,
            translation_key="origin_policy",
        )
    )


def _domains_are(values: Iterable[str], allowed: set[str]) -> bool:
    """Validate the stable domain boundary server-side as well as in the UI."""

    return all(
        isinstance(value, str) and "." in value and value.split(".", 1)[0] in allowed
        for value in values
    )


def _as_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def _scope_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(const.CONF_NAME): selector.TextSelector(),
            vol.Optional(const.CONF_AREA_IDS): selector.AreaSelector(
                selector.AreaSelectorConfig(multiple=True, reorder=True)
            ),
        }
    )


def _controlled_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(const.CONF_CONTROLLED_ENTITIES): _entities(
                domains=const.CONTROLLED_DOMAINS
            )
        }
    )


def _participation_schema(controlled: Sequence[str]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(const.CONF_ACTIVATE_ENTITIES): _entities(
                include_entities=controlled
            ),
            vol.Optional(const.CONF_OFF_ENTITIES): _entities(
                include_entities=controlled
            ),
            vol.Optional(const.CONF_FORCE_ENTITIES): _entities(
                include_entities=controlled
            ),
        }
    )


def _activation_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(const.CONF_ACTIVATION_MOTION_ENTITIES): _entities(
                domains=["binary_sensor"],
                device_classes=const.MOTION_DEVICE_CLASSES,
            ),
            vol.Optional(const.CONF_ACTIVATION_CONTACT_OPEN_ENTITIES): _entities(
                domains=["binary_sensor"],
                device_classes=const.CONTACT_DEVICE_CLASSES,
            ),
            vol.Optional(const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES): _entities(
                domains=["sensor"], device_classes=["illuminance"]
            ),
            vol.Optional(
                const.CONF_ACTIVATION_ILLUMINANCE_BELOW
            ): _illuminance_threshold(),
            vol.Optional(const.CONF_ACTIVATION_PRESENCE_ENTITIES): _entities(
                filters=[
                    {"domain": ["person", "device_tracker"]},
                    {
                        "domain": ["binary_sensor"],
                        "device_class": ["occupancy", "presence"],
                    },
                ]
            ),
            vol.Optional(const.CONF_ACTIVATION_SWITCH_ON_ENTITIES): _entities(
                domains=["switch", "input_boolean"]
            ),
            vol.Optional(const.CONF_ACTIVATION_SWITCH_OFF_ENTITIES): _entities(
                domains=["switch", "input_boolean"]
            ),
            vol.Optional(const.CONF_ACTIVATION_TRIGGERS): selector.TriggerSelector(),
            vol.Optional(
                const.CONF_ACTIVATION_DELAY, default={}
            ): selector.DurationSelector(
                selector.DurationSelectorConfig(enable_day=False, enable_second=True)
            ),
            vol.Optional(
                const.CONF_DO_NOT_ACTIVATE, default=False
            ): selector.BooleanSelector(),
        }
    )


def _turn_off_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(const.CONF_TURN_OFF_MOTION_ENTITIES): _entities(
                domains=["binary_sensor"],
                device_classes=const.MOTION_DEVICE_CLASSES,
            ),
            vol.Optional(const.CONF_TURN_OFF_CONTACT_CLOSED_ENTITIES): _entities(
                domains=["binary_sensor"],
                device_classes=const.CONTACT_DEVICE_CLASSES,
            ),
            vol.Optional(const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES): _entities(
                domains=["sensor"], device_classes=["illuminance"]
            ),
            vol.Optional(
                const.CONF_TURN_OFF_ILLUMINANCE_ABOVE
            ): _illuminance_threshold(),
            vol.Optional(const.CONF_TURN_OFF_PRESENCE_ENTITIES): _entities(
                filters=[
                    {"domain": ["person", "device_tracker"]},
                    {
                        "domain": ["binary_sensor"],
                        "device_class": ["occupancy", "presence"],
                    },
                ]
            ),
            vol.Optional(const.CONF_TURN_OFF_SWITCH_ON_ENTITIES): _entities(
                domains=["switch", "input_boolean"]
            ),
            vol.Optional(const.CONF_TURN_OFF_SWITCH_OFF_ENTITIES): _entities(
                domains=["switch", "input_boolean"]
            ),
            vol.Optional(const.CONF_TURN_OFF_TRIGGERS): selector.TriggerSelector(),
            vol.Optional(const.CONF_ALL_MOTION_STAY_ENTITIES): _entities(
                domains=["binary_sensor"],
                device_classes=const.MOTION_DEVICE_CLASSES,
            ),
            vol.Optional(const.CONF_MOTION_STAY, default={}): selector.DurationSelector(
                selector.DurationSelectorConfig(enable_day=False, enable_second=True)
            ),
            vol.Optional(
                const.CONF_ELAPSED_TURN_OFF, default={}
            ): selector.DurationSelector(
                selector.DurationSelectorConfig(enable_day=False, enable_second=True)
            ),
            vol.Optional(
                const.CONF_ELAPSED_FROM, default=const.ELAPSED_FROM_LAST
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=const.ELAPSED_FROM_OPTIONS,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    translation_key="elapsed_from",
                )
            ),
            vol.Optional(
                const.CONF_BLOCK_WHILE_STAYS_PENDING, default=False
            ): selector.BooleanSelector(),
            vol.Optional(
                const.CONF_BLOCK_WHILE_MOTION_ACTIVE, default=False
            ): selector.BooleanSelector(),
            vol.Optional(const.CONF_BLOCKING_MOTION_ENTITIES): _entities(
                domains=["binary_sensor"],
                device_classes=const.MOTION_DEVICE_CLASSES,
            ),
            vol.Optional(
                const.CONF_TURN_OFF_EVEN_IF_PARTIAL, default=False
            ): selector.BooleanSelector(),
            vol.Optional(const.CONF_TURN_OFF_BLOCK_ON_ENTITIES): _entities(
                domains=const.STATEFUL_DOMAINS
            ),
            vol.Optional(const.CONF_ALL_OFF_ENTITIES): _entities(
                domains=const.STATEFUL_DOMAINS
            ),
            vol.Required(
                const.CONF_TURN_OFF_DELAY, default={"minutes": 5}
            ): selector.DurationSelector(
                selector.DurationSelectorConfig(enable_day=False, enable_second=True)
            ),
        }
    )


def _provenance_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                const.CONF_ACTIVATION_SWITCH_ON_ORIGIN,
                default=const.ORIGIN_POLICY_ANY_EXTERNAL,
            ): _origin_policy(),
            vol.Required(
                const.CONF_ACTIVATION_SWITCH_OFF_ORIGIN,
                default=const.ORIGIN_POLICY_ANY_EXTERNAL,
            ): _origin_policy(),
            vol.Required(
                const.CONF_TURN_OFF_SWITCH_ON_ORIGIN,
                default=const.ORIGIN_POLICY_ANY_EXTERNAL,
            ): _origin_policy(),
            vol.Required(
                const.CONF_TURN_OFF_SWITCH_OFF_ORIGIN,
                default=const.ORIGIN_POLICY_ANY_EXTERNAL,
            ): _origin_policy(),
            vol.Required(
                const.CONF_MANUAL_OFF_ORIGIN,
                default=const.ORIGIN_POLICY_ANY_EXTERNAL,
            ): _origin_policy(),
            vol.Optional(
                const.CONF_MANUAL_OFF_LOCKOUT, default=False
            ): selector.BooleanSelector(),
            vol.Required(
                const.CONF_MANUAL_LEVEL_ORIGIN,
                default=const.ORIGIN_POLICY_ANY_EXTERNAL,
            ): _origin_policy(),
            vol.Optional(
                const.CONF_MANUAL_LEVEL_OVERRIDE, default=False
            ): selector.BooleanSelector(),
        }
    )


class AutoMotionLightsConfigFlow(ConfigFlow, domain=const.DOMAIN):
    """Create the singleton v2 application workspace."""

    VERSION = 1
    MINOR_VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if getattr(self, "handler", None) is not None and self._async_current_entries():
            return self.async_abort(reason="already_configured")
        if getattr(self, "handler", None) is not None:
            await self.async_set_unique_id(const.ROOT_UNIQUE_ID)
            self._abort_if_unique_id_configured()
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("create_workspace") is not True:
                errors["base"] = "workspace_confirmation_required"
            else:
                return self.async_create_entry(
                    title=const.NAME,
                    data={
                        const.CONF_SCHEMA_VERSION: const.SCHEMA_VERSION,
                        const.CONF_SHADOW_ONLY: True,
                        const.CONF_COMMANDS_ENABLED: False,
                    },
                )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "create_workspace", default=True
                    ): selector.BooleanSelector()
                }
            ),
            errors=errors,
        )

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, _config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {const.SUBENTRY_TYPE_RULE: RuleSubentryFlow}


class RuleSubentryFlow(ConfigSubentryFlow):
    """Build one complete, inert rule using native filtered selectors."""

    def __init__(self) -> None:
        self._draft: dict[str, Any] = {}

    @property
    def _is_reconfigure(self) -> bool:
        """Return whether this flow is editing an existing rule."""

        return self.source == SOURCE_RECONFIGURE

    def _schema_with_suggestions(
        self,
        schema: vol.Schema,
        user_input: dict[str, Any] | None = None,
    ) -> vol.Schema:
        """Prefill native selectors while retaining repair-lane entity IDs."""

        suggestions = user_input
        if suggestions is None and self._is_reconfigure:
            suggestions = self._draft
        return self.add_suggested_values_to_schema(schema, suggestions)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit an existing rule through Home Assistant's native selectors."""

        subentry = self._get_reconfigure_subentry()
        self._draft = normalize_rule(dict(subentry.data))
        return await self.async_step_user(user_input)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            name = str(user_input.get(const.CONF_NAME, "")).strip()
            if not name:
                errors[const.CONF_NAME] = "name_required"
            else:
                self._draft.update(user_input)
                self._draft[const.CONF_NAME] = name
                self._draft[const.CONF_AREA_IDS] = _as_list(
                    user_input.get(const.CONF_AREA_IDS)
                )
                return await self.async_step_controlled()
        return self.async_show_form(
            step_id="user",
            data_schema=self._schema_with_suggestions(_scope_schema(), user_input),
            errors=errors,
        )

    async def async_step_controlled(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            controlled = _as_list(user_input.get(const.CONF_CONTROLLED_ENTITIES))
            if not controlled:
                errors[const.CONF_CONTROLLED_ENTITIES] = "controlled_required"
            elif not _domains_are(controlled, set(const.CONTROLLED_DOMAINS)):
                errors[const.CONF_CONTROLLED_ENTITIES] = "unsupported_controlled"
            else:
                self._draft[const.CONF_CONTROLLED_ENTITIES] = controlled
                return await self.async_step_participation()
        return self.async_show_form(
            step_id="controlled",
            data_schema=self._schema_with_suggestions(_controlled_schema(), user_input),
            errors=errors,
        )

    async def async_step_participation(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        controlled = self._draft[const.CONF_CONTROLLED_ENTITIES]
        errors: dict[str, str] = {}
        if user_input is not None:
            submitted = {
                field: _as_list(user_input.get(field))
                for field in (
                    const.CONF_ACTIVATE_ENTITIES,
                    const.CONF_OFF_ENTITIES,
                    const.CONF_FORCE_ENTITIES,
                )
            }
            invalid = set().union(*map(set, submitted.values())) - set(controlled)
            if invalid:
                errors["base"] = "participation_outside_scope"
            else:
                self._draft.update(submitted)
                return await self.async_step_activation()
        return self.async_show_form(
            step_id="participation",
            data_schema=self._schema_with_suggestions(
                _participation_schema(controlled), user_input
            ),
            errors=errors,
        )

    async def async_step_activation(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is not None:
            self._draft.update(user_input)
            return await self.async_step_turn_off()
        return self.async_show_form(
            step_id="activation",
            data_schema=self._schema_with_suggestions(_activation_schema(), user_input),
        )

    async def async_step_turn_off(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is not None:
            self._draft.update(user_input)
            return await self.async_step_provenance()
        return self.async_show_form(
            step_id="turn_off",
            data_schema=self._schema_with_suggestions(_turn_off_schema(), user_input),
        )

    async def async_step_provenance(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._draft.update(user_input)
            if self._is_reconfigure:
                subentry = self._get_reconfigure_subentry()
                rule_id = str(
                    self._draft.get(const.CONF_RULE_ID)
                    or subentry.unique_id
                    or uuid4().hex
                )
            else:
                rule_id = uuid4().hex
            submitted = dict(self._draft)
            submitted.pop(const.CONF_RULE_ID, None)
            submitted.pop(const.CONF_DEVICE_ROWS, None)
            try:
                validated = validate_rule_draft(
                    self.hass,
                    self._get_entry(),
                    submitted,
                    except_subentry_id=(
                        self._get_reconfigure_subentry().subentry_id
                        if self._is_reconfigure
                        else None
                    ),
                )
            except RuleDraftError:
                errors["base"] = "invalid_rule"
            else:
                config = validated.config
                config[const.CONF_RULE_ID] = rule_id
                if self._is_reconfigure:
                    return self.async_update_and_abort(
                        self._get_entry(),
                        self._get_reconfigure_subentry(),
                        title=config[const.CONF_NAME],
                        unique_id=rule_id,
                        data=config,
                    )
                return self.async_create_entry(
                    title=config[const.CONF_NAME],
                    unique_id=rule_id,
                    data=config,
                )
        return self.async_show_form(
            step_id="provenance",
            data_schema=self._schema_with_suggestions(_provenance_schema(), user_input),
            errors=errors,
        )

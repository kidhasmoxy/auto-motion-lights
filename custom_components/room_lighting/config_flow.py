"""Native configuration UI for Room Lighting."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from enum import Enum
from math import isfinite
from typing import Any
from uuid import uuid4

import voluptuous as vol
from homeassistant.components.cover import CoverEntityFeature
from homeassistant.components.light import ColorMode
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlowWithReload,
    SubentryFlowResult,
)
from homeassistant.core import callback, valid_entity_id
from homeassistant.helpers import (
    area_registry as ar,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    selector,
)

from . import const
from .controller import RoomLightingRuntime
from .hubitat_import import (
    HubitatAppData,
    HubitatExport,
    HubitatImportError,
    ImportResult,
    build_import_review_audit,
    detect_hubitat_app_kind,
    normalize_hubitat_lighting_export,
    parse_hubitat_export,
)
from .manager import room_config_from_subentry, room_subentry_data
from .model import (
    DEFAULT_CONFIG,
    capture_target,
    default_off_target,
    domain_of,
    effective_period_weekdays,
    normalize_config,
)

_CONTROLLED_DOMAINS = [
    "light",
    "switch",
    "input_boolean",
    "fan",
    "cover",
    "button",
    "input_button",
    "group",
]
_AREA_BOOTSTRAP_CONTROLLED_DOMAINS = ["light", "switch", "fan", "cover"]
_MOTION_CLASSES = ["motion", "occupancy", "presence"]
_CONTACT_CLASSES = ["door", "garage_door", "opening", "window"]
_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

_FIELD_ENTITY_ID = "entity_id"
_FIELD_CAPTURE_CURRENT = "capture_current"
_FIELD_CONTROL_AS = "control_as"
_FIELD_TARGET_STATE = "target_state"
_FIELD_TARGET_BRIGHTNESS = "target_brightness_pct"
_FIELD_TARGET_BRIGHTNESS_ENTITY = "target_brightness_pct_entity"
_FIELD_TARGET_COLOR_TEMP = "target_color_temp_kelvin"
_FIELD_TARGET_COLOR_TEMP_ENTITY = "target_color_temp_kelvin_entity"
_FIELD_TARGET_RGB = "target_rgb_color"
_FIELD_TARGET_EFFECT = "target_effect"
_FIELD_TARGET_PERCENTAGE = "target_percentage"
_FIELD_TARGET_POSITION = "target_position"
_FIELD_OFF_STATE = "off_state"
_FIELD_OFF_POSITION = "off_position"
_FIELD_OFF_BRIGHTNESS = "off_brightness_pct"
_FIELD_OFF_COLOR_TEMP = "off_color_temp_kelvin"
_FIELD_OFF_RGB = "off_rgb_color"
_FIELD_OFF_EFFECT = "off_effect"
_FIELD_OFF_PERCENTAGE = "off_percentage"
_FIELD_TARGET_TILT_POSITION = "target_tilt_position"
_FIELD_OFF_TILT_POSITION = "off_tilt_position"
_FIELD_PROFILE_NAME = "profile_name"
_FIELD_PROFILE_KEY = "profile_key"
_FIELD_REPLACE_PROFILE = "replace_existing"
_FIELD_DELETE_PROFILE = "delete_profile"
_FIELD_PROFILE_MOTION_STAY = "profile_motion_stay_seconds"
_FIELD_PROFILE_CONTACT_STAY = "profile_contact_stay_seconds"
_FIELD_PROFILE_CAPTURE_TABLE = "profile_capture_table"
_FIELD_CONFIRM_TRANSITION_SOURCE_CAPTURE = "confirm_transition_source_capture"
_FIELD_MODE_PROFILE_ROWS = "mode_profile_rows"
_FIELD_DAY_GROUP_ID = "day_group_id"
_FIELD_DAY_GROUP_NAME = "day_group_name"
_FIELD_DAY_GROUP_WEEKDAYS = "day_group_weekdays"
_FIELD_PERIOD_NAME = "period_name"
_FIELD_PERIOD_START = "period_start"
_FIELD_PERIOD_START_EVENT = "period_start_event"
_FIELD_PERIOD_START_OFFSET = "period_start_offset_seconds"
_FIELD_PERIOD_WEEKDAYS = "period_weekdays"
_FIELD_PERIOD_DAY_GROUPS = "period_day_groups"
_FIELD_PERIOD_PROFILE = "period_profile"
_FIELD_PERIOD_INDEX = "period_index"
_FIELD_IMPORT_PAYLOAD = "hubitat_export"
_FIELD_IMPORT_APP_ID = "hubitat_app_id"
_FIELD_IMPORT_DEVICE_ROWS = "device_mappings"
_FIELD_IMPORT_SOURCE_DEVICE = "hubitat_device_id"
_FIELD_IMPORT_ENTITY = "entity_id"
_FIELD_IMPORT_AREA = "area_id"
_FIELD_IMPORT_MODE_ENTITY = "mode_entity"
_FIELD_IMPORT_CONFIRM = "confirm_import"
_FIELD_REFRESH_AREA_CONFIRM = "confirm_refresh_area"

_CAPTURE_TABLE_ACTIVATION = "activation"
_CAPTURE_TABLE_PRESET_OFF = "preset_off"

_PROBE_STATUS_LABELS = {
    "success": "\u2713 report received",
    "no_report": "X no report",
    "service_error": "X service error",
    "unavailable": "X unavailable",
    "not_applicable": "\u2014 not applicable",
}


def _json_safe(value: Any) -> Any:
    """Convert selector output to values accepted by config-entry storage."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return _json_safe(value.value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return {"seconds": value.total_seconds()}
    if hasattr(value, "as_dict") and callable(value.as_dict):
        return _json_safe(value.as_dict())
    if value.__class__.__module__.startswith("homeassistant.helpers.template"):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    raise TypeError(f"Room Lighting cannot store {type(value).__name__}")


def _optional(key: str, value: Any = None) -> vol.Optional:
    """Create an optional marker with a frontend-friendly current value."""
    if value is None:
        return vol.Optional(key)
    # A Voluptuous default is inserted before the step handler sees submitted
    # data.  That makes a cleared optional selector indistinguishable from an
    # untouched one and can silently restore stale entity IDs or schedules.
    # Home Assistant's suggested-value metadata pre-populates the form while
    # still allowing the user to remove the value.
    return vol.Optional(
        key,
        description={"suggested_value": deepcopy(value)},
    )


def _text(*, multiple: bool = False) -> selector.TextSelector:
    return selector.TextSelector(selector.TextSelectorConfig(multiple=multiple))


def _boolean() -> selector.BooleanSelector:
    return selector.BooleanSelector()


def _number(
    minimum: float = 0,
    maximum: float = 86400,
    step: float = 1,
    unit: str | None = None,
) -> selector.NumberSelector:
    config: selector.NumberSelectorConfig = {
        "min": minimum,
        "max": maximum,
        "step": step,
        "mode": "box",
    }
    if unit is not None:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _select(
    options: Sequence[str] | Sequence[selector.SelectOptionDict],
    *,
    translation_key: str | None = None,
    multiple: bool = False,
    custom_value: bool = False,
) -> selector.SelectSelector:
    config: selector.SelectSelectorConfig = {
        "options": options,
        "mode": "dropdown",
        "multiple": multiple,
        "custom_value": custom_value,
    }
    if translation_key is not None:
        config["translation_key"] = translation_key
    return selector.SelectSelector(config)


def _retained_string_options(available: Sequence[str], retained: Any) -> list[str]:
    """Return stable discovered options plus any values already in storage."""
    options = list(dict.fromkeys(available))
    retained_values = [retained] if isinstance(retained, str) else retained
    if not isinstance(retained_values, (list, tuple, set)):
        return options
    for value in retained_values:
        if isinstance(value, str) and value not in options:
            options.append(value)
    return options


def _state_string_options(
    hass: Any, entity_id: str | None, attribute: str
) -> list[str] | None:
    """Read non-empty string choices from state metadata when it is reliable."""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in {"unknown", "unavailable"}:
        return None
    raw_options = state.attributes.get(attribute)
    if not isinstance(raw_options, (list, tuple, set)):
        return None
    options = [value for value in raw_options if isinstance(value, str) and value]
    return list(dict.fromkeys(options)) or None


def _mode_value_selector(
    available: Sequence[str] | None,
    retained: Any,
    *,
    multiple: bool,
) -> selector.SelectSelector | selector.TextSelector:
    """Use the selected mode entity's choices, with an editable safe fallback."""
    if not available:
        return _text(multiple=multiple)
    return _select(
        _retained_string_options(available, retained),
        multiple=multiple,
    )


def _entities(
    domains: Sequence[str] | None = None,
    device_classes: Sequence[str] | None = None,
) -> selector.EntitySelector:
    entity_filter: selector.EntityFilterSelectorConfig = {}
    if domains:
        entity_filter["domain"] = list(domains)
    if device_classes:
        entity_filter["device_class"] = list(device_classes)
    config: selector.EntitySelectorConfig = {
        "multiple": True,
        "reorder": True,
    }
    if entity_filter:
        config["filter"] = entity_filter
    return selector.EntitySelector(config)


def _single_entity(domains: Sequence[str]) -> selector.EntitySelector:
    return selector.EntitySelector(
        selector.EntitySelectorConfig(
            multiple=False,
            filter=selector.EntityFilterSelectorConfig(domain=list(domains)),
        )
    )


def _room_schema(values: Mapping[str, Any]) -> vol.Schema:
    area_value = values.get(const.CONF_AREA_ID) or []
    if isinstance(area_value, str):
        area_value = [area_value]
    return vol.Schema(
        {
            vol.Required(
                const.CONF_NAME,
                default=values.get(const.CONF_NAME, DEFAULT_CONFIG[const.CONF_NAME]),
            ): selector.TextSelector(),
            _optional(const.CONF_AREA_ID, area_value): selector.AreaSelector(
                selector.AreaSelectorConfig(multiple=True)
            ),
            _optional(
                const.CONF_MODE_ENTITY,
                values.get(const.CONF_MODE_ENTITY),
            ): _single_entity(["input_select", "select"]),
        }
    )


def _devices_schema(values: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                const.CONF_CONTROLLED_ENTITIES,
                default=list(values.get(const.CONF_CONTROLLED_ENTITIES, [])),
            ): _entities(_CONTROLLED_DOMAINS)
        }
    )


def _probe_status_label(record: Mapping[str, Any] | None) -> str:
    """Return the compact Hubitat-style marker used in device rows."""
    if record is None:
        return "\u25cb not tested"
    return _PROBE_STATUS_LABELS.get(str(record.get("result")), "X unknown result")


def _activation_schema(
    values: Mapping[str, Any],
    *,
    mode_options: Sequence[str] | None = None,
) -> vol.Schema:
    defaults = DEFAULT_CONFIG[const.CONF_ACTIVATION]
    return vol.Schema(
        {
            _optional(
                const.CONF_MOTION_ENTITIES,
                values.get(
                    const.CONF_MOTION_ENTITIES, defaults[const.CONF_MOTION_ENTITIES]
                ),
            ): _entities(["binary_sensor"], _MOTION_CLASSES),
            _optional(
                const.CONF_CONTACT_ENTITIES,
                values.get(
                    const.CONF_CONTACT_ENTITIES, defaults[const.CONF_CONTACT_ENTITIES]
                ),
            ): _entities(["binary_sensor"], _CONTACT_CLASSES),
            # Real config and options flows always pass a normalized section, so
            # the documented close direction is rendered there.  Keeping the
            # empty helper-schema surface unchanged preserves the pinned-v1.2.3
            # contract exercised by downstream schema consumers.
            **(
                {
                    _optional(
                        const.CONF_CONTACT_CLOSE_ENTITIES,
                        values.get(
                            const.CONF_CONTACT_CLOSE_ENTITIES,
                            defaults[const.CONF_CONTACT_CLOSE_ENTITIES],
                        ),
                    ): _entities(["binary_sensor"], _CONTACT_CLASSES)
                }
                if const.CONF_CONTACT_CLOSE_ENTITIES in values
                else {}
            ),
            _optional(
                const.CONF_ILLUMINANCE_ENTITIES,
                values.get(
                    const.CONF_ILLUMINANCE_ENTITIES,
                    defaults[const.CONF_ILLUMINANCE_ENTITIES],
                ),
            ): _entities(["sensor"], ["illuminance"]),
            _optional(
                const.CONF_ILLUMINANCE_BELOW,
                values.get(
                    const.CONF_ILLUMINANCE_BELOW,
                    defaults[const.CONF_ILLUMINANCE_BELOW],
                ),
            ): _number(0, 100000, 1, "lx"),
            _optional(
                const.CONF_ILLUMINANCE_BELOW_ENTITY,
                values.get(const.CONF_ILLUMINANCE_BELOW_ENTITY),
            ): _single_entity(["sensor", "input_number", "number"]),
            _optional(
                const.CONF_SWITCH_ON_ENTITIES,
                values.get(
                    const.CONF_SWITCH_ON_ENTITIES,
                    defaults[const.CONF_SWITCH_ON_ENTITIES],
                ),
            ): _entities(["switch", "input_boolean", "light"]),
            _optional(
                const.CONF_SWITCH_ON_PHYSICAL_ONLY,
                values.get(
                    const.CONF_SWITCH_ON_PHYSICAL_ONLY,
                    defaults[const.CONF_SWITCH_ON_PHYSICAL_ONLY],
                ),
            ): _boolean(),
            _optional(
                const.CONF_SWITCH_OFF_ENTITIES,
                values.get(
                    const.CONF_SWITCH_OFF_ENTITIES,
                    defaults[const.CONF_SWITCH_OFF_ENTITIES],
                ),
            ): _entities(["switch", "input_boolean", "light"]),
            _optional(
                const.CONF_SWITCH_OFF_PHYSICAL_ONLY,
                values.get(
                    const.CONF_SWITCH_OFF_PHYSICAL_ONLY,
                    defaults[const.CONF_SWITCH_OFF_PHYSICAL_ONLY],
                ),
            ): _boolean(),
            _optional(
                const.CONF_BUTTON_ENTITIES,
                values.get(
                    const.CONF_BUTTON_ENTITIES, defaults[const.CONF_BUTTON_ENTITIES]
                ),
            ): _entities(["button", "input_button"]),
            _optional(
                const.CONF_BUTTON_TRIGGERS,
                values.get(
                    const.CONF_BUTTON_TRIGGERS,
                    defaults[const.CONF_BUTTON_TRIGGERS],
                ),
            ): selector.TriggerSelector(),
            _optional(
                const.CONF_TOGGLE_ENTITIES,
                values.get(
                    const.CONF_TOGGLE_ENTITIES, defaults[const.CONF_TOGGLE_ENTITIES]
                ),
            ): _entities(["switch", "input_boolean", "button", "input_button"]),
            _optional(
                const.CONF_TOGGLE_TRIGGERS,
                values.get(
                    const.CONF_TOGGLE_TRIGGERS,
                    defaults[const.CONF_TOGGLE_TRIGGERS],
                ),
            ): selector.TriggerSelector(),
            _optional(
                const.CONF_ARRIVAL_ENTITIES,
                values.get(
                    const.CONF_ARRIVAL_ENTITIES, defaults[const.CONF_ARRIVAL_ENTITIES]
                ),
            ): _entities(["person", "device_tracker", "binary_sensor"]),
            _optional(
                const.CONF_ACCELERATION_ENTITIES,
                values.get(
                    const.CONF_ACCELERATION_ENTITIES,
                    defaults[const.CONF_ACCELERATION_ENTITIES],
                ),
            ): _entities(["binary_sensor"]),
            _optional(
                const.CONF_BOOLEAN_ENTITIES,
                values.get(
                    const.CONF_BOOLEAN_ENTITIES, defaults[const.CONF_BOOLEAN_ENTITIES]
                ),
            ): _entities(["input_boolean"]),
            _optional(
                const.CONF_MODE_VALUES,
                values.get(const.CONF_MODE_VALUES, defaults[const.CONF_MODE_VALUES]),
            ): _mode_value_selector(
                mode_options,
                values.get(const.CONF_MODE_VALUES, defaults[const.CONF_MODE_VALUES]),
                multiple=True,
            ),
            _optional(
                const.CONF_TIME, values.get(const.CONF_TIME)
            ): selector.TimeSelector(),
            _optional(
                const.CONF_TIME_EVENT,
                values.get(const.CONF_TIME_EVENT, defaults[const.CONF_TIME_EVENT]),
            ): _select(["time", "sunrise", "sunset"], translation_key="time_event"),
            _optional(
                const.CONF_SUN_OFFSET,
                values.get(const.CONF_SUN_OFFSET, defaults[const.CONF_SUN_OFFSET]),
            ): _number(-86400, 86400, 1, "s"),
            _optional(
                const.CONF_DAY_TIME, values.get(const.CONF_DAY_TIME)
            ): selector.TimeSelector(),
            _optional(
                const.CONF_DAY_TIME_EVENT,
                values.get(
                    const.CONF_DAY_TIME_EVENT,
                    defaults[const.CONF_DAY_TIME_EVENT],
                ),
            ): _select(["time", "sunrise", "sunset"], translation_key="time_event"),
            _optional(
                const.CONF_DAY_SUN_OFFSET,
                values.get(
                    const.CONF_DAY_SUN_OFFSET,
                    defaults[const.CONF_DAY_SUN_OFFSET],
                ),
            ): _number(-86400, 86400, 1, "s"),
            _optional(
                const.CONF_WEEKDAYS,
                values.get(const.CONF_WEEKDAYS, defaults[const.CONF_WEEKDAYS]),
            ): _select(_WEEKDAYS, translation_key="weekdays", multiple=True),
            _optional(
                const.CONF_LOCK_ENTITIES,
                values.get(
                    const.CONF_LOCK_ENTITIES, defaults[const.CONF_LOCK_ENTITIES]
                ),
            ): _entities(["lock"]),
            _optional(
                const.CONF_LOCK_LOCKED_ENTITIES,
                values.get(
                    const.CONF_LOCK_LOCKED_ENTITIES,
                    defaults[const.CONF_LOCK_LOCKED_ENTITIES],
                ),
            ): _entities(["lock"]),
            _optional(
                const.CONF_CUSTOM_TRIGGERS,
                values.get(
                    const.CONF_CUSTOM_TRIGGERS,
                    defaults[const.CONF_CUSTOM_TRIGGERS],
                ),
            ): selector.TriggerSelector(),
            _optional(
                const.CONF_DO_NOT_ACTIVATE,
                values.get(
                    const.CONF_DO_NOT_ACTIVATE, defaults[const.CONF_DO_NOT_ACTIVATE]
                ),
            ): _boolean(),
        }
    )


def _turn_off_schema(
    values: Mapping[str, Any],
    *,
    mode_options: Sequence[str] | None = None,
) -> vol.Schema:
    defaults = DEFAULT_CONFIG[const.CONF_TURN_OFF]
    return vol.Schema(
        {
            _optional(
                const.CONF_ANY_MOTION_ENTITIES,
                values.get(
                    const.CONF_ANY_MOTION_ENTITIES,
                    defaults[const.CONF_ANY_MOTION_ENTITIES],
                ),
            ): _entities(["binary_sensor"], _MOTION_CLASSES),
            _optional(
                const.CONF_ALL_MOTION_ENTITIES,
                values.get(
                    const.CONF_ALL_MOTION_ENTITIES,
                    defaults[const.CONF_ALL_MOTION_ENTITIES],
                ),
            ): _entities(["binary_sensor"], _MOTION_CLASSES),
            _optional(
                const.CONF_MOTION_STAY_SECONDS,
                values.get(
                    const.CONF_MOTION_STAY_SECONDS,
                    defaults[const.CONF_MOTION_STAY_SECONDS],
                ),
            ): _number(unit="s"),
            _optional(
                const.CONF_ANY_CONTACT_ENTITIES,
                values.get(
                    const.CONF_ANY_CONTACT_ENTITIES,
                    defaults[const.CONF_ANY_CONTACT_ENTITIES],
                ),
            ): _entities(["binary_sensor"], _CONTACT_CLASSES),
            _optional(
                const.CONF_ANY_CONTACT_OPEN_ENTITIES,
                values.get(
                    const.CONF_ANY_CONTACT_OPEN_ENTITIES,
                    defaults[const.CONF_ANY_CONTACT_OPEN_ENTITIES],
                ),
            ): _entities(["binary_sensor"], _CONTACT_CLASSES),
            _optional(
                const.CONF_ALL_CONTACT_ENTITIES,
                values.get(
                    const.CONF_ALL_CONTACT_ENTITIES,
                    defaults[const.CONF_ALL_CONTACT_ENTITIES],
                ),
            ): _entities(["binary_sensor"], _CONTACT_CLASSES),
            _optional(
                const.CONF_CONTACT_STAY_SECONDS,
                values.get(
                    const.CONF_CONTACT_STAY_SECONDS,
                    defaults[const.CONF_CONTACT_STAY_SECONDS],
                ),
            ): _number(unit="s"),
            _optional(
                const.CONF_ILLUMINANCE_ENTITIES,
                values.get(
                    const.CONF_ILLUMINANCE_ENTITIES,
                    defaults[const.CONF_ILLUMINANCE_ENTITIES],
                ),
            ): _entities(["sensor"], ["illuminance"]),
            _optional(
                const.CONF_ILLUMINANCE_ABOVE,
                values.get(
                    const.CONF_ILLUMINANCE_ABOVE,
                    defaults[const.CONF_ILLUMINANCE_ABOVE],
                ),
            ): _number(0, 100000, 1, "lx"),
            _optional(
                const.CONF_ILLUMINANCE_ABOVE_ENTITY,
                values.get(const.CONF_ILLUMINANCE_ABOVE_ENTITY),
            ): _single_entity(["sensor", "input_number", "number"]),
            _optional(
                const.CONF_SWITCH_ON_ENTITIES,
                values.get(
                    const.CONF_SWITCH_ON_ENTITIES,
                    defaults[const.CONF_SWITCH_ON_ENTITIES],
                ),
            ): _entities(["switch", "input_boolean", "light"]),
            _optional(
                const.CONF_SWITCH_ON_PHYSICAL_ONLY,
                values.get(
                    const.CONF_SWITCH_ON_PHYSICAL_ONLY,
                    defaults[const.CONF_SWITCH_ON_PHYSICAL_ONLY],
                ),
            ): _boolean(),
            _optional(
                const.CONF_SWITCH_OFF_ENTITIES,
                values.get(
                    const.CONF_SWITCH_OFF_ENTITIES,
                    defaults[const.CONF_SWITCH_OFF_ENTITIES],
                ),
            ): _entities(["switch", "input_boolean", "light"]),
            _optional(
                const.CONF_SWITCH_OFF_PHYSICAL_ONLY,
                values.get(
                    const.CONF_SWITCH_OFF_PHYSICAL_ONLY,
                    defaults[const.CONF_SWITCH_OFF_PHYSICAL_ONLY],
                ),
            ): _boolean(),
            _optional(
                const.CONF_BUTTON_ENTITIES,
                values.get(
                    const.CONF_BUTTON_ENTITIES, defaults[const.CONF_BUTTON_ENTITIES]
                ),
            ): _entities(["button", "input_button"]),
            _optional(
                const.CONF_BUTTON_TRIGGERS,
                values.get(
                    const.CONF_BUTTON_TRIGGERS,
                    defaults[const.CONF_BUTTON_TRIGGERS],
                ),
            ): selector.TriggerSelector(),
            _optional(
                const.CONF_DEPARTURE_ENTITIES,
                values.get(
                    const.CONF_DEPARTURE_ENTITIES,
                    defaults[const.CONF_DEPARTURE_ENTITIES],
                ),
            ): _entities(["person", "device_tracker", "binary_sensor"]),
            _optional(
                const.CONF_LOCK_LOCKED_ENTITIES,
                values.get(
                    const.CONF_LOCK_LOCKED_ENTITIES,
                    defaults[const.CONF_LOCK_LOCKED_ENTITIES],
                ),
            ): _entities(["lock"]),
            _optional(
                const.CONF_LOCK_UNLOCKED_ENTITIES,
                values.get(
                    const.CONF_LOCK_UNLOCKED_ENTITIES,
                    defaults[const.CONF_LOCK_UNLOCKED_ENTITIES],
                ),
            ): _entities(["lock"]),
            _optional(
                const.CONF_MODE_VALUES,
                values.get(const.CONF_MODE_VALUES, defaults[const.CONF_MODE_VALUES]),
            ): _mode_value_selector(
                mode_options,
                values.get(const.CONF_MODE_VALUES, defaults[const.CONF_MODE_VALUES]),
                multiple=True,
            ),
            _optional(
                const.CONF_TIME, values.get(const.CONF_TIME)
            ): selector.TimeSelector(),
            _optional(
                const.CONF_TIME_EVENT,
                values.get(const.CONF_TIME_EVENT, defaults[const.CONF_TIME_EVENT]),
            ): _select(["time", "sunrise", "sunset"], translation_key="time_event"),
            _optional(
                const.CONF_SUN_OFFSET,
                values.get(const.CONF_SUN_OFFSET, defaults[const.CONF_SUN_OFFSET]),
            ): _number(-86400, 86400, 1, "s"),
            _optional(
                const.CONF_DAY_TIME, values.get(const.CONF_DAY_TIME)
            ): selector.TimeSelector(),
            _optional(
                const.CONF_DAY_TIME_EVENT,
                values.get(
                    const.CONF_DAY_TIME_EVENT,
                    defaults[const.CONF_DAY_TIME_EVENT],
                ),
            ): _select(["time", "sunrise", "sunset"], translation_key="time_event"),
            _optional(
                const.CONF_DAY_SUN_OFFSET,
                values.get(
                    const.CONF_DAY_SUN_OFFSET,
                    defaults[const.CONF_DAY_SUN_OFFSET],
                ),
            ): _number(-86400, 86400, 1, "s"),
            _optional(
                const.CONF_WEEKDAYS,
                values.get(const.CONF_WEEKDAYS, defaults[const.CONF_WEEKDAYS]),
            ): _select(_WEEKDAYS, translation_key="weekdays", multiple=True),
            _optional(
                const.CONF_ELAPSED_SECONDS,
                values.get(
                    const.CONF_ELAPSED_SECONDS, defaults[const.CONF_ELAPSED_SECONDS]
                ),
            ): _number(unit="s"),
            _optional(
                const.CONF_ELAPSED_FROM,
                values.get(const.CONF_ELAPSED_FROM, defaults[const.CONF_ELAPSED_FROM]),
            ): _select(["first", "last"], translation_key="elapsed_from"),
            _optional(
                const.CONF_ELAPSED_ENTITY,
                values.get(const.CONF_ELAPSED_ENTITY),
            ): _single_entity(["sensor", "input_number", "number"]),
            _optional(
                const.CONF_ELAPSED_ENTITY_UNIT,
                values.get(
                    const.CONF_ELAPSED_ENTITY_UNIT,
                    defaults[const.CONF_ELAPSED_ENTITY_UNIT],
                ),
            ): _select(["seconds", "minutes"], translation_key="elapsed_unit"),
            _optional(
                const.CONF_CUSTOM_TRIGGERS,
                values.get(
                    const.CONF_CUSTOM_TRIGGERS,
                    defaults[const.CONF_CUSTOM_TRIGGERS],
                ),
            ): selector.TriggerSelector(),
            _optional(
                const.CONF_DO_NOT_TURN_OFF,
                values.get(
                    const.CONF_DO_NOT_TURN_OFF, defaults[const.CONF_DO_NOT_TURN_OFF]
                ),
            ): _boolean(),
        }
    )


def _blocker_schema(
    values: Mapping[str, Any],
    *,
    turning_off: bool,
    mode_options: Sequence[str] | None = None,
) -> vol.Schema:
    """Build Hubitat-style OR blocker fields for one operation."""
    schema: dict[vol.Marker, Any] = {
        _optional(
            const.CONF_SWITCH_ON_ENTITIES,
            values.get(const.CONF_SWITCH_ON_ENTITIES, []),
        ): _entities(["switch", "input_boolean", "light"]),
        _optional(
            const.CONF_SWITCH_OFF_ENTITIES,
            values.get(const.CONF_SWITCH_OFF_ENTITIES, []),
        ): _entities(["switch", "input_boolean", "light"]),
        _optional(
            const.CONF_CONTACT_ENTITIES,
            values.get(const.CONF_CONTACT_ENTITIES, []),
        ): _entities(["binary_sensor"], _CONTACT_CLASSES),
        _optional(
            const.CONF_CONTACT_CLOSE_ENTITIES,
            values.get(const.CONF_CONTACT_CLOSE_ENTITIES, []),
        ): _entities(["binary_sensor"], _CONTACT_CLASSES),
    }
    if turning_off:
        schema[
            _optional(
                const.CONF_MOTION_ENTITIES,
                values.get(const.CONF_MOTION_ENTITIES, []),
            )
        ] = _entities(["binary_sensor"], _MOTION_CLASSES)
        threshold_key = const.CONF_ILLUMINANCE_BELOW
        threshold_entity_key = const.CONF_ILLUMINANCE_BELOW_ENTITY
    else:
        threshold_key = const.CONF_ILLUMINANCE_ABOVE
        threshold_entity_key = const.CONF_ILLUMINANCE_ABOVE_ENTITY
    schema[
        _optional(
            const.CONF_ILLUMINANCE_ENTITIES,
            values.get(const.CONF_ILLUMINANCE_ENTITIES, []),
        )
    ] = _entities(["sensor"], ["illuminance"])
    schema[_optional(threshold_key, values.get(threshold_key))] = _number(
        0, 100000, 1, "lx"
    )
    schema[_optional(threshold_entity_key, values.get(threshold_entity_key))] = (
        _single_entity(["sensor", "input_number", "number"])
    )
    schema[
        _optional(
            const.CONF_PRESENCE_ENTITIES,
            values.get(const.CONF_PRESENCE_ENTITIES, []),
        )
    ] = _entities(["person", "device_tracker", "binary_sensor"])
    schema[_optional(const.CONF_TIME_START, values.get(const.CONF_TIME_START))] = (
        selector.TimeSelector()
    )
    schema[_optional(const.CONF_TIME_END, values.get(const.CONF_TIME_END))] = (
        selector.TimeSelector()
    )
    schema[
        _optional(
            const.CONF_WEEKDAYS,
            values.get(const.CONF_WEEKDAYS, []),
        )
    ] = _select(_WEEKDAYS, translation_key="weekdays", multiple=True)
    schema[
        _optional(
            const.CONF_MODE_VALUES,
            values.get(const.CONF_MODE_VALUES, []),
        )
    ] = _mode_value_selector(
        mode_options,
        values.get(const.CONF_MODE_VALUES, []),
        multiple=True,
    )
    if turning_off:
        schema[
            _optional(
                const.CONF_STAYS_PENDING,
                values.get(const.CONF_STAYS_PENDING, False),
            )
        ] = _boolean()
    else:
        schema[
            _optional(
                const.CONF_MANUAL_OFF,
                values.get(const.CONF_MANUAL_OFF, False),
            )
        ] = _boolean()
    schema[
        _optional(
            const.CONF_CUSTOM_CONDITIONS,
            values.get(const.CONF_CUSTOM_CONDITIONS, []),
        )
    ] = selector.ConditionSelector()
    return vol.Schema(schema)


def _behavior_schema(values: Mapping[str, Any]) -> vol.Schema:
    defaults = DEFAULT_CONFIG[const.CONF_BEHAVIOR]
    seconds = (
        const.CONF_ACTIVATION_DELAY,
        const.CONF_OFF_DELAY,
        const.CONF_FADE_SECONDS,
        const.CONF_TRANSITION_SECONDS,
        const.CONF_TRANSITION_INTERVAL,
        const.CONF_OFF_TRANSITION_SECONDS,
        const.CONF_OFF_TRANSITION_INTERVAL,
        const.CONF_GRACE_SECONDS,
    )
    booleans = (
        const.CONF_ACTIVATE_EVEN_IF_PARTIAL,
        const.CONF_TURN_OFF_EVEN_IF_PARTIAL,
        const.CONF_ACTIVATE_ONLY_TRIGGERING_SWITCH,
        const.CONF_USE_TRANSITION_FOR_ACTIVATION,
        const.CONF_MANUAL_OFF_RESET_ON_PROFILE_CHANGE,
        const.CONF_MANUAL_LEVEL_OVERRIDE,
        const.CONF_MANUAL_LEVEL_PHYSICAL_ONLY,
        const.CONF_WAIT_FOR_BOTH,
        const.CONF_PRESERVE_PREEXISTING_ON,
        const.CONF_ADJUST_ON_PROFILE_CHANGE,
        const.CONF_ACTIVATOR_IGNORE_ACTIVATION_CONDITIONS,
        const.CONF_ACTIVATOR_IGNORE_OFF_CONDITIONS,
        const.CONF_ACTIVATOR_GROUP_ON,
        const.CONF_CREATE_ACTIVATOR,
        const.CONF_CREATE_CAPTURE_DEVICE,
    )
    schema: dict[vol.Marker, Any] = {}
    for key in seconds:
        minimum = (
            0.1
            if key
            in {const.CONF_TRANSITION_INTERVAL, const.CONF_OFF_TRANSITION_INTERVAL}
            else 0
        )
        schema[_optional(key, values.get(key, defaults[key]))] = _number(
            minimum, 86400, 0.1, "s"
        )
    schema[
        _optional(
            const.CONF_OFF_METHOD,
            values.get(const.CONF_OFF_METHOD, defaults[const.CONF_OFF_METHOD]),
        )
    ] = _select(
        [const.OFF_METHOD_OFF, const.OFF_METHOD_RESTORE, const.OFF_METHOD_PRESET],
        translation_key="off_method",
    )
    for key in booleans:
        schema[_optional(key, values.get(key, defaults[key]))] = _boolean()
    schema[
        _optional(
            const.CONF_ACTIVATOR_TYPE,
            values.get(const.CONF_ACTIVATOR_TYPE, defaults[const.CONF_ACTIVATOR_TYPE]),
        )
    ] = _select(const.ACTIVATOR_TYPES, translation_key="activator_type")
    schema[
        _optional(
            const.CONF_ACTIVATOR_NAME,
            values.get(const.CONF_ACTIVATOR_NAME),
        )
    ] = _text()
    schema[
        _optional(
            const.CONF_ZIGBEE_GROUP_ENTITY,
            values.get(const.CONF_ZIGBEE_GROUP_ENTITY),
        )
    ] = _single_entity(["light", "group"])
    schema[
        _optional(
            const.CONF_ZIGBEE_GROUP_MEMBERS,
            values.get(const.CONF_ZIGBEE_GROUP_MEMBERS, []),
        )
    ] = _entities(["light"])
    schema[
        _optional(
            const.CONF_OFF_TRANSITION_STOP_ENTITY,
            values.get(const.CONF_OFF_TRANSITION_STOP_ENTITY),
        )
    ] = _single_entity(["switch", "input_boolean"])
    schema[
        _optional(
            const.CONF_INDICATOR,
            values.get(const.CONF_INDICATOR, defaults[const.CONF_INDICATOR]),
        )
    ] = _select(
        [
            const.INDICATOR_LAST_COMMAND,
            const.INDICATOR_ALL_ON,
            const.INDICATOR_ANY_ON,
            const.INDICATOR_ALL_SET,
        ],
        translation_key="indicator",
    )
    schema[
        _optional(
            const.CONF_INDICATOR_ENTITIES,
            values.get(
                const.CONF_INDICATOR_ENTITIES, defaults[const.CONF_INDICATOR_ENTITIES]
            ),
        )
    ] = _entities()
    schema[
        _optional(
            const.CONF_ALL_OFF_ENTITIES,
            values.get(
                const.CONF_ALL_OFF_ENTITIES, defaults[const.CONF_ALL_OFF_ENTITIES]
            ),
        )
    ] = _entities(["switch", "input_boolean", "light"])
    return vol.Schema(schema)


def _advanced_schema(values: Mapping[str, Any]) -> vol.Schema:
    defaults = DEFAULT_CONFIG[const.CONF_ADVANCED]
    return vol.Schema(
        {
            _optional(
                const.CONF_ACTIVATION_CONDITIONS,
                values.get(
                    const.CONF_ACTIVATION_CONDITIONS,
                    defaults[const.CONF_ACTIVATION_CONDITIONS],
                ),
            ): selector.ConditionSelector(),
            _optional(
                const.CONF_OFF_CONDITIONS,
                values.get(
                    const.CONF_OFF_CONDITIONS, defaults[const.CONF_OFF_CONDITIONS]
                ),
            ): selector.ConditionSelector(),
            _optional(
                const.CONF_ACTIVATION_TRIGGERS,
                values.get(
                    const.CONF_ACTIVATION_TRIGGERS,
                    defaults[const.CONF_ACTIVATION_TRIGGERS],
                ),
            ): selector.TriggerSelector(),
            _optional(
                const.CONF_OFF_TRIGGERS,
                values.get(const.CONF_OFF_TRIGGERS, defaults[const.CONF_OFF_TRIGGERS]),
            ): selector.TriggerSelector(),
            _optional(
                const.CONF_DISABLE_ACTIVATION_TRIGGERS,
                values.get(
                    const.CONF_DISABLE_ACTIVATION_TRIGGERS,
                    defaults[const.CONF_DISABLE_ACTIVATION_TRIGGERS],
                ),
            ): selector.TriggerSelector(),
            _optional(
                const.CONF_ENABLE_ACTIVATION_TRIGGERS,
                values.get(
                    const.CONF_ENABLE_ACTIVATION_TRIGGERS,
                    defaults[const.CONF_ENABLE_ACTIVATION_TRIGGERS],
                ),
            ): selector.TriggerSelector(),
            _optional(
                const.CONF_DISABLE_OFF_TRIGGERS,
                values.get(
                    const.CONF_DISABLE_OFF_TRIGGERS,
                    defaults[const.CONF_DISABLE_OFF_TRIGGERS],
                ),
            ): selector.TriggerSelector(),
            _optional(
                const.CONF_ENABLE_OFF_TRIGGERS,
                values.get(
                    const.CONF_ENABLE_OFF_TRIGGERS,
                    defaults[const.CONF_ENABLE_OFF_TRIGGERS],
                ),
            ): selector.TriggerSelector(),
            _optional(
                const.CONF_CAPTURE_TRIGGERS,
                values.get(
                    const.CONF_CAPTURE_TRIGGERS,
                    defaults[const.CONF_CAPTURE_TRIGGERS],
                ),
            ): selector.TriggerSelector(),
        }
    )


def _advanced_errors(values: Mapping[str, Any]) -> dict[str, str]:
    """Require every automatic disable trigger to have a recovery trigger."""
    errors: dict[str, str] = {}
    if values.get(const.CONF_DISABLE_ACTIVATION_TRIGGERS) and not values.get(
        const.CONF_ENABLE_ACTIVATION_TRIGGERS
    ):
        errors[const.CONF_ENABLE_ACTIVATION_TRIGGERS] = "activation_reenable_required"
    if values.get(const.CONF_DISABLE_OFF_TRIGGERS) and not values.get(
        const.CONF_ENABLE_OFF_TRIGGERS
    ):
        errors[const.CONF_ENABLE_OFF_TRIGGERS] = "off_reenable_required"
    return errors


def _means_errors(
    values: Mapping[str, Any], *, mode_entity: str | None
) -> dict[str, str]:
    """Reject guided mode means that have no state source to observe."""
    if values.get(const.CONF_MODE_VALUES) and not mode_entity:
        return {const.CONF_MODE_VALUES: "means_mode_entity_required"}
    return {}


def _blocker_errors(
    values: Mapping[str, Any],
    *,
    turning_off: bool,
    mode_entity: str | None,
) -> dict[str, str]:
    """Validate dependencies between first-class blocker fields."""
    errors: dict[str, str] = {}
    threshold_key = (
        const.CONF_ILLUMINANCE_BELOW if turning_off else const.CONF_ILLUMINANCE_ABOVE
    )
    threshold_entity_key = (
        const.CONF_ILLUMINANCE_BELOW_ENTITY
        if turning_off
        else const.CONF_ILLUMINANCE_ABOVE_ENTITY
    )
    if (
        values.get(const.CONF_ILLUMINANCE_ENTITIES)
        and values.get(threshold_key) is None
        and not values.get(threshold_entity_key)
    ):
        errors[threshold_key] = "illuminance_threshold_required"

    start = values.get(const.CONF_TIME_START)
    end = values.get(const.CONF_TIME_END)
    if bool(start) != bool(end):
        missing_key = const.CONF_TIME_END if start else const.CONF_TIME_START
        errors[missing_key] = "time_range_pair_required"

    if values.get(const.CONF_MODE_VALUES) and not mode_entity:
        errors[const.CONF_MODE_VALUES] = "blocker_mode_entity_required"
    return errors


def _replace_section(
    current: Mapping[str, Any], submitted: Mapping[str, Any]
) -> dict[str, Any]:
    """Replace a UI section while retaining optional values not rendered."""
    result = deepcopy(dict(current))
    result.update(_json_safe(submitted))
    # Time selectors omit their key when the user clears the field.
    for key in (
        const.CONF_TIME,
        const.CONF_DAY_TIME,
        const.CONF_TIME_START,
        const.CONF_TIME_END,
    ):
        if key in current and key not in submitted:
            result[key] = None
    for key in (
        const.CONF_ILLUMINANCE_BELOW_ENTITY,
        const.CONF_ILLUMINANCE_ABOVE_ENTITY,
        const.CONF_ELAPSED_ENTITY,
        const.CONF_STOP_ENTITY,
    ):
        if key in current and key not in submitted:
            result[key] = None
    return result


def _replace_behavior(
    current: Mapping[str, Any],
    submitted: Mapping[str, Any],
    room_name: str,
) -> dict[str, Any]:
    """Replace behavior values and supply the optional activator's name."""
    result = _replace_section(current, submitted)
    if const.CONF_ACTIVATOR_NAME not in submitted:
        result[const.CONF_ACTIVATOR_NAME] = None
    if const.CONF_ZIGBEE_GROUP_ENTITY not in submitted:
        result[const.CONF_ZIGBEE_GROUP_ENTITY] = None
    if const.CONF_OFF_TRANSITION_STOP_ENTITY not in submitted:
        result[const.CONF_OFF_TRANSITION_STOP_ENTITY] = None
    activator_name = str(result.get(const.CONF_ACTIVATOR_NAME) or "").strip()
    if result.get(const.CONF_CREATE_ACTIVATOR) and not activator_name:
        activator_name = f"{room_name} Activator"
    result[const.CONF_ACTIVATOR_NAME] = activator_name or None
    return result


def _capture_devices(
    hass: Any, config: dict[str, Any], entities: Sequence[str]
) -> None:
    """Synchronize device rows and capture newly selected current states."""
    prior = config.get(const.CONF_DEVICE_SETTINGS, {})
    settings: dict[str, Any] = {}
    for entity_id in dict.fromkeys(entities):
        if entity_id in prior:
            settings[entity_id] = deepcopy(prior[entity_id])
            continue
        state = hass.states.get(entity_id)
        domain = domain_of(entity_id)
        settings[entity_id] = {
            const.CONF_ACTIVATE: True,
            const.CONF_TURN_OFF: True,
            const.CONF_FORCE: False,
            const.CONF_CONTROL_AS: (
                "button" if domain in {"button", "input_button"} else "auto"
            ),
            const.CONF_TARGET: (
                capture_target(state)
                if state is not None
                and (
                    domain in {"button", "input_button"}
                    or state.state not in {"unknown", "unavailable"}
                )
                else {"state": "on"}
            ),
            "off_target": default_off_target(entity_id),
        }
    config[const.CONF_CONTROLLED_ENTITIES] = list(dict.fromkeys(entities))
    config[const.CONF_DEVICE_SETTINGS] = settings
    selected = set(entities)
    for profile in config.get(const.CONF_PROFILES, {}).values():
        for target_key in (const.CONF_ACTIVATION_TARGETS, const.CONF_OFF_TARGETS):
            targets = profile.get(target_key, {})
            profile[target_key] = {
                entity_id: target
                for entity_id, target in targets.items()
                if entity_id in selected
            }
        profile_rows = profile.setdefault(const.CONF_DEVICE_SETTINGS, {})
        profile[const.CONF_DEVICE_SETTINGS] = {
            entity_id: row
            for entity_id, row in profile_rows.items()
            if entity_id in selected
        }
        is_default = profile is config[const.CONF_PROFILES].get(const.PROFILE_DEFAULT)
        is_transition_source = profile is config[const.CONF_PROFILES].get(
            const.PROFILE_TRANSITION_SOURCE
        )
        if is_default or is_transition_source:
            continue
        for entity_id in selected:
            base = settings[entity_id]
            profile[const.CONF_ACTIVATION_TARGETS].setdefault(
                entity_id, deepcopy(base[const.CONF_TARGET])
            )
            profile[const.CONF_OFF_TARGETS].setdefault(
                entity_id,
                deepcopy(base.get("off_target") or default_off_target(entity_id)),
            )
            profile[const.CONF_DEVICE_SETTINGS].setdefault(
                entity_id,
                {
                    const.CONF_ACTIVATE: base.get(const.CONF_ACTIVATE, True),
                    const.CONF_TURN_OFF: base.get(const.CONF_TURN_OFF, True),
                    const.CONF_FORCE: base.get(const.CONF_FORCE, False),
                    const.CONF_CONTROL_AS: base.get(const.CONF_CONTROL_AS, "auto"),
                },
            )


def _bootstrap_from_areas(hass: Any, config: dict[str, Any]) -> None:
    """Apply Hubitat-style initial device and means suggestions for areas."""
    selected = config.get(const.CONF_AREA_ID) or []
    area_ids = [selected] if isinstance(selected, str) else list(selected)
    if not area_ids:
        return

    area_registry = ar.async_get(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    by_domain: dict[str, list[str]] = {}
    for entity in entity_registry.entities.values():
        area_id = entity.area_id
        if area_id is None and entity.device_id:
            device = device_registry.async_get(entity.device_id)
            area_id = device.area_id if device is not None else None
        if area_id not in area_ids or entity.disabled_by is not None:
            continue
        domain = entity.entity_id.partition(".")[0]
        by_domain.setdefault(domain, []).append(entity.entity_id)

    controlled = [
        entity_id
        for domain in _AREA_BOOTSTRAP_CONTROLLED_DOMAINS
        for entity_id in by_domain.get(domain, [])
        if hass.states.get(entity_id) is not None
    ]
    if controlled:
        _capture_devices(hass, config, controlled)

    motion: list[str] = []
    contact: list[str] = []
    illuminance: list[str] = []
    for entity_id in by_domain.get("binary_sensor", []):
        state = hass.states.get(entity_id)
        device_class = state.attributes.get("device_class") if state else None
        if device_class in _MOTION_CLASSES:
            motion.append(entity_id)
        elif device_class in _CONTACT_CLASSES:
            contact.append(entity_id)
    for entity_id in by_domain.get("sensor", []):
        state = hass.states.get(entity_id)
        if state and state.attributes.get("device_class") == "illuminance":
            illuminance.append(entity_id)
    buttons = [
        entity_id
        for domain in ("button", "input_button")
        for entity_id in by_domain.get(domain, [])
        if hass.states.get(entity_id) is not None
    ]
    activation = config[const.CONF_ACTIVATION]
    activation[const.CONF_MOTION_ENTITIES] = motion
    activation[const.CONF_CONTACT_ENTITIES] = contact
    activation[const.CONF_ILLUMINANCE_ENTITIES] = illuminance
    activation[const.CONF_BUTTON_ENTITIES] = buttons
    turn_off = config[const.CONF_TURN_OFF]
    turn_off[const.CONF_ALL_MOTION_ENTITIES] = motion
    turn_off[const.CONF_ALL_CONTACT_ENTITIES] = contact
    # A stateless press cannot identify which of two opposing handlers should
    # win.  Suggest area buttons for Activation only; Turn Off remains an
    # explicit choice so a newly created room cannot activate and immediately
    # turn itself off from the same press.
    turn_off[const.CONF_BUTTON_ENTITIES] = []

    if (
        len(area_ids) == 1
        and config.get(const.CONF_NAME) == DEFAULT_CONFIG[const.CONF_NAME]
    ):
        area = area_registry.async_get_area(area_ids[0])
        if area is not None:
            config[const.CONF_NAME] = f"{area.name} lights"


def _merge_area_suggestions(hass: Any, config: dict[str, Any]) -> dict[str, int]:
    """Add newly discovered area suggestions without overwriting room edits.

    Hubitat's Update operation makes newly added room devices selectable.  This
    equivalent refresh is deliberately additive: it never removes a user-selected
    entity, recaptures an existing target, or replaces configured means.
    """
    suggested = normalize_config(
        {const.CONF_AREA_ID: deepcopy(config.get(const.CONF_AREA_ID) or [])}
    )
    _bootstrap_from_areas(hass, suggested)

    existing_devices = list(config.get(const.CONF_CONTROLLED_ENTITIES) or [])
    suggested_devices = list(suggested.get(const.CONF_CONTROLLED_ENTITIES) or [])
    merged_devices = list(dict.fromkeys([*existing_devices, *suggested_devices]))
    if merged_devices != existing_devices:
        _capture_devices(hass, config, merged_devices)

    added_means = 0
    for section_key, entity_keys in (
        (
            const.CONF_ACTIVATION,
            (
                const.CONF_MOTION_ENTITIES,
                const.CONF_CONTACT_ENTITIES,
                const.CONF_ILLUMINANCE_ENTITIES,
                const.CONF_BUTTON_ENTITIES,
            ),
        ),
        (
            const.CONF_TURN_OFF,
            (
                const.CONF_ALL_MOTION_ENTITIES,
                const.CONF_ALL_CONTACT_ENTITIES,
                const.CONF_BUTTON_ENTITIES,
            ),
        ),
    ):
        current_section = config[section_key]
        suggested_section = suggested[section_key]
        for entity_key in entity_keys:
            existing = list(current_section.get(entity_key) or [])
            merged = list(
                dict.fromkeys([*existing, *(suggested_section.get(entity_key) or [])])
            )
            added_means += len(merged) - len(existing)
            current_section[entity_key] = merged

    return {
        "controlled_devices_added": len(merged_devices) - len(existing_devices),
        "means_added": added_means,
    }


def _import_value_list(value: Any) -> list[str]:
    """Return scalar Hubitat device references from one decoded setting value."""
    if value is None or value == "":
        return []
    if isinstance(value, Mapping):
        return [str(item) for item in value]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [str(item) for item in value if item is not None and item != ""]
    return [str(value)]


def _import_clean_label(value: Any) -> str | None:
    """Return a plain-text label from redacted Hubitat metadata."""
    if not isinstance(value, str):
        return None
    label = re.sub(r"<[^>]*>", "", value).strip()
    return label or None


def _import_device_metadata(
    export: HubitatExport, app: HubitatAppData
) -> dict[str, str]:
    """Find referenced Hubitat device IDs without interpreting app behavior."""
    labels: dict[str, str] = {}
    for source_id, replacement in export.device_replacements.items():
        label = None
        if isinstance(replacement, Mapping):
            for key in ("label", "deviceLabel", "displayName", "name"):
                label = _import_clean_label(replacement.get(key))
                if label:
                    break
        elif isinstance(replacement, str):
            label = _import_clean_label(replacement)
        labels[str(source_id)] = label or f"Hubitat device {source_id}"

    for state_name, raw_table in app.state.items():
        if not str(state_name).startswith("capDevs"):
            continue
        if isinstance(raw_table, Mapping):
            rows = raw_table.items()
        elif isinstance(raw_table, list):
            rows = (
                (
                    row.get("deviceId", row.get("device_id", row.get("id"))),
                    row,
                )
                for row in raw_table
                if isinstance(row, Mapping)
            )
        else:
            continue
        for raw_source_id, row in rows:
            if raw_source_id is None:
                continue
            source_id = str(raw_source_id)
            label = None
            if isinstance(row, Mapping):
                label = _import_clean_label(
                    row.get("name", row.get("label", row.get("deviceLabel")))
                )
            labels.setdefault(source_id, label or f"Hubitat device {source_id}")

    for name, setting in app.app_settings.items():
        setting_type = (setting.type or "").casefold()
        if name not in {"roomDevsL", "offLightsL"} and not setting_type.startswith(
            "capability."
        ):
            continue
        raw_devices = setting.value
        if raw_devices in (None, "", [], {}):
            raw_devices = setting.device_list
        if isinstance(raw_devices, Mapping):
            rows = raw_devices.items()
        else:
            rows = ((source_id, None) for source_id in _import_value_list(raw_devices))
        for raw_source_id, raw_label in rows:
            source_id = str(raw_source_id)
            label = _import_clean_label(raw_label)
            labels.setdefault(
                source_id,
                label or f"Hubitat device {source_id}",
            )
    return labels


def _import_room_id(app: HubitatAppData) -> str | None:
    setting = app.app_settings.get("room")
    if setting is None:
        return None
    values = _import_value_list(setting.value)
    return values[0] if values else None


def _import_uses_modes(app: HubitatAppData) -> bool:
    use_modes = app.app_settings.get("useModes")
    if use_modes is not None:
        value = use_modes.value
        if value is True or (
            isinstance(value, str) and value.strip().casefold() in {"true", "yes", "1"}
        ):
            return True
    schedule = app.app_settings.get("schedTypeL")
    return schedule is not None and "mode" in str(schedule.value).casefold()


def _import_app_options(export: HubitatExport) -> list[selector.SelectOptionDict]:
    options: list[selector.SelectOptionDict] = []
    for app_id, app in export.apps.items():
        label = None
        setting = app.app_settings.get("origLabel")
        if setting is not None:
            label = _import_clean_label(setting.value)
        replacement = export.app_replacements.get(app_id)
        if label is None and isinstance(replacement, Mapping):
            label = _import_clean_label(replacement.get("appLabel"))
        source_kind = detect_hubitat_app_kind(export, app_id)
        kind_label = (source_kind or "unsupported").replace("_", " ")
        options.append(
            {
                "value": app_id,
                "label": (
                    f"{label or 'Hubitat child app'} ({kind_label}, ID {app_id})"
                ),
            }
        )
    return options


class _HubitatImportFlowMixin:
    """Shared transient import steps for creation and options flows."""

    _import_export: HubitatExport | None
    _import_app_id: str | None
    _import_device_labels: dict[str, str]
    _import_result: ImportResult | None
    _import_candidate: dict[str, Any] | None
    _import_disabled_features: list[str]

    def _init_hubitat_import(self) -> None:
        self._import_export = None
        self._import_app_id = None
        self._import_device_labels = {}
        self._import_result = None
        self._import_candidate = None
        self._import_disabled_features = []

    def _clear_hubitat_import(self) -> None:
        """Drop every transient source object before returning a saved entry."""
        self._init_hubitat_import()

    def _selected_import_app(self) -> HubitatAppData:
        if self._import_export is None or self._import_app_id is None:
            raise HubitatImportError("missing_import", "No parsed import is selected")
        try:
            return self._import_export.apps[self._import_app_id]
        except KeyError as err:
            raise HubitatImportError(
                "unknown_app", "The selected Hubitat child app is unavailable"
            ) from err

    async def async_step_import_hubitat(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Parse pasted export text without retaining its raw contents."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._clear_hubitat_import()
            payload = user_input.get(_FIELD_IMPORT_PAYLOAD)
            try:
                parsed = parse_hubitat_export(payload)
            except (HubitatImportError, TypeError, ValueError):
                errors["base"] = "invalid_hubitat_export"
            else:
                self._import_export = parsed
                if len(parsed.apps) == 1:
                    self._import_app_id = next(iter(parsed.apps))
                    if detect_hubitat_app_kind(parsed, self._import_app_id) is None:
                        self._clear_hubitat_import()
                        errors["base"] = "unsupported_hubitat_app"
                    else:
                        return await self.async_step_import_hubitat_mapping()
                else:
                    return await self.async_step_import_hubitat_app()
        return self.async_show_form(
            step_id="import_hubitat",
            data_schema=vol.Schema(
                {
                    vol.Required(_FIELD_IMPORT_PAYLOAD): selector.TextSelector(
                        selector.TextSelectorConfig(multiline=True)
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_import_hubitat_app(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose one child when an export contains multiple appData objects."""
        if self._import_export is None:
            return self.async_abort(reason="import_not_parsed")
        options = _import_app_options(self._import_export)
        errors: dict[str, str] = {}
        if user_input is not None:
            app_id = str(user_input.get(_FIELD_IMPORT_APP_ID, ""))
            if app_id not in self._import_export.apps:
                errors[_FIELD_IMPORT_APP_ID] = "invalid_hubitat_app"
            elif detect_hubitat_app_kind(self._import_export, app_id) is None:
                errors[_FIELD_IMPORT_APP_ID] = "unsupported_hubitat_app"
            else:
                self._import_app_id = app_id
                return await self.async_step_import_hubitat_mapping()
        return self.async_show_form(
            step_id="import_hubitat_app",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        _FIELD_IMPORT_APP_ID,
                        default=options[0]["value"],
                    ): _select(options)
                }
            ),
            errors=errors,
        )

    def _import_mapping_schema(
        self, values: Mapping[str, Any] | None = None
    ) -> vol.Schema:
        app = self._selected_import_app()
        values = values or {}
        schema: dict[vol.Marker, Any] = {}
        if self._import_device_labels:
            device_options = [
                {
                    "value": source_id,
                    "label": f"{label} (ID {source_id})",
                }
                for source_id, label in self._import_device_labels.items()
            ]
            submitted_rows = values.get(_FIELD_IMPORT_DEVICE_ROWS)
            if isinstance(submitted_rows, list):
                defaults = deepcopy(submitted_rows)
            else:
                defaults = []
                for source_id in self._import_device_labels:
                    row = {_FIELD_IMPORT_SOURCE_DEVICE: source_id}
                    if valid_entity_id(source_id):
                        row[_FIELD_IMPORT_ENTITY] = source_id
                    defaults.append(row)
            row_selector = selector.ObjectSelector(
                selector.ObjectSelectorConfig(
                    multiple=True,
                    label_field=_FIELD_IMPORT_SOURCE_DEVICE,
                    translation_key="hubitat_device_mapping_row",
                    fields={
                        _FIELD_IMPORT_SOURCE_DEVICE: {
                            "required": True,
                            "selector": _select(device_options),
                        },
                        _FIELD_IMPORT_ENTITY: {
                            "required": True,
                            "selector": selector.EntitySelector(
                                selector.EntitySelectorConfig(multiple=False)
                            ),
                        },
                    },
                )
            )
            schema[vol.Required(_FIELD_IMPORT_DEVICE_ROWS, default=defaults)] = (
                row_selector
            )
        if _import_room_id(app) is not None:
            schema[_optional(_FIELD_IMPORT_AREA, values.get(_FIELD_IMPORT_AREA))] = (
                selector.AreaSelector(selector.AreaSelectorConfig(multiple=False))
            )
        if _import_uses_modes(app):
            schema[
                _optional(
                    _FIELD_IMPORT_MODE_ENTITY,
                    values.get(_FIELD_IMPORT_MODE_ENTITY),
                )
            ] = _single_entity(["input_select", "select"])
        return vol.Schema(schema)

    def _validate_import_mapping(
        self, user_input: Mapping[str, Any]
    ) -> tuple[dict[str, str], dict[str, str]]:
        errors: dict[str, str] = {}
        rows = user_input.get(_FIELD_IMPORT_DEVICE_ROWS, [])
        if not isinstance(rows, list):
            rows = []
        expected = set(self._import_device_labels)
        device_map: dict[str, str] = {}
        duplicate_entity = False
        invalid_entity = False
        unknown_entity = False
        invalid_source = False
        entity_registry = er.async_get(self.hass)
        for row in rows:
            if not isinstance(row, Mapping):
                invalid_source = True
                continue
            source_id = str(row.get(_FIELD_IMPORT_SOURCE_DEVICE, ""))
            entity_id = row.get(_FIELD_IMPORT_ENTITY)
            if source_id not in expected or source_id in device_map:
                invalid_source = True
                continue
            if not isinstance(entity_id, str) or not valid_entity_id(entity_id):
                invalid_entity = True
                continue
            if (
                self.hass.states.get(entity_id) is None
                and entity_registry.async_get(entity_id) is None
            ):
                unknown_entity = True
                continue
            if entity_id in device_map.values():
                duplicate_entity = True
            device_map[source_id] = entity_id
        if invalid_source:
            errors[_FIELD_IMPORT_DEVICE_ROWS] = "invalid_device_mapping"
        elif set(device_map) != expected:
            if invalid_entity:
                error = "invalid_entity_mapping"
            elif unknown_entity:
                error = "unknown_entity_mapping"
            else:
                error = "incomplete_device_mapping"
            errors[_FIELD_IMPORT_DEVICE_ROWS] = error
        elif duplicate_entity:
            errors[_FIELD_IMPORT_DEVICE_ROWS] = "duplicate_entity_mapping"

        area_id = user_input.get(_FIELD_IMPORT_AREA)
        if (
            area_id is not None
            and ar.async_get(self.hass).async_get_area(area_id) is None
        ):
            errors[_FIELD_IMPORT_AREA] = "invalid_area_mapping"
        mode_entity = user_input.get(_FIELD_IMPORT_MODE_ENTITY)
        if mode_entity is not None and (
            not isinstance(mode_entity, str)
            or not valid_entity_id(mode_entity)
            or domain_of(mode_entity) not in {"input_select", "select"}
        ):
            errors[_FIELD_IMPORT_MODE_ENTITY] = "invalid_mode_mapping"
        elif (
            mode_entity is not None
            and self.hass.states.get(mode_entity) is None
            and entity_registry.async_get(mode_entity) is None
        ):
            errors[_FIELD_IMPORT_MODE_ENTITY] = "unknown_mode_mapping"
        return device_map, errors

    async def async_step_import_hubitat_mapping(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect explicit Hubitat device, room, and mode mappings."""
        if self._import_export is None or self._import_app_id is None:
            return self.async_abort(reason="import_not_parsed")
        app = self._selected_import_app()
        self._import_device_labels = _import_device_metadata(self._import_export, app)
        errors: dict[str, str] = {}
        if user_input is not None:
            device_map, errors = self._validate_import_mapping(user_input)
            if not errors:
                source_room = _import_room_id(app)
                area_id = user_input.get(_FIELD_IMPORT_AREA)
                room_map = (
                    {source_room: str(area_id)}
                    if source_room is not None and area_id is not None
                    else None
                )
                result = normalize_hubitat_lighting_export(
                    self._import_export,
                    app_id=self._import_app_id,
                    device_entity_map=device_map,
                    room_area_map=room_map,
                    mode_entity=user_input.get(_FIELD_IMPORT_MODE_ENTITY),
                )
                unsupported_controlled = [
                    entity_id
                    for entity_id in result.config[const.CONF_CONTROLLED_ENTITIES]
                    if domain_of(entity_id) not in _CONTROLLED_DOMAINS
                ]
                if unsupported_controlled:
                    errors[_FIELD_IMPORT_DEVICE_ROWS] = "unsupported_entity_mapping"
                else:
                    self._import_result = result
                    self._import_candidate = deepcopy(result.config)
                    metadata = self._import_candidate.setdefault(
                        const.CONF_IMPORT_METADATA, {}
                    )
                    metadata["review_audit"] = build_import_review_audit(result)
                if errors:
                    return self.async_show_form(
                        step_id="import_hubitat_mapping",
                        data_schema=self._import_mapping_schema(user_input),
                        errors=errors,
                        description_placeholders={
                            "device_count": str(len(self._import_device_labels)),
                            "source_app_id": self._import_app_id,
                        },
                    )
                self._import_disabled_features = [
                    "Safety state: the imported entry starts Paused. The normalized "
                    f"candidate contains "
                    f"{len(self._import_candidate[const.CONF_CONTROLLED_ENTITIES])} "
                    "controlled devices, "
                    f"{len(self._import_candidate[const.CONF_PROFILES])} profiles, "
                    f"{len(self._import_candidate[const.CONF_PERIODS])} periods, and "
                    f"{len(self._import_candidate[const.CONF_MODE_PROFILES])} mode "
                    "mappings. Resume only after reviewing it and disabling any "
                    "overlapping legacy automation."
                ]
                warning_codes = {warning.code for warning in result.warnings}
                if warning_codes.intersection(
                    {"mode_entity_required", "missing_mode_capture"}
                ):
                    self._import_candidate[const.CONF_PROFILE_STRATEGY] = (
                        const.PROFILE_STRATEGY_DEFAULT
                    )
                    self._import_candidate[const.CONF_BEHAVIOR][
                        const.CONF_ADJUST_ON_PROFILE_CHANGE
                    ] = False
                    self._import_disabled_features.append(
                        "Mode profile selection was disabled pending complete mappings."
                    )
                self._import_candidate[const.CONF_SCENE_TRANSITION][
                    const.CONF_ENABLED
                ] = False
                self._import_candidate[const.CONF_BEHAVIOR][
                    const.CONF_USE_TRANSITION_FOR_ACTIVATION
                ] = False
                if "transition_requires_review" in warning_codes:
                    self._import_disabled_features.append(
                        "Create Transition was retained as profiles but left disabled."
                    )
                if not self._import_candidate[const.CONF_CONTROLLED_ENTITIES]:
                    self._import_disabled_features.append(
                        "No controlled devices were recognized; automatic output "
                        "remains inert."
                    )
                return await self.async_step_import_hubitat_review()
        return self.async_show_form(
            step_id="import_hubitat_mapping",
            data_schema=self._import_mapping_schema(user_input if errors else None),
            errors=errors,
            description_placeholders={
                "device_count": str(len(self._import_device_labels)),
                "source_app_id": self._import_app_id,
            },
        )

    def _import_review_placeholders(self) -> dict[str, str]:
        if self._import_result is None:
            return {
                "warning_count": "0",
                "source_kind": "unknown",
                "warnings": "No import result is available.",
                "unmapped": "None",
                "disabled": "None",
            }
        warnings = [
            f"- {warning.code}: {warning.message}"
            for warning in self._import_result.warnings[:30]
        ]
        if len(self._import_result.warnings) > 30:
            warnings.append(
                f"- {len(self._import_result.warnings) - 30} additional warnings"
            )
        unmapped: list[str] = []
        for group, value in self._import_result.unmapped.items():
            if isinstance(value, Mapping) and value:
                keys = list(value)[:20]
                suffix = " ..." if len(value) > 20 else ""
                unmapped.append(f"{group}: {', '.join(keys)}{suffix}")
            elif isinstance(value, list) and value:
                unmapped.append(f"{group}: {len(value)} retained rows")
        return {
            "warning_count": str(len(self._import_result.warnings)),
            "source_kind": self._import_result.source_kind.replace("_", " "),
            "warnings": "\n".join(warnings) or "No parser warnings.",
            "unmapped": "\n".join(unmapped) or "None.",
            "disabled": "\n".join(self._import_disabled_features) or "None.",
        }

    async def async_step_import_hubitat_review(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Require an explicit review before creating or replacing an entry."""
        if self._import_result is None or self._import_candidate is None:
            return self.async_abort(reason="import_not_mapped")
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(_FIELD_IMPORT_CONFIRM) is not True:
                errors["base"] = "import_confirmation_required"
            else:
                metadata = self._import_candidate.setdefault(
                    const.CONF_IMPORT_METADATA, {}
                )
                metadata["runtime_revision"] = uuid4().hex
                config = normalize_config(_json_safe(self._import_candidate))
                self._clear_hubitat_import()
                return self._finish_hubitat_import(config)
        return self.async_show_form(
            step_id="import_hubitat_review",
            data_schema=vol.Schema(
                {vol.Required(_FIELD_IMPORT_CONFIRM, default=False): _boolean()}
            ),
            errors=errors,
            description_placeholders=self._import_review_placeholders(),
        )

    def _finish_hubitat_import(self, config: dict[str, Any]) -> ConfigFlowResult:
        raise NotImplementedError


class RoomLightingConfigFlow(_HubitatImportFlowMixin, ConfigFlow, domain=const.DOMAIN):
    """Create the singleton Room Lighting application workspace."""

    VERSION = const.CONFIG_ENTRY_VERSION
    MINOR_VERSION = const.CONFIG_ENTRY_MINOR_VERSION

    def __init__(self) -> None:
        self._config = normalize_config(None)
        self._init_hubitat_import()
        # Legacy import steps remain callable for in-progress upgrade flows,
        # but the supported user flow is intentionally only this workspace.

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create the application root without asking for room settings."""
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
                        const.CONF_ENTRY_KIND: const.CONFIG_ENTRY_KIND_ROOT,
                        const.CONF_GLOBAL_SETTINGS: {},
                    },
                    options={},
                )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required("create_workspace", default=True): _boolean()}
            ),
            errors=errors,
        )

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, _config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Expose supported room subentries to Home Assistant."""
        return {const.SUBENTRY_TYPE_ROOM: RoomSubentryFlowHandler}

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Redirect stale in-progress flows to the workspace confirmation."""
        return await self.async_step_user(user_input)

    async def async_step_panel(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reject the obsolete room-config-entry panel source."""
        return self.async_abort(reason="panel_uses_subentries")

    def _finish_hubitat_import(self, config: dict[str, Any]) -> ConfigFlowResult:
        return self.async_create_entry(
            title=config[const.CONF_NAME], data={}, options=config
        )

    async def async_step_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            entities = user_input.get(const.CONF_CONTROLLED_ENTITIES, [])
            if not entities:
                errors["base"] = "no_devices"
            else:
                _capture_devices(self.hass, self._config, entities)
                return await self.async_step_activation()
        return self.async_show_form(
            step_id="devices", data_schema=_devices_schema(self._config), errors=errors
        )

    async def async_step_activation(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        values = self._config[const.CONF_ACTIVATION]
        errors: dict[str, str] = {}
        if user_input is not None:
            values = _replace_section(values, user_input)
            errors = _means_errors(
                values,
                mode_entity=self._config.get(const.CONF_MODE_ENTITY),
            )
            if not errors:
                self._config[const.CONF_ACTIVATION] = values
                return await self.async_step_activation_blockers()
        return self.async_show_form(
            step_id="activation",
            data_schema=_activation_schema(
                values,
                mode_options=_state_string_options(
                    self.hass,
                    self._config.get(const.CONF_MODE_ENTITY),
                    "options",
                ),
            ),
            errors=errors,
        )

    async def async_step_activation_blockers(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure first-class Activation blockers."""
        values = self._config[const.CONF_ACTIVATION_BLOCKERS]
        errors: dict[str, str] = {}
        if user_input is not None:
            values = _replace_section(values, user_input)
            errors = _blocker_errors(
                values,
                turning_off=False,
                mode_entity=self._config.get(const.CONF_MODE_ENTITY),
            )
            if not errors:
                self._config[const.CONF_ACTIVATION_BLOCKERS] = values
                return await self.async_step_turn_off()
        return self.async_show_form(
            step_id="activation_blockers",
            data_schema=_blocker_schema(
                values,
                turning_off=False,
                mode_options=_state_string_options(
                    self.hass,
                    self._config.get(const.CONF_MODE_ENTITY),
                    "options",
                ),
            ),
            errors=errors,
        )

    async def async_step_turn_off(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        values = self._config[const.CONF_TURN_OFF]
        errors: dict[str, str] = {}
        if user_input is not None:
            values = _replace_section(values, user_input)
            errors = _means_errors(
                values,
                mode_entity=self._config.get(const.CONF_MODE_ENTITY),
            )
            if not errors:
                self._config[const.CONF_TURN_OFF] = values
                return await self.async_step_off_blockers()
        return self.async_show_form(
            step_id="turn_off",
            data_schema=_turn_off_schema(
                values,
                mode_options=_state_string_options(
                    self.hass,
                    self._config.get(const.CONF_MODE_ENTITY),
                    "options",
                ),
            ),
            errors=errors,
        )

    async def async_step_off_blockers(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure first-class Turn Off blockers."""
        values = self._config[const.CONF_OFF_BLOCKERS]
        errors: dict[str, str] = {}
        if user_input is not None:
            values = _replace_section(values, user_input)
            errors = _blocker_errors(
                values,
                turning_off=True,
                mode_entity=self._config.get(const.CONF_MODE_ENTITY),
            )
            if not errors:
                self._config[const.CONF_OFF_BLOCKERS] = values
                return await self.async_step_behavior()
        return self.async_show_form(
            step_id="off_blockers",
            data_schema=_blocker_schema(
                values,
                turning_off=True,
                mode_options=_state_string_options(
                    self.hass,
                    self._config.get(const.CONF_MODE_ENTITY),
                    "options",
                ),
            ),
            errors=errors,
        )

    async def async_step_behavior(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._config[const.CONF_BEHAVIOR] = _replace_behavior(
                self._config[const.CONF_BEHAVIOR],
                user_input,
                self._config[const.CONF_NAME],
            )
            return await self.async_step_advanced()
        return self.async_show_form(
            step_id="behavior",
            data_schema=_behavior_schema(self._config[const.CONF_BEHAVIOR]),
        )

    async def async_step_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        values = self._config[const.CONF_ADVANCED]
        errors: dict[str, str] = {}
        if user_input is not None:
            values = _replace_section(values, user_input)
            errors = _advanced_errors(values)
            if not errors:
                self._config[const.CONF_ADVANCED] = values
                config = normalize_config(_json_safe(self._config))
                return self.async_create_entry(
                    title=config[const.CONF_NAME], data={}, options=config
                )
        return self.async_show_form(
            step_id="advanced",
            data_schema=_advanced_schema(values),
            errors=errors,
        )

    # The old options-flow implementation remains below as executable migration
    # reference, but it is deliberately not registered. All room settings are
    # edited atomically in the sidebar workspace.


class RoomSubentryFlowHandler(ConfigSubentryFlow):
    """Create or minimally reconfigure an inert room subentry."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a room; full configuration continues in the sidebar."""
        if user_input is not None:
            name = str(user_input.get(const.CONF_NAME, "")).strip()
            if name:
                room_id = uuid4().hex
                config = normalize_config(
                    {
                        const.CONF_NAME: name,
                        const.CONF_AREA_ID: user_input.get(const.CONF_AREA_ID),
                    }
                )
                return self.async_create_entry(
                    title=name,
                    unique_id=room_id,
                    data=room_subentry_data(room_id, config),
                )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(const.CONF_NAME): selector.TextSelector(),
                    vol.Optional(const.CONF_AREA_ID): selector.AreaSelector(
                        selector.AreaSelectorConfig(multiple=True)
                    ),
                }
            ),
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Update room identity fields without exposing the old options maze."""
        entry = self._get_entry()
        subentry = self._get_reconfigure_subentry()
        config = room_config_from_subentry(subentry)
        if user_input is not None:
            name = str(user_input.get(const.CONF_NAME, "")).strip()
            if name:
                config[const.CONF_NAME] = name
                config[const.CONF_AREA_ID] = user_input.get(const.CONF_AREA_ID)
                return self.async_update_reload_and_abort(
                    entry,
                    subentry,
                    title=name,
                    data=room_subentry_data(
                        str(subentry.unique_id or subentry.subentry_id), config
                    ),
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(const.CONF_NAME): selector.TextSelector(),
                        vol.Optional(const.CONF_AREA_ID): selector.AreaSelector(
                            selector.AreaSelectorConfig(multiple=True)
                        ),
                    }
                ),
                {
                    const.CONF_NAME: config[const.CONF_NAME],
                    const.CONF_AREA_ID: config.get(const.CONF_AREA_ID),
                },
            ),
        )


class RoomLightingOptionsFlow(_HubitatImportFlowMixin, OptionsFlowWithReload):
    """Hubitat-like room editing menu with automatic entry reload."""

    def __init__(self) -> None:
        self._config: dict[str, Any] | None = None
        self._device_entity: str | None = None
        self._profile_key: str | None = None
        self._day_group_id: str | None = None
        self._period_index: int | None = None
        self._probe_result: dict[str, Any] | None = None
        self._init_hubitat_import()

    def _current(self) -> dict[str, Any]:
        if self._config is None:
            combined = dict(self.config_entry.data)
            combined.update(dict(self.config_entry.options))
            self._config = normalize_config(combined)
        return self._config

    def _finish(self) -> ConfigFlowResult:
        config = normalize_config(_json_safe(self._current()))
        if self.config_entry.title != config[const.CONF_NAME]:
            self.hass.config_entries.async_update_entry(
                self.config_entry, title=config[const.CONF_NAME]
            )
        return self.async_create_entry(data=config)

    async def async_step_init(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        menu_options = [
            "room",
            "devices",
            "activation",
            "activation_blockers",
            "turn_off",
            "off_blockers",
            "behavior",
            "advanced",
            "device",
            "device_probe",
            "profile_device",
            "capture_profile",
            "profile_capture",
            "profile_manage",
            "profiles",
            "day_groups",
            "periods",
            "capture_transition_source",
            "scene_transition",
            "import_hubitat",
        ]
        if config.get(const.CONF_AREA_ID):
            menu_options.insert(1, "refresh_area")
        return self.async_show_menu(
            step_id="init",
            menu_options=menu_options,
        )

    def _finish_hubitat_import(self, config: dict[str, Any]) -> ConfigFlowResult:
        """Replace an existing entry only after the import review gate."""
        self._config = config
        return self._finish()

    async def async_step_room(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            submitted = _json_safe(user_input)
            mode_entity = submitted.get(const.CONF_MODE_ENTITY)
            mode_entity_in_use = any(
                config.get(section, {}).get(const.CONF_MODE_VALUES)
                for section in (
                    const.CONF_ACTIVATION,
                    const.CONF_TURN_OFF,
                    const.CONF_ACTIVATION_BLOCKERS,
                    const.CONF_OFF_BLOCKERS,
                )
            )
            if (
                config.get(const.CONF_PROFILE_STRATEGY) == const.PROFILE_STRATEGY_MODE
                and not mode_entity
            ):
                errors[const.CONF_MODE_ENTITY] = "mode_entity_required"
            elif mode_entity_in_use and not mode_entity:
                errors[const.CONF_MODE_ENTITY] = "mode_entity_in_use"
            else:
                config.update(submitted)
                if const.CONF_AREA_ID not in user_input:
                    config[const.CONF_AREA_ID] = []
                if const.CONF_MODE_ENTITY not in user_input:
                    config[const.CONF_MODE_ENTITY] = None
                return self._finish()
        return self.async_show_form(
            step_id="room", data_schema=_room_schema(config), errors=errors
        )

    async def async_step_refresh_area(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add current area suggestions without disturbing customized rows."""
        config = self._current()
        if not config.get(const.CONF_AREA_ID):
            return self.async_abort(reason="no_area_selected")
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(_FIELD_REFRESH_AREA_CONFIRM) is not True:
                errors["base"] = "area_refresh_confirmation_required"
            else:
                _merge_area_suggestions(self.hass, config)
                return self._finish()
        return self.async_show_form(
            step_id="refresh_area",
            data_schema=vol.Schema(
                {vol.Required(_FIELD_REFRESH_AREA_CONFIRM, default=False): _boolean()}
            ),
            errors=errors,
        )

    async def async_step_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            entities = user_input.get(const.CONF_CONTROLLED_ENTITIES, [])
            if not entities:
                errors["base"] = "no_devices"
            else:
                _capture_devices(self.hass, config, entities)
                return self._finish()
        return self.async_show_form(
            step_id="devices", data_schema=_devices_schema(config), errors=errors
        )

    async def async_step_activation(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        values = config[const.CONF_ACTIVATION]
        errors: dict[str, str] = {}
        if user_input is not None:
            values = _replace_section(values, user_input)
            errors = _means_errors(
                values,
                mode_entity=config.get(const.CONF_MODE_ENTITY),
            )
            if not errors:
                config[const.CONF_ACTIVATION] = values
                return self._finish()
        return self.async_show_form(
            step_id="activation",
            data_schema=_activation_schema(
                values,
                mode_options=_state_string_options(
                    self.hass,
                    config.get(const.CONF_MODE_ENTITY),
                    "options",
                ),
            ),
            errors=errors,
        )

    async def async_step_turn_off(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        values = config[const.CONF_TURN_OFF]
        errors: dict[str, str] = {}
        if user_input is not None:
            values = _replace_section(values, user_input)
            errors = _means_errors(
                values,
                mode_entity=config.get(const.CONF_MODE_ENTITY),
            )
            if not errors:
                config[const.CONF_TURN_OFF] = values
                return self._finish()
        return self.async_show_form(
            step_id="turn_off",
            data_schema=_turn_off_schema(
                values,
                mode_options=_state_string_options(
                    self.hass,
                    config.get(const.CONF_MODE_ENTITY),
                    "options",
                ),
            ),
            errors=errors,
        )

    async def async_step_activation_blockers(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit first-class Activation blockers."""
        config = self._current()
        values = config[const.CONF_ACTIVATION_BLOCKERS]
        errors: dict[str, str] = {}
        if user_input is not None:
            values = _replace_section(values, user_input)
            errors = _blocker_errors(
                values,
                turning_off=False,
                mode_entity=config.get(const.CONF_MODE_ENTITY),
            )
            if not errors:
                config[const.CONF_ACTIVATION_BLOCKERS] = values
                return self._finish()
        return self.async_show_form(
            step_id="activation_blockers",
            data_schema=_blocker_schema(
                values,
                turning_off=False,
                mode_options=_state_string_options(
                    self.hass,
                    config.get(const.CONF_MODE_ENTITY),
                    "options",
                ),
            ),
            errors=errors,
        )

    async def async_step_off_blockers(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit first-class Turn Off blockers."""
        config = self._current()
        values = config[const.CONF_OFF_BLOCKERS]
        errors: dict[str, str] = {}
        if user_input is not None:
            values = _replace_section(values, user_input)
            errors = _blocker_errors(
                values,
                turning_off=True,
                mode_entity=config.get(const.CONF_MODE_ENTITY),
            )
            if not errors:
                config[const.CONF_OFF_BLOCKERS] = values
                return self._finish()
        return self.async_show_form(
            step_id="off_blockers",
            data_schema=_blocker_schema(
                values,
                turning_off=True,
                mode_options=_state_string_options(
                    self.hass,
                    config.get(const.CONF_MODE_ENTITY),
                    "options",
                ),
            ),
            errors=errors,
        )

    async def async_step_behavior(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        if user_input is not None:
            config[const.CONF_BEHAVIOR] = _replace_behavior(
                config[const.CONF_BEHAVIOR],
                user_input,
                config[const.CONF_NAME],
            )
            return self._finish()
        return self.async_show_form(
            step_id="behavior",
            data_schema=_behavior_schema(config[const.CONF_BEHAVIOR]),
        )

    async def async_step_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        values = config[const.CONF_ADVANCED]
        errors: dict[str, str] = {}
        if user_input is not None:
            values = _replace_section(values, user_input)
            errors = _advanced_errors(values)
            if not errors:
                config[const.CONF_ADVANCED] = values
                return self._finish()
        return self.async_show_form(
            step_id="advanced",
            data_schema=_advanced_schema(values),
            errors=errors,
        )

    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entities = self._current()[const.CONF_CONTROLLED_ENTITIES]
        if not entities:
            return self.async_abort(reason="no_devices")
        if user_input is not None:
            self._device_entity = user_input[_FIELD_ENTITY_ID]
            return await self.async_step_device_settings()
        options: list[selector.SelectOptionDict] = []
        for entity_id in entities:
            state = self.hass.states.get(entity_id)
            options.append(
                {
                    "value": entity_id,
                    "label": state.name if state is not None else entity_id,
                }
            )
        return self.async_show_form(
            step_id="device",
            data_schema=vol.Schema({vol.Required(_FIELD_ENTITY_ID): _select(options)}),
        )

    async def async_step_device_probe(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Run and display one Hubitat-style per-device report probe."""
        entities = self._current()[const.CONF_CONTROLLED_ENTITIES]
        if not entities:
            return self.async_abort(reason="no_devices")
        runtime = getattr(self.config_entry, "runtime_data", None)
        if not isinstance(runtime, RoomLightingRuntime):
            return self.async_abort(reason="not_loaded")

        if user_input is not None:
            entity_id = str(user_input[_FIELD_ENTITY_ID])
            if entity_id not in entities:
                return self.async_abort(reason="unknown_device")
            self._probe_result = await runtime.controller.async_probe_device(entity_id)
            self._probe_result["entity_id"] = entity_id
            return await self.async_step_device_probe_result()

        probe_status = runtime.controller.status.get("device_probes", {})
        options: list[selector.SelectOptionDict] = []
        for entity_id in entities:
            state = self.hass.states.get(entity_id)
            name = state.name if state is not None else entity_id
            marker = _probe_status_label(probe_status.get(entity_id))
            options.append({"value": entity_id, "label": f"{name} \u2014 {marker}"})
        return self.async_show_form(
            step_id="device_probe",
            data_schema=vol.Schema({vol.Required(_FIELD_ENTITY_ID): _select(options)}),
        )

    async def async_step_device_probe_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the persisted result and allow another device to be tested."""
        if self._probe_result is None:
            return await self.async_step_device_probe()
        if user_input is not None:
            self._probe_result = None
            return await self.async_step_device_probe()
        result = self._probe_result
        timeout_seconds = result.get("report_timeout_seconds")
        return self.async_show_form(
            step_id="device_probe_result",
            data_schema=vol.Schema({}),
            description_placeholders={
                "entity_id": str(result["entity_id"]),
                "result": _probe_status_label(result),
                "detail": str(result.get("detail") or ""),
                "restoration": str(result.get("restoration") or "not attempted"),
                "report_timeout": (
                    f"{timeout_seconds:g} seconds"
                    if isinstance(timeout_seconds, int | float)
                    else "not used"
                ),
                "tested_at": str(result.get("tested_at") or "unknown"),
            },
        )

    def _device_schema(
        self, entity_id: str, row: Mapping[str, Any] | None = None
    ) -> vol.Schema:
        settings = dict(row or self._current()[const.CONF_DEVICE_SETTINGS][entity_id])
        target = settings.get(const.CONF_TARGET, {"state": "on"})
        off_target = settings.get("off_target") or default_off_target(entity_id)
        domain = domain_of(entity_id)
        state = self.hass.states.get(entity_id)
        effect_options: list[str] | None = None
        if domain == "cover":
            target_states = ["open", "closed", "position", "tilt", "ignore"]
            off_states = ["closed", "open", "position", "tilt", "ignore"]
            control_options = ["auto", "shade", "blind"]
            if (
                state is not None
                and state.state not in {"unknown", "unavailable"}
                and "supported_features" in state.attributes
            ):
                try:
                    supported = CoverEntityFeature(
                        int(state.attributes["supported_features"])
                    )
                except (TypeError, ValueError):
                    pass
                else:
                    target_states = []
                    off_states = []
                    if supported & CoverEntityFeature.OPEN:
                        target_states.append("open")
                        off_states.append("open")
                    if supported & CoverEntityFeature.CLOSE:
                        target_states.append("closed")
                        off_states.insert(0, "closed")
                    if supported & CoverEntityFeature.SET_POSITION:
                        target_states.append("position")
                        off_states.append("position")
                    if supported & CoverEntityFeature.SET_TILT_POSITION:
                        target_states.append("tilt")
                        off_states.append("tilt")
                    target_states.append("ignore")
                    off_states.append("ignore")
                    control_options = ["auto"]
                    if supported & (
                        CoverEntityFeature.OPEN
                        | CoverEntityFeature.CLOSE
                        | CoverEntityFeature.SET_POSITION
                    ):
                        control_options.append("shade")
                    if supported & CoverEntityFeature.SET_TILT_POSITION:
                        control_options.append("blind")
        elif domain in {"button", "input_button"}:
            target_states = ["press", "ignore"]
            off_states = ["ignore", "press"]
            control_options = ["button"]
        elif domain == "light":
            target_states = ["on", "off", "ignore"]
            off_states = ["off", "on", "ignore"]
            control_options = ["auto", "switch", "dimmer", "color_temp", "rgb"]
            if (
                state is not None
                and state.state not in {"unknown", "unavailable"}
                and isinstance(
                    state.attributes.get("supported_color_modes"),
                    (list, tuple, set),
                )
            ):
                modes = {
                    str(mode)
                    for mode in state.attributes["supported_color_modes"]
                    if isinstance(mode, str | ColorMode)
                }
                control_options = ["auto", "switch"]
                if modes - {ColorMode.ONOFF.value, "unknown"}:
                    control_options.append("dimmer")
                if ColorMode.COLOR_TEMP.value in modes:
                    control_options.append("color_temp")
                if modes & {
                    ColorMode.HS.value,
                    ColorMode.XY.value,
                    ColorMode.RGB.value,
                    ColorMode.RGBW.value,
                    ColorMode.RGBWW.value,
                }:
                    control_options.append("rgb")
            available_effects = _state_string_options(
                self.hass, entity_id, "effect_list"
            )
            if available_effects:
                effect_options = _retained_string_options(
                    available_effects,
                    [target.get("effect"), off_target.get("effect")],
                )
        elif domain == "fan":
            target_states = ["on", "off", "ignore"]
            off_states = ["off", "on", "ignore"]
            control_options = ["auto", "switch", "speed"]
        else:
            target_states = ["on", "off", "ignore"]
            off_states = ["off", "on", "ignore"]
            control_options = ["auto", "switch"]

        control_options = _retained_string_options(
            control_options, settings.get(const.CONF_CONTROL_AS)
        )
        target_states = _retained_string_options(target_states, target.get("state"))
        off_states = _retained_string_options(off_states, off_target.get("state"))

        schema: dict[vol.Marker, Any] = {
            _optional(
                const.CONF_ACTIVATE, settings.get(const.CONF_ACTIVATE, True)
            ): _boolean(),
            _optional(
                const.CONF_TURN_OFF, settings.get(const.CONF_TURN_OFF, True)
            ): _boolean(),
            _optional(
                const.CONF_FORCE, settings.get(const.CONF_FORCE, False)
            ): _boolean(),
            _optional(
                const.CONF_CONTROL_AS,
                settings.get(const.CONF_CONTROL_AS, control_options[0]),
            ): _select(control_options, translation_key="control_as"),
            _optional(_FIELD_CAPTURE_CURRENT, False): _boolean(),
            _optional(
                _FIELD_TARGET_STATE, target.get("state", target_states[0])
            ): _select(target_states, translation_key="target_state"),
            _optional(
                _FIELD_OFF_STATE, off_target.get("state", off_states[0])
            ): _select(off_states, translation_key="target_state"),
        }
        if domain == "light":
            schema[
                _optional(_FIELD_TARGET_BRIGHTNESS, target.get("brightness_pct"))
            ] = _number(0, 100, 1, "%")
            schema[
                _optional(
                    _FIELD_TARGET_BRIGHTNESS_ENTITY,
                    target.get(const.CONF_BRIGHTNESS_PCT_ENTITY),
                )
            ] = _single_entity(["sensor", "input_number", "number"])
            schema[
                _optional(_FIELD_TARGET_COLOR_TEMP, target.get("color_temp_kelvin"))
            ] = selector.ColorTempSelector(
                selector.ColorTempSelectorConfig(unit="kelvin", min=1000, max=12000)
            )
            schema[
                _optional(
                    _FIELD_TARGET_COLOR_TEMP_ENTITY,
                    target.get(const.CONF_COLOR_TEMP_KELVIN_ENTITY),
                )
            ] = _single_entity(["sensor", "input_number", "number"])
            schema[_optional(_FIELD_TARGET_RGB, target.get("rgb_color"))] = (
                selector.ColorRGBSelector()
            )
            schema[_optional(_FIELD_TARGET_EFFECT, target.get("effect"))] = (
                _select(effect_options) if effect_options else _text()
            )
            schema[
                _optional(_FIELD_OFF_BRIGHTNESS, off_target.get("brightness_pct"))
            ] = _number(0, 100, 1, "%")
            schema[
                _optional(_FIELD_OFF_COLOR_TEMP, off_target.get("color_temp_kelvin"))
            ] = selector.ColorTempSelector(
                selector.ColorTempSelectorConfig(unit="kelvin", min=1000, max=12000)
            )
            schema[_optional(_FIELD_OFF_RGB, off_target.get("rgb_color"))] = (
                selector.ColorRGBSelector()
            )
            schema[_optional(_FIELD_OFF_EFFECT, off_target.get("effect"))] = (
                _select(effect_options) if effect_options else _text()
            )
        elif domain == "fan":
            schema[_optional(_FIELD_TARGET_PERCENTAGE, target.get("percentage"))] = (
                _number(0, 100, 1, "%")
            )
            schema[_optional(_FIELD_OFF_PERCENTAGE, off_target.get("percentage"))] = (
                _number(0, 100, 1, "%")
            )
        elif domain == "cover":
            schema[_optional(_FIELD_TARGET_POSITION, target.get("position"))] = _number(
                0, 100, 1, "%"
            )
            schema[_optional(_FIELD_OFF_POSITION, off_target.get("position"))] = (
                _number(0, 100, 1, "%")
            )
            schema[
                _optional(_FIELD_TARGET_TILT_POSITION, target.get("tilt_position"))
            ] = _number(0, 100, 1, "%")
            schema[
                _optional(_FIELD_OFF_TILT_POSITION, off_target.get("tilt_position"))
            ] = _number(0, 100, 1, "%")
        return vol.Schema(schema)

    def _target_from_input(
        self, entity_id: str, user_input: Mapping[str, Any]
    ) -> dict[str, Any]:
        domain = domain_of(entity_id)
        target: dict[str, Any] = {"state": user_input[_FIELD_TARGET_STATE]}
        if domain == "light" and target["state"] == "on":
            control_as = user_input.get(const.CONF_CONTROL_AS, "auto")
            fields = [
                (_FIELD_TARGET_BRIGHTNESS, "brightness_pct"),
                (
                    _FIELD_TARGET_BRIGHTNESS_ENTITY,
                    const.CONF_BRIGHTNESS_PCT_ENTITY,
                ),
            ]
            if control_as in {"auto", "color_temp"}:
                fields.extend(
                    (
                        (_FIELD_TARGET_COLOR_TEMP, "color_temp_kelvin"),
                        (
                            _FIELD_TARGET_COLOR_TEMP_ENTITY,
                            const.CONF_COLOR_TEMP_KELVIN_ENTITY,
                        ),
                    )
                )
            if control_as in {"auto", "rgb"}:
                fields.append((_FIELD_TARGET_RGB, "rgb_color"))
            fields.append((_FIELD_TARGET_EFFECT, "effect"))
            for field, key in fields:
                if field in user_input:
                    target[key] = _json_safe(user_input[field])
            if "rgb_color" in target:
                target.pop("color_temp_kelvin", None)
                target.pop(const.CONF_COLOR_TEMP_KELVIN_ENTITY, None)
        elif domain == "fan" and target["state"] == "on":
            if _FIELD_TARGET_PERCENTAGE in user_input:
                target["percentage"] = user_input[_FIELD_TARGET_PERCENTAGE]
        elif domain == "cover" and target["state"] == "position":
            target["position"] = user_input[_FIELD_TARGET_POSITION]
            if _FIELD_TARGET_TILT_POSITION in user_input:
                target["tilt_position"] = user_input[_FIELD_TARGET_TILT_POSITION]
        elif domain == "cover" and target["state"] == "tilt":
            target["tilt_position"] = user_input[_FIELD_TARGET_TILT_POSITION]
        return target

    @staticmethod
    def _dynamic_target_errors(user_input: Mapping[str, Any]) -> dict[str, str]:
        """Require a safe fixed fallback for every numeric target entity."""
        if user_input.get(_FIELD_TARGET_STATE) != "on":
            return {}
        errors: dict[str, str] = {}
        if (
            user_input.get(_FIELD_TARGET_BRIGHTNESS_ENTITY)
            and user_input.get(_FIELD_TARGET_BRIGHTNESS) is None
        ):
            errors[_FIELD_TARGET_BRIGHTNESS] = "dynamic_target_fallback_required"
        control_as = user_input.get(const.CONF_CONTROL_AS, "auto")
        rgb_selected = bool(user_input.get(_FIELD_TARGET_RGB))
        if (
            control_as in {"auto", "color_temp"}
            and not rgb_selected
            and user_input.get(_FIELD_TARGET_COLOR_TEMP_ENTITY)
            and user_input.get(_FIELD_TARGET_COLOR_TEMP) is None
        ):
            errors[_FIELD_TARGET_COLOR_TEMP] = "dynamic_target_fallback_required"
        return errors

    @staticmethod
    def _cover_target_errors(
        entity_id: str,
        user_input: Mapping[str, Any],
        *,
        validate_activation: bool,
    ) -> dict[str, str]:
        """Reject unsafe or incomplete cover target/type combinations."""
        if domain_of(entity_id) != "cover":
            return {}

        errors: dict[str, str] = {}
        control_as = user_input.get(const.CONF_CONTROL_AS, "auto")

        def validate_target(
            state_field: str,
            position_field: str,
            tilt_field: str,
        ) -> None:
            state = user_input.get(state_field)
            if state == "tilt" and control_as == "shade":
                errors[state_field] = "shade_tilt_not_supported"
            elif state == "position" and user_input.get(position_field) is None:
                errors[position_field] = "cover_position_required"
            elif state == "tilt" and user_input.get(tilt_field) is None:
                errors[tilt_field] = "cover_tilt_required"

        if validate_activation:
            validate_target(
                _FIELD_TARGET_STATE,
                _FIELD_TARGET_POSITION,
                _FIELD_TARGET_TILT_POSITION,
            )
        validate_target(
            _FIELD_OFF_STATE,
            _FIELD_OFF_POSITION,
            _FIELD_OFF_TILT_POSITION,
        )
        return errors

    @staticmethod
    def _captured_cover_errors(
        entity_id: str,
        target: Mapping[str, Any],
        user_input: Mapping[str, Any],
    ) -> dict[str, str]:
        """Prevent a capture from creating an invalid shade tilt row."""
        if (
            domain_of(entity_id) == "cover"
            and user_input.get(const.CONF_CONTROL_AS, "auto") == "shade"
            and target.get("state") == "tilt"
        ):
            return {const.CONF_CONTROL_AS: "shade_tilt_not_supported"}
        return {}

    @staticmethod
    def _complete_device_submission(
        row: Mapping[str, Any], user_input: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Restore required row controls without restoring cleared target values."""
        submitted = dict(user_input)
        target = row.get(const.CONF_TARGET, {"state": "on"})
        off_target = row.get("off_target") or {"state": "off"}
        for key, default in (
            (const.CONF_ACTIVATE, row.get(const.CONF_ACTIVATE, True)),
            (const.CONF_TURN_OFF, row.get(const.CONF_TURN_OFF, True)),
            (const.CONF_FORCE, row.get(const.CONF_FORCE, False)),
            (const.CONF_CONTROL_AS, row.get(const.CONF_CONTROL_AS, "auto")),
            (_FIELD_CAPTURE_CURRENT, False),
            (_FIELD_TARGET_STATE, target.get("state", "on")),
            (_FIELD_OFF_STATE, off_target.get("state", "off")),
        ):
            submitted.setdefault(key, deepcopy(default))
        return submitted

    def _off_target_from_input(
        self, entity_id: str, user_input: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Build a complete editable preset/Turn Off target."""
        domain = domain_of(entity_id)
        target: dict[str, Any] = {"state": user_input[_FIELD_OFF_STATE]}
        if domain == "light" and target["state"] == "on":
            control_as = user_input.get(const.CONF_CONTROL_AS, "auto")
            fields = [(_FIELD_OFF_BRIGHTNESS, "brightness_pct")]
            if control_as in {"auto", "color_temp"}:
                fields.append((_FIELD_OFF_COLOR_TEMP, "color_temp_kelvin"))
            if control_as in {"auto", "rgb"}:
                fields.append((_FIELD_OFF_RGB, "rgb_color"))
            fields.append((_FIELD_OFF_EFFECT, "effect"))
            for field, key in fields:
                if field in user_input:
                    target[key] = _json_safe(user_input[field])
            if "rgb_color" in target:
                target.pop("color_temp_kelvin", None)
        elif domain == "fan" and target["state"] == "on":
            if _FIELD_OFF_PERCENTAGE in user_input:
                target["percentage"] = user_input[_FIELD_OFF_PERCENTAGE]
        elif domain == "cover" and target["state"] == "position":
            target["position"] = user_input[_FIELD_OFF_POSITION]
            if _FIELD_OFF_TILT_POSITION in user_input:
                target["tilt_position"] = user_input[_FIELD_OFF_TILT_POSITION]
        elif domain == "cover" and target["state"] == "tilt":
            target["tilt_position"] = user_input[_FIELD_OFF_TILT_POSITION]
        return target

    async def async_step_device_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entity_id = self._device_entity
        if (
            entity_id is None
            or entity_id not in self._current()[const.CONF_DEVICE_SETTINGS]
        ):
            return self.async_abort(reason="unknown_device")
        errors: dict[str, str] = {}
        if user_input is not None:
            settings = self._current()[const.CONF_DEVICE_SETTINGS][entity_id]
            user_input = self._complete_device_submission(settings, user_input)
            captured_target: dict[str, Any] | None = None
            errors.update(
                self._cover_target_errors(
                    entity_id,
                    user_input,
                    validate_activation=not user_input.get(_FIELD_CAPTURE_CURRENT),
                )
            )
            if user_input.get(_FIELD_CAPTURE_CURRENT):
                state = self.hass.states.get(entity_id)
                if state is None or state.state in {"unknown", "unavailable"}:
                    errors["base"] = "no_current_state"
                else:
                    captured_target = capture_target(state)
                    errors.update(
                        self._captured_cover_errors(
                            entity_id, captured_target, user_input
                        )
                    )
            else:
                errors.update(self._dynamic_target_errors(user_input))
            if not errors:
                if captured_target is not None:
                    settings[const.CONF_TARGET] = captured_target
                else:
                    settings[const.CONF_TARGET] = self._target_from_input(
                        entity_id, user_input
                    )
                settings[const.CONF_ACTIVATE] = user_input[const.CONF_ACTIVATE]
                settings[const.CONF_TURN_OFF] = user_input[const.CONF_TURN_OFF]
                settings[const.CONF_FORCE] = user_input[const.CONF_FORCE]
                settings[const.CONF_CONTROL_AS] = user_input[const.CONF_CONTROL_AS]
                settings["off_target"] = self._off_target_from_input(
                    entity_id, user_input
                )
                return self._finish()
        return self.async_show_form(
            step_id="device_settings",
            data_schema=self._device_schema(entity_id),
            errors=errors,
            description_placeholders={"entity_id": entity_id},
        )

    async def async_step_profile_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose a profile and device row to edit."""
        config = self._current()
        entities = config[const.CONF_CONTROLLED_ENTITIES]
        if not entities:
            return self.async_abort(reason="no_devices")
        if user_input is not None:
            self._profile_key = user_input[_FIELD_PROFILE_KEY]
            self._device_entity = user_input[_FIELD_ENTITY_ID]
            return await self.async_step_profile_device_settings()
        device_options: list[selector.SelectOptionDict] = []
        for entity_id in entities:
            state = self.hass.states.get(entity_id)
            device_options.append(
                {
                    "value": entity_id,
                    "label": state.name if state is not None else entity_id,
                }
            )
        return self.async_show_form(
            step_id="profile_device",
            data_schema=vol.Schema(
                {
                    vol.Required(_FIELD_PROFILE_KEY): _select(self._profile_options()),
                    vol.Required(_FIELD_ENTITY_ID): _select(device_options),
                }
            ),
        )

    def _profile_device_row(self, profile_key: str, entity_id: str) -> dict[str, Any]:
        """Build an editable effective row for one profile/device pair."""
        config = self._current()
        row = deepcopy(config[const.CONF_DEVICE_SETTINGS][entity_id])
        profile = config[const.CONF_PROFILES][profile_key]
        row.update(profile.get(const.CONF_DEVICE_SETTINGS, {}).get(entity_id, {}))
        row[const.CONF_TARGET] = deepcopy(
            profile.get(const.CONF_ACTIVATION_TARGETS, {}).get(
                entity_id, row.get(const.CONF_TARGET, {"state": "on"})
            )
        )
        row["off_target"] = deepcopy(
            profile.get(const.CONF_OFF_TARGETS, {}).get(
                entity_id, row.get("off_target") or default_off_target(entity_id)
            )
        )
        return row

    async def async_step_profile_device_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit a complete per-profile device table row."""
        profile_key = self._profile_key
        entity_id = self._device_entity
        config = self._current()
        if (
            profile_key not in config[const.CONF_PROFILES]
            or profile_key == const.PROFILE_TRANSITION_SOURCE
            or entity_id not in config[const.CONF_DEVICE_SETTINGS]
        ):
            return self.async_abort(reason="unknown_profile_device")
        errors: dict[str, str] = {}
        row = self._profile_device_row(profile_key, entity_id)
        if user_input is not None:
            profile = config[const.CONF_PROFILES][profile_key]
            user_input = self._complete_device_submission(row, user_input)
            captured_target: dict[str, Any] | None = None
            errors.update(
                self._cover_target_errors(
                    entity_id,
                    user_input,
                    validate_activation=not user_input.get(_FIELD_CAPTURE_CURRENT),
                )
            )
            if user_input.get(_FIELD_CAPTURE_CURRENT):
                state = self.hass.states.get(entity_id)
                if state is None or state.state in {"unknown", "unavailable"}:
                    errors["base"] = "no_current_state"
                else:
                    captured_target = capture_target(state)
                    errors.update(
                        self._captured_cover_errors(
                            entity_id, captured_target, user_input
                        )
                    )
            else:
                errors.update(self._dynamic_target_errors(user_input))
            if not errors:
                if captured_target is not None:
                    profile[const.CONF_ACTIVATION_TARGETS][entity_id] = captured_target
                else:
                    profile[const.CONF_ACTIVATION_TARGETS][entity_id] = (
                        self._target_from_input(entity_id, user_input)
                    )
                profile[const.CONF_OFF_TARGETS][entity_id] = (
                    self._off_target_from_input(entity_id, user_input)
                )
                profile.setdefault(const.CONF_DEVICE_SETTINGS, {})[entity_id] = {
                    const.CONF_ACTIVATE: user_input[const.CONF_ACTIVATE],
                    const.CONF_TURN_OFF: user_input[const.CONF_TURN_OFF],
                    const.CONF_FORCE: user_input[const.CONF_FORCE],
                    const.CONF_CONTROL_AS: user_input[const.CONF_CONTROL_AS],
                }
                return self._finish()
        return self.async_show_form(
            step_id="profile_device_settings",
            data_schema=self._device_schema(entity_id, row),
            errors=errors,
            description_placeholders={
                "entity_id": entity_id,
                "profile": str(
                    config[const.CONF_PROFILES][profile_key].get("name", profile_key)
                ),
            },
        )

    async def async_step_profile_manage(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose a profile to rename, re-time, or delete."""
        if user_input is not None:
            self._profile_key = user_input[_FIELD_PROFILE_KEY]
            return await self.async_step_profile_edit()
        return self.async_show_form(
            step_id="profile_manage",
            data_schema=vol.Schema(
                {vol.Required(_FIELD_PROFILE_KEY): _select(self._profile_options())}
            ),
        )

    async def async_step_profile_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit profile metadata and profile-specific stays durations."""
        key = self._profile_key
        config = self._current()
        if (
            key not in config[const.CONF_PROFILES]
            or key == const.PROFILE_TRANSITION_SOURCE
        ):
            return self.async_abort(reason="unknown_profile")
        profile = config[const.CONF_PROFILES][key]
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(_FIELD_DELETE_PROFILE, False):
                if key == const.PROFILE_DEFAULT:
                    errors["base"] = "cannot_delete_default"
                else:
                    del config[const.CONF_PROFILES][key]
                    config[const.CONF_MODE_PROFILES] = {
                        mode: value
                        for mode, value in config[const.CONF_MODE_PROFILES].items()
                        if value != key
                    }
                    config[const.CONF_PERIODS] = [
                        period
                        for period in config[const.CONF_PERIODS]
                        if period.get("profile") != key
                    ]
                    return self._finish()
            else:
                profile["name"] = user_input[_FIELD_PROFILE_NAME].strip() or key
                for field, key_name in (
                    (_FIELD_PROFILE_MOTION_STAY, "motion_stay_seconds"),
                    (_FIELD_PROFILE_CONTACT_STAY, "contact_stay_seconds"),
                ):
                    if field in user_input:
                        profile[key_name] = user_input[field]
                    else:
                        profile.pop(key_name, None)
                return self._finish()
        return self.async_show_form(
            step_id="profile_edit",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        _FIELD_PROFILE_NAME, default=profile.get("name", key)
                    ): _text(),
                    _optional(
                        _FIELD_PROFILE_MOTION_STAY,
                        profile.get(
                            "motion_stay_seconds",
                            config[const.CONF_TURN_OFF][const.CONF_MOTION_STAY_SECONDS],
                        ),
                    ): _number(unit="s"),
                    _optional(
                        _FIELD_PROFILE_CONTACT_STAY,
                        profile.get(
                            "contact_stay_seconds",
                            config[const.CONF_TURN_OFF][
                                const.CONF_CONTACT_STAY_SECONDS
                            ],
                        ),
                    ): _number(unit="s"),
                    _optional(_FIELD_DELETE_PROFILE, False): _boolean(),
                }
            ),
            errors=errors,
            description_placeholders={"profile": str(profile.get("name", key))},
        )

    def _current_capture_targets(self) -> dict[str, dict[str, Any]]:
        """Capture only currently available, stateful controlled devices."""
        targets: dict[str, dict[str, Any]] = {}
        for entity_id in self._current()[const.CONF_CONTROLLED_ENTITIES]:
            if domain_of(entity_id) in {"button", "input_button"}:
                continue
            state = self.hass.states.get(entity_id)
            if state is None or state.state in {"unknown", "unavailable"}:
                continue
            targets[entity_id] = capture_target(state)
        return targets

    async def async_step_profile_capture(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Capture current values into one table of an existing profile."""
        config = self._current()
        profile_options = self._profile_options()
        if not profile_options:
            return self.async_abort(reason="no_profiles")
        errors: dict[str, str] = {}
        if user_input is not None:
            profile_key = str(user_input.get(_FIELD_PROFILE_KEY, ""))
            capture_table = user_input.get(_FIELD_PROFILE_CAPTURE_TABLE)
            if (
                profile_key == const.PROFILE_TRANSITION_SOURCE
                or profile_key not in config[const.CONF_PROFILES]
            ):
                errors[_FIELD_PROFILE_KEY] = "invalid_capture_profile"
            elif capture_table not in {
                _CAPTURE_TABLE_ACTIVATION,
                _CAPTURE_TABLE_PRESET_OFF,
            }:
                errors[_FIELD_PROFILE_CAPTURE_TABLE] = "invalid_profile_capture_table"
            else:
                targets = self._current_capture_targets()
                if not targets:
                    errors["base"] = "no_available_capture_devices"
                else:
                    table_key = (
                        const.CONF_OFF_TARGETS
                        if capture_table == _CAPTURE_TABLE_PRESET_OFF
                        else const.CONF_ACTIVATION_TARGETS
                    )
                    profile = config[const.CONF_PROFILES][profile_key]
                    table = profile.get(table_key)
                    if not isinstance(table, dict):
                        table = {}
                        profile[table_key] = table
                    table.update(targets)
                    return self._finish()
        return self.async_show_form(
            step_id="profile_capture",
            data_schema=vol.Schema(
                {
                    vol.Required(_FIELD_PROFILE_KEY): _select(profile_options),
                    vol.Required(
                        _FIELD_PROFILE_CAPTURE_TABLE,
                        default=_CAPTURE_TABLE_ACTIVATION,
                    ): _select(
                        [_CAPTURE_TABLE_ACTIVATION, _CAPTURE_TABLE_PRESET_OFF],
                        translation_key="profile_capture_table",
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_capture_profile(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input[_FIELD_PROFILE_NAME].strip()
            key = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
            if not key:
                errors["base"] = "invalid_profile_name"
            elif key in {
                const.PROFILE_DEFAULT,
                const.PROFILE_TRANSITION_SOURCE,
            }:
                errors["base"] = "reserved_profile"
            elif key in config[const.CONF_PROFILES] and not user_input.get(
                _FIELD_REPLACE_PROFILE, False
            ):
                errors["base"] = "profile_exists"
            else:
                activation_targets: dict[str, Any] = {}
                for entity_id in config[const.CONF_CONTROLLED_ENTITIES]:
                    state = self.hass.states.get(entity_id)
                    settings = config[const.CONF_DEVICE_SETTINGS][entity_id]
                    activation_targets[entity_id] = (
                        capture_target(state)
                        if state is not None
                        and state.state not in {"unknown", "unavailable"}
                        else deepcopy(settings.get(const.CONF_TARGET, {"state": "on"}))
                    )
                existing = config[const.CONF_PROFILES].get(key)
                if existing is not None:
                    # Re-capture is intentionally narrow: profile Turn Off
                    # targets, row overrides, timing, display name, and any
                    # imported metadata belong to other editors.
                    profile = deepcopy(existing)
                    profile[const.CONF_ACTIVATION_TARGETS] = activation_targets
                else:
                    off_targets: dict[str, Any] = {}
                    profile_device_settings: dict[str, Any] = {}
                    for entity_id in config[const.CONF_CONTROLLED_ENTITIES]:
                        settings = config[const.CONF_DEVICE_SETTINGS][entity_id]
                        off_targets[entity_id] = deepcopy(
                            settings.get("off_target") or default_off_target(entity_id)
                        )
                        profile_device_settings[entity_id] = {
                            field_key: deepcopy(settings.get(field_key, default))
                            for field_key, default in (
                                (const.CONF_ACTIVATE, True),
                                (const.CONF_TURN_OFF, True),
                                (const.CONF_FORCE, False),
                                (const.CONF_CONTROL_AS, "auto"),
                            )
                        }
                    profile = {
                        "name": name,
                        const.CONF_ACTIVATION_TARGETS: activation_targets,
                        const.CONF_OFF_TARGETS: off_targets,
                        const.CONF_DEVICE_SETTINGS: profile_device_settings,
                        "motion_stay_seconds": config[const.CONF_TURN_OFF][
                            const.CONF_MOTION_STAY_SECONDS
                        ],
                        "contact_stay_seconds": config[const.CONF_TURN_OFF][
                            const.CONF_CONTACT_STAY_SECONDS
                        ],
                    }
                config[const.CONF_PROFILES][key] = profile
                return self._finish()
        return self.async_show_form(
            step_id="capture_profile",
            data_schema=vol.Schema(
                {
                    vol.Required(_FIELD_PROFILE_NAME): _text(),
                    _optional(_FIELD_REPLACE_PROFILE, False): _boolean(),
                }
            ),
            errors=errors,
        )

    def _profile_options(self) -> list[selector.SelectOptionDict]:
        return [
            {"value": key, "label": str(profile.get("name", key))}
            for key, profile in self._current()[const.CONF_PROFILES].items()
            if key != const.PROFILE_TRANSITION_SOURCE
        ]

    async def async_step_profiles(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        errors: dict[str, str] = {}
        mode_entity = config.get(const.CONF_MODE_ENTITY)
        rows = [
            {"mode": mode, "profile": profile}
            for mode, profile in config.get(const.CONF_MODE_PROFILES, {}).items()
        ]
        if user_input is not None:
            strategy = user_input.get(
                const.CONF_PROFILE_STRATEGY,
                config.get(
                    const.CONF_PROFILE_STRATEGY,
                    const.PROFILE_STRATEGY_DEFAULT,
                ),
            )
            mode_entity = user_input.get(const.CONF_MODE_ENTITY)
            rows = user_input.get(_FIELD_MODE_PROFILE_ROWS, [])
            if strategy == const.PROFILE_STRATEGY_MODE and not mode_entity:
                errors["base"] = "mode_entity_required"
            elif any(
                row.get("profile") == const.PROFILE_TRANSITION_SOURCE
                or row.get("profile") not in config[const.CONF_PROFILES]
                for row in rows
                if row.get("profile")
            ):
                errors["base"] = "invalid_mode_profile"
            else:
                config[const.CONF_PROFILE_STRATEGY] = strategy
                config[const.CONF_MODE_ENTITY] = mode_entity
                config[const.CONF_MODE_PROFILES] = {
                    str(row["mode"]): str(row["profile"])
                    for row in rows
                    if row.get("mode") and row.get("profile")
                }
                return self._finish()

        available_modes = _state_string_options(self.hass, mode_entity, "options")
        mode_selector = _mode_value_selector(
            available_modes,
            [row.get("mode") for row in rows if isinstance(row, Mapping)],
            multiple=False,
        )
        row_selector = selector.ObjectSelector(
            selector.ObjectSelectorConfig(
                multiple=True,
                label_field="mode",
                translation_key="mode_profile_row",
                fields={
                    "mode": {
                        "required": True,
                        "selector": mode_selector,
                    },
                    "profile": {
                        "required": True,
                        "selector": _select(self._profile_options()),
                    },
                },
            )
        )
        return self.async_show_form(
            step_id="profiles",
            data_schema=vol.Schema(
                {
                    _optional(
                        const.CONF_PROFILE_STRATEGY,
                        config.get(
                            const.CONF_PROFILE_STRATEGY,
                            const.PROFILE_STRATEGY_DEFAULT,
                        ),
                    ): _select(
                        [
                            const.PROFILE_STRATEGY_DEFAULT,
                            const.PROFILE_STRATEGY_MODE,
                            const.PROFILE_STRATEGY_PERIOD,
                        ],
                        translation_key="profile_strategy",
                    ),
                    _optional(
                        const.CONF_MODE_ENTITY,
                        mode_entity,
                    ): _single_entity(["input_select", "select"]),
                    _optional(_FIELD_MODE_PROFILE_ROWS, rows): row_selector,
                }
            ),
            errors=errors,
        )

    async def async_step_capture_transition_source(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Capture Hubitat's reserved Create Transition source table T."""
        config = self._current()
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(_FIELD_CONFIRM_TRANSITION_SOURCE_CAPTURE) is not True:
                errors["base"] = "transition_source_confirmation_required"
            else:
                targets = self._current_capture_targets()
                controlled = set(config[const.CONF_CONTROLLED_ENTITIES])
                targets = {
                    entity_id: target
                    for entity_id, target in targets.items()
                    if entity_id in controlled
                    and domain_of(entity_id) not in {"button", "input_button"}
                    and isinstance(target, Mapping)
                    and bool(target)
                }
                if not targets:
                    errors["base"] = "no_available_capture_devices"
                else:
                    existing = config[const.CONF_PROFILES].get(
                        const.PROFILE_TRANSITION_SOURCE
                    )
                    source = (
                        deepcopy(dict(existing))
                        if isinstance(existing, Mapping)
                        else {}
                    )
                    source.setdefault("name", "Transition Source (T)")
                    source[const.CONF_ACTIVATION_TARGETS] = targets
                    source.setdefault(const.CONF_OFF_TARGETS, {})
                    source.setdefault(const.CONF_DEVICE_SETTINGS, {})
                    config[const.CONF_PROFILES][const.PROFILE_TRANSITION_SOURCE] = (
                        source
                    )
                    config[const.CONF_SCENE_TRANSITION].update(
                        {
                            const.CONF_FROM_PROFILE: (const.PROFILE_TRANSITION_SOURCE),
                            const.CONF_TO_PROFILE: "active",
                        }
                    )
                    return self._finish()
        return self.async_show_form(
            step_id="capture_transition_source",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        _FIELD_CONFIRM_TRANSITION_SOURCE_CAPTURE,
                        default=False,
                    ): _boolean()
                }
            ),
            errors=errors,
        )

    def _scene_transition_schema(self, values: Mapping[str, Any]) -> vol.Schema:
        """Build Hubitat's captured-source-to-current-target transition editor."""
        defaults = DEFAULT_CONFIG[const.CONF_SCENE_TRANSITION]
        return vol.Schema(
            {
                _optional(
                    const.CONF_ENABLED,
                    values.get(const.CONF_ENABLED, defaults[const.CONF_ENABLED]),
                ): _boolean(),
                _optional(
                    const.CONF_DURATION,
                    values.get(const.CONF_DURATION, defaults[const.CONF_DURATION]),
                ): _number(0, 86400, 0.1, "s"),
                _optional(
                    const.CONF_INTERVAL,
                    values.get(const.CONF_INTERVAL, defaults[const.CONF_INTERVAL]),
                ): _number(0, 86400, 0.1, "s"),
                _optional(
                    const.CONF_STOP_ENTITY,
                    values.get(const.CONF_STOP_ENTITY),
                ): _single_entity(["switch", "input_boolean"]),
            }
        )

    def _scene_transition_errors(self, values: Mapping[str, Any]) -> dict[str, str]:
        """Validate references and timing when a scene transition is enabled."""
        if not values.get(const.CONF_ENABLED):
            return {}
        errors: dict[str, str] = {}
        source = (
            self._current()
            .get(const.CONF_PROFILES, {})
            .get(const.PROFILE_TRANSITION_SOURCE)
        )
        source_targets = (
            source.get(const.CONF_ACTIVATION_TARGETS)
            if isinstance(source, Mapping)
            else None
        )
        if not isinstance(source_targets, Mapping) or not source_targets:
            errors[const.CONF_ENABLED] = "transition_source_required"
        for key, error in (
            (const.CONF_DURATION, "transition_duration_positive"),
            (const.CONF_INTERVAL, "transition_interval_positive"),
        ):
            try:
                if float(values.get(key, 0)) <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                errors[key] = error
        return errors

    async def async_step_scene_transition(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        values = config[const.CONF_SCENE_TRANSITION]
        errors: dict[str, str] = {}
        if user_input is not None:
            values = _replace_section(values, user_input)
            # Old development builds exposed arbitrary source/destination
            # profiles. Canonical Room Lighting always starts at captured T and
            # resolves the normal mode/period/default Activation table at run time.
            values[const.CONF_FROM_PROFILE] = const.PROFILE_TRANSITION_SOURCE
            values[const.CONF_TO_PROFILE] = "active"
            if const.CONF_STOP_ENTITY not in user_input:
                values[const.CONF_STOP_ENTITY] = None
            errors = self._scene_transition_errors(values)
            if not errors:
                config[const.CONF_SCENE_TRANSITION] = values
                return self._finish()
        return self.async_show_form(
            step_id="scene_transition",
            data_schema=self._scene_transition_schema(values),
            errors=errors,
        )

    def _day_group_options(self) -> list[selector.SelectOptionDict]:
        """Return stable day-group IDs with user-facing names."""
        return [
            {"value": key, "label": str(group.get("name") or key)}
            for key, group in self._current().get(const.CONF_DAY_GROUPS, {}).items()
        ]

    @staticmethod
    def _day_group_schema(values: Mapping[str, Any]) -> vol.Schema:
        """Build the shared named day-group add/edit form."""
        return vol.Schema(
            {
                vol.Required(
                    _FIELD_DAY_GROUP_NAME,
                    default=str(values.get(_FIELD_DAY_GROUP_NAME, "")),
                ): _text(),
                _optional(
                    _FIELD_DAY_GROUP_WEEKDAYS,
                    values.get(_FIELD_DAY_GROUP_WEEKDAYS, []),
                ): _select(_WEEKDAYS, translation_key="weekdays", multiple=True),
            }
        )

    def _validate_day_group(
        self,
        user_input: Mapping[str, Any],
        *,
        editing_id: str | None = None,
    ) -> tuple[str | None, dict[str, Any] | None, dict[str, str]]:
        """Validate a named day group while preserving its stable ID."""
        errors: dict[str, str] = {}
        name = str(user_input.get(_FIELD_DAY_GROUP_NAME, "")).strip()
        proposed_id = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        if not proposed_id:
            errors[_FIELD_DAY_GROUP_NAME] = "invalid_day_group_name"

        raw_weekdays = user_input.get(_FIELD_DAY_GROUP_WEEKDAYS, [])
        if isinstance(raw_weekdays, (list, tuple, set)):
            weekdays = list(dict.fromkeys(str(day) for day in raw_weekdays))
        else:
            weekdays = []
        if not weekdays:
            errors[_FIELD_DAY_GROUP_WEEKDAYS] = "day_group_weekdays_required"
        elif any(day not in _WEEKDAYS for day in weekdays):
            errors[_FIELD_DAY_GROUP_WEEKDAYS] = "invalid_day_group_weekdays"

        group_id = editing_id or proposed_id
        groups = self._current().get(const.CONF_DAY_GROUPS, {})
        duplicate_name = any(
            key != editing_id
            and re.sub(
                r"[^a-z0-9]+",
                "_",
                str(group.get("name") or key).lower(),
            ).strip("_")
            == proposed_id
            for key, group in groups.items()
        )
        if proposed_id and (
            duplicate_name or (editing_id is None and proposed_id in groups)
        ):
            errors[_FIELD_DAY_GROUP_NAME] = "day_group_exists"
        if errors:
            return None, None, errors
        return group_id, {"name": name, "weekdays": weekdays}, {}

    @staticmethod
    def _period_schedule_key(period: Mapping[str, Any]) -> tuple[str, float] | None:
        """Return the effective recurring boundary used for collision checks."""
        start_event = str(period.get(const.CONF_PERIOD_START_EVENT, "time")).lower()
        if start_event not in {"time", "sunrise", "sunset"}:
            return None
        try:
            offset = float(period.get(const.CONF_PERIOD_START_OFFSET, 0) or 0)
        except (TypeError, ValueError):
            return None
        if not isfinite(offset) or abs(offset) > 86400:
            return None
        offset = float(round(offset))
        if start_event != "time":
            return start_event, offset
        try:
            parsed = time.fromisoformat(str(period.get("start")))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is not None:
            return None
        start_seconds = parsed.hour * 3600 + parsed.minute * 60 + parsed.second
        return "time", (start_seconds + offset) % 86400

    @classmethod
    def _period_schedule_weekdays(
        cls, config: Mapping[str, Any], period: Mapping[str, Any]
    ) -> set[str]:
        """Return weekdays after a fixed offset crosses midnight."""
        weekdays = set(effective_period_weekdays(config, period))
        schedule_key = cls._period_schedule_key(period)
        if schedule_key is None or schedule_key[0] != "time":
            return weekdays
        try:
            parsed = time.fromisoformat(str(period.get("start")))
            offset = float(period.get(const.CONF_PERIOD_START_OFFSET, 0) or 0)
        except (TypeError, ValueError):
            return weekdays
        start_seconds = parsed.hour * 3600 + parsed.minute * 60 + parsed.second
        day_shift = int((start_seconds + offset) // 86400)
        if day_shift == 0:
            return weekdays
        return {
            _WEEKDAYS[(_WEEKDAYS.index(weekday) + day_shift) % len(_WEEKDAYS)]
            for weekday in weekdays
        }

    @classmethod
    def _period_schedule_has_conflict(cls, config: Mapping[str, Any]) -> bool:
        """Return whether two period starts collide on an effective weekday."""
        periods = config.get(const.CONF_PERIODS, [])
        for index, period in enumerate(periods):
            schedule_key = cls._period_schedule_key(period)
            if schedule_key is None:
                continue
            weekdays = cls._period_schedule_weekdays(config, period)
            for other in periods[index + 1 :]:
                if schedule_key == cls._period_schedule_key(
                    other
                ) and weekdays.intersection(
                    cls._period_schedule_weekdays(config, other)
                ):
                    return True
        return False

    async def async_step_day_groups(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show CRUD actions for reusable named weekday sets."""
        options = ["day_group_add"]
        if self._current().get(const.CONF_DAY_GROUPS):
            options.extend(["day_group_edit", "day_group_delete"])
        return self.async_show_menu(step_id="day_groups", menu_options=options)

    async def async_step_day_group_add(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        values: Mapping[str, Any] = user_input or {}
        errors: dict[str, str] = {}
        if user_input is not None:
            group_id, group, errors = self._validate_day_group(user_input)
            if group_id is not None and group is not None:
                config.setdefault(const.CONF_DAY_GROUPS, {})[group_id] = group
                return self._finish()
        return self.async_show_form(
            step_id="day_group_add",
            data_schema=self._day_group_schema(values),
            errors=errors,
        )

    async def async_step_day_group_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        groups = self._current().get(const.CONF_DAY_GROUPS, {})
        if not groups:
            return self.async_abort(reason="no_day_groups")
        errors: dict[str, str] = {}
        if user_input is not None:
            group_id = str(user_input.get(_FIELD_DAY_GROUP_ID, ""))
            if group_id not in groups:
                errors["base"] = "invalid_day_group_selection"
            else:
                self._day_group_id = group_id
                return await self.async_step_day_group_edit_settings()
        return self.async_show_form(
            step_id="day_group_edit",
            data_schema=vol.Schema(
                {vol.Required(_FIELD_DAY_GROUP_ID): _select(self._day_group_options())}
            ),
            errors=errors,
        )

    async def async_step_day_group_edit_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        group_id = self._day_group_id
        groups = config.get(const.CONF_DAY_GROUPS, {})
        if group_id not in groups:
            return self.async_abort(reason="unknown_day_group")
        group = groups[group_id]
        values: Mapping[str, Any] = user_input or {
            _FIELD_DAY_GROUP_NAME: group.get("name", group_id),
            _FIELD_DAY_GROUP_WEEKDAYS: group.get("weekdays", []),
        }
        errors: dict[str, str] = {}
        if user_input is not None:
            _, updated, errors = self._validate_day_group(
                user_input, editing_id=group_id
            )
            if updated is not None:
                previous = groups[group_id]
                conflict_before = self._period_schedule_has_conflict(config)
                groups[group_id] = updated
                if not conflict_before and self._period_schedule_has_conflict(config):
                    groups[group_id] = previous
                    errors["base"] = "day_group_period_conflict"
                else:
                    return self._finish()
        return self.async_show_form(
            step_id="day_group_edit_settings",
            data_schema=self._day_group_schema(values),
            errors=errors,
        )

    async def async_step_day_group_delete(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        groups = config.get(const.CONF_DAY_GROUPS, {})
        if not groups:
            return self.async_abort(reason="no_day_groups")
        errors: dict[str, str] = {}
        if user_input is not None:
            group_id = str(user_input.get(_FIELD_DAY_GROUP_ID, ""))
            if group_id not in groups:
                errors["base"] = "invalid_day_group_selection"
            elif any(
                group_id in (period.get(const.CONF_PERIOD_DAY_GROUPS) or [])
                for period in config.get(const.CONF_PERIODS, [])
            ):
                errors["base"] = "day_group_in_use"
            else:
                del groups[group_id]
                return self._finish()
        return self.async_show_form(
            step_id="day_group_delete",
            data_schema=vol.Schema(
                {vol.Required(_FIELD_DAY_GROUP_ID): _select(self._day_group_options())}
            ),
            errors=errors,
        )

    def _period_options(self) -> list[selector.SelectOptionDict]:
        """Return stable indexes with human-readable period labels."""
        return [
            {
                "value": str(index),
                "label": self._period_option_label(period),
            }
            for index, period in enumerate(self._current().get(const.CONF_PERIODS, []))
        ]

    @staticmethod
    def _period_option_label(period: Mapping[str, Any]) -> str:
        """Describe a fixed or solar period without showing an irrelevant clock."""
        name = period.get("name") or period.get("profile", "default")
        event = period.get(const.CONF_PERIOD_START_EVENT, "time")
        start = f" {period.get('start', '00:00')}" if event == "time" else ""
        offset = float(period.get(const.CONF_PERIOD_START_OFFSET, 0) or 0)
        return f"{name} | {event}{start} ({offset:+g}s)"

    def _period_schema(self, values: Mapping[str, Any]) -> vol.Schema:
        """Build the shared add/edit form while retaining submitted values."""
        # Home Assistant cannot dynamically hide a selector in the same form,
        # so the clock field stays visible but optional. It is required only
        # when Fixed time is selected and is ignored for sunrise/sunset.
        start_marker: vol.Marker = _optional(
            _FIELD_PERIOD_START, values.get(_FIELD_PERIOD_START)
        )
        profile_marker: vol.Marker = vol.Required(_FIELD_PERIOD_PROFILE)
        if values.get(_FIELD_PERIOD_PROFILE) is not None:
            profile_marker = vol.Required(
                _FIELD_PERIOD_PROFILE,
                default=deepcopy(values[_FIELD_PERIOD_PROFILE]),
            )
        day_group_options = self._day_group_options()
        weekday_default = values.get(
            _FIELD_PERIOD_WEEKDAYS,
            [] if day_group_options else _WEEKDAYS,
        )
        fields: dict[vol.Marker, Any] = {
            _optional(_FIELD_PERIOD_NAME, values.get(_FIELD_PERIOD_NAME)): _text(),
            _optional(
                _FIELD_PERIOD_START_EVENT,
                values.get(_FIELD_PERIOD_START_EVENT, "time"),
            ): _select(["time", "sunrise", "sunset"], translation_key="time_event"),
            start_marker: selector.TimeSelector(),
            _optional(
                _FIELD_PERIOD_START_OFFSET,
                values.get(_FIELD_PERIOD_START_OFFSET, 0),
            ): _number(-86400, 86400, 60, "s"),
        }
        if day_group_options:
            fields[
                _optional(
                    _FIELD_PERIOD_DAY_GROUPS,
                    values.get(_FIELD_PERIOD_DAY_GROUPS, []),
                )
            ] = _select(day_group_options, multiple=True)
        fields[_optional(_FIELD_PERIOD_WEEKDAYS, weekday_default)] = _select(
            _WEEKDAYS, translation_key="weekdays", multiple=True
        )
        fields[profile_marker] = _select(self._profile_options())
        return vol.Schema(fields)

    def _validate_period(
        self,
        user_input: Mapping[str, Any],
        *,
        editing_index: int | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """Validate and normalize an add/edit period submission."""
        errors: dict[str, str] = {}

        start_event = str(user_input.get(_FIELD_PERIOD_START_EVENT, "time")).lower()
        if start_event not in {"time", "sunrise", "sunset"}:
            errors[_FIELD_PERIOD_START_EVENT] = "invalid_period_start_event"
        start = "00:00:00"
        if start_event == "time":
            start_value = _json_safe(user_input.get(_FIELD_PERIOD_START))
            try:
                parsed_start = time.fromisoformat(str(start_value))
                if parsed_start.tzinfo is not None:
                    raise ValueError
                start = parsed_start.replace(microsecond=0).isoformat()
            except (TypeError, ValueError):
                start = ""
                errors[_FIELD_PERIOD_START] = "invalid_period_start"
        try:
            start_offset = float(user_input.get(_FIELD_PERIOD_START_OFFSET, 0) or 0)
        except (TypeError, ValueError):
            start_offset = 0.0
            errors[_FIELD_PERIOD_START_OFFSET] = "invalid_period_start_offset"
        if (
            not isfinite(start_offset)
            or abs(start_offset) > 86400
            or not start_offset.is_integer()
        ):
            start_offset = 0.0
            errors[_FIELD_PERIOD_START_OFFSET] = "invalid_period_start_offset"
        start_offset = float(round(start_offset))

        raw_day_groups = user_input.get(_FIELD_PERIOD_DAY_GROUPS, [])
        if isinstance(raw_day_groups, (list, tuple, set)):
            day_group_ids = list(
                dict.fromkeys(str(group_id) for group_id in raw_day_groups)
            )
        else:
            day_group_ids = []
        known_day_groups = self._current().get(const.CONF_DAY_GROUPS, {})
        if any(group_id not in known_day_groups for group_id in day_group_ids):
            errors[_FIELD_PERIOD_DAY_GROUPS] = "invalid_period_day_groups"

        raw_weekdays = user_input.get(_FIELD_PERIOD_WEEKDAYS, [])
        if isinstance(raw_weekdays, (list, tuple, set)):
            weekdays = list(dict.fromkeys(str(day) for day in raw_weekdays))
        else:
            weekdays = []
        if not weekdays and not day_group_ids:
            errors[_FIELD_PERIOD_WEEKDAYS] = "period_weekdays_required"
        if any(day not in _WEEKDAYS for day in weekdays):
            errors[_FIELD_PERIOD_WEEKDAYS] = "invalid_period_weekdays"

        profile = str(user_input.get(_FIELD_PERIOD_PROFILE, ""))
        if (
            profile not in self._current().get(const.CONF_PROFILES, {})
            or profile == const.PROFILE_TRANSITION_SOURCE
        ):
            errors[_FIELD_PERIOD_PROFILE] = "invalid_period_profile"

        candidate = {
            "name": str(user_input.get(_FIELD_PERIOD_NAME, "")).strip(),
            "start": start,
            const.CONF_PERIOD_START_EVENT: start_event,
            const.CONF_PERIOD_START_OFFSET: start_offset,
            const.CONF_PERIOD_DAY_GROUPS: day_group_ids,
            "weekdays": weekdays,
            "profile": profile,
        }
        effective_weekdays = set(effective_period_weekdays(self._current(), candidate))
        schedule_weekdays = self._period_schedule_weekdays(self._current(), candidate)
        if day_group_ids and not effective_weekdays:
            errors[_FIELD_PERIOD_DAY_GROUPS] = "empty_period_day_groups"

        if (
            start
            and effective_weekdays
            and not {
                _FIELD_PERIOD_DAY_GROUPS,
                _FIELD_PERIOD_WEEKDAYS,
                _FIELD_PERIOD_START_EVENT,
                _FIELD_PERIOD_START_OFFSET,
            }.intersection(errors)
        ):
            schedule_key = self._period_schedule_key(candidate)
            for index, period in enumerate(self._current().get(const.CONF_PERIODS, [])):
                if index == editing_index:
                    continue
                if self._period_schedule_key(period) != schedule_key:
                    continue
                other_weekdays = self._period_schedule_weekdays(self._current(), period)
                if schedule_weekdays.intersection(other_weekdays):
                    errors["base"] = "period_schedule_conflict"
                    break

        if errors:
            return None, errors
        return candidate, {}

    @staticmethod
    def _period_form_values(period: Mapping[str, Any]) -> dict[str, Any]:
        """Map stored period keys to config-flow field keys."""
        return {
            _FIELD_PERIOD_NAME: period.get("name", ""),
            _FIELD_PERIOD_START: period.get("start"),
            _FIELD_PERIOD_START_EVENT: period.get(
                const.CONF_PERIOD_START_EVENT, "time"
            ),
            _FIELD_PERIOD_START_OFFSET: period.get(const.CONF_PERIOD_START_OFFSET, 0),
            _FIELD_PERIOD_DAY_GROUPS: period.get(const.CONF_PERIOD_DAY_GROUPS) or [],
            _FIELD_PERIOD_WEEKDAYS: period.get("weekdays")
            or ([] if period.get(const.CONF_PERIOD_DAY_GROUPS) else _WEEKDAYS),
            _FIELD_PERIOD_PROFILE: period.get("profile"),
        }

    async def async_step_periods(
        self, _user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        options = ["period_add"]
        if self._current().get(const.CONF_PERIODS):
            options.extend(["period_edit", "period_delete"])
        return self.async_show_menu(step_id="periods", menu_options=options)

    async def async_step_period_add(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        config = self._current()
        values: Mapping[str, Any] = user_input or {}
        errors: dict[str, str] = {}
        if user_input is not None:
            period, errors = self._validate_period(user_input)
            if period is not None:
                config.setdefault(const.CONF_PERIODS, []).append(period)
                return self._finish()
        return self.async_show_form(
            step_id="period_add",
            data_schema=self._period_schema(values),
            errors=errors,
        )

    async def async_step_period_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        periods = self._current().get(const.CONF_PERIODS, [])
        if not periods:
            return self.async_abort(reason="no_periods")
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                index = int(user_input[_FIELD_PERIOD_INDEX])
                if index < 0 or index >= len(periods):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                errors["base"] = "invalid_period_selection"
            else:
                self._period_index = index
                return await self.async_step_period_edit_settings()
        return self.async_show_form(
            step_id="period_edit",
            data_schema=vol.Schema(
                {vol.Required(_FIELD_PERIOD_INDEX): _select(self._period_options())}
            ),
            errors=errors,
        )

    async def async_step_period_edit_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        periods = self._current().get(const.CONF_PERIODS, [])
        if self._period_index is None or not 0 <= self._period_index < len(periods):
            return self.async_abort(reason="unknown_period")
        values = (
            user_input
            if user_input is not None
            else self._period_form_values(periods[self._period_index])
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            period, errors = self._validate_period(
                user_input, editing_index=self._period_index
            )
            if period is not None:
                periods[self._period_index] = period
                return self._finish()
        return self.async_show_form(
            step_id="period_edit_settings",
            data_schema=self._period_schema(values),
            errors=errors,
        )

    async def async_step_period_delete(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        periods = self._current().get(const.CONF_PERIODS, [])
        if not periods:
            return self.async_abort(reason="no_periods")
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                index = int(user_input[_FIELD_PERIOD_INDEX])
                if index < 0 or index >= len(periods):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                errors["base"] = "invalid_period_selection"
            else:
                periods.pop(index)
                return self._finish()
        return self.async_show_form(
            step_id="period_delete",
            data_schema=vol.Schema(
                {vol.Required(_FIELD_PERIOD_INDEX): _select(self._period_options())}
            ),
            errors=errors,
        )

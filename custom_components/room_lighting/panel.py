"""Admin-only Room Lighting configuration panel and WebSocket API."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import time
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from typing import Any
from uuid import uuid4

import voluptuous as vol
from homeassistant.components import panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigSubentry
from homeassistant.core import HomeAssistant, callback, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from .const import (
    CONF_ACTIVATE,
    CONF_ACTIVATION_TARGETS,
    CONF_CONTROL_AS,
    CONF_CONTROLLED_ENTITIES,
    CONF_DEVICE_SETTINGS,
    CONF_FORCE,
    CONF_MODE_ENTITY,
    CONF_MODE_PROFILES,
    CONF_NAME,
    CONF_OFF_TARGETS,
    CONF_PROFILE_STRATEGY,
    CONF_PROFILES,
    CONF_TARGET,
    CONF_TURN_OFF,
    DOMAIN,
    NAME,
    PROFILE_DEFAULT,
    PROFILE_MODE_INACTIVE,
    PROFILE_STRATEGY_DEFAULT,
    PROFILE_STRATEGY_MODE,
    PROFILE_STRATEGY_PERIOD,
    PROFILE_TRANSITION_SOURCE,
    ROOM_STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
    SUBENTRY_TYPE_ROOM,
    VERSION,
)
from .hubitat_import import (
    HubitatImportError,
    build_import_review_audit,
    detect_hubitat_app_kind,
    normalize_hubitat_lighting_export,
    parse_hubitat_export,
)
from .manager import (
    RoomLightingManager,
    mark_entry_update_handled,
    room_config_from_subentry,
    room_id_for_subentry,
    room_subentry_data,
)
from .migration import root_entry
from .model import (
    DEFAULT_CONFIG,
    PERIOD_OFFSET_LIMIT_SECONDS,
    PERIOD_START_EVENTS,
    WEEKDAYS,
    default_off_target,
    domain_of,
    effective_period_weekdays,
    normalize_config,
    settings_for_entity,
    target_for_entity,
)

_URL_BASE = "/room_lighting_static"
_PANEL_URL = "room-lighting"
_PANEL_ELEMENT = "room-lighting-panel"
_MAX_MODES = 100
_MAX_MODE_LENGTH = 255
_MAX_CONTROLLED_ENTITIES = 256
_CONTROLLED_DOMAINS = {
    "button",
    "cover",
    "fan",
    "group",
    "input_boolean",
    "input_button",
    "light",
    "switch",
}
_TARGET_STATES = {
    "on",
    "off",
    "open",
    "closed",
    "position",
    "tilt",
    "press",
    "ignore",
}
_TARGET_KEYS = {
    "state",
    "brightness_pct",
    "brightness_pct_entity",
    "color_temp_kelvin",
    "color_temp_kelvin_entity",
    "rgb_color",
    "hs_color",
    "xy_color",
    "effect",
    "percentage",
    "position",
    "tilt_position",
}
_CONTROL_TYPES = {
    "auto",
    "switch",
    "dimmer",
    "color_temp",
    "rgb",
    "speed",
    "shade",
    "blind",
    "button",
}

_PROFILE_KEYS = {
    "name",
    CONF_ACTIVATION_TARGETS,
    CONF_OFF_TARGETS,
    CONF_DEVICE_SETTINGS,
    "motion_stay_enabled",
    "motion_stay_seconds",
    "contact_stay_enabled",
    "contact_stay_seconds",
}
_DEVICE_SETTING_KEYS = {
    CONF_ACTIVATE,
    CONF_TURN_OFF,
    CONF_FORCE,
    CONF_CONTROL_AS,
    CONF_TARGET,
    "off_target",
}
_PERIOD_KEYS = {
    "name",
    "start",
    "start_event",
    "start_offset_seconds",
    "day_group_ids",
    "weekdays",
    "profile",
}
_TIME_FIELDS = {"time", "day_time", "time_start", "time_end"}
_TIME_EVENT_FIELDS = {"time_event", "day_time_event"}
_AUTOMATION_TRIGGER_FIELDS = {
    "button_triggers",
    "toggle_triggers",
    "custom_triggers",
    "activation_triggers",
    "off_triggers",
    "disable_activation_triggers",
    "enable_activation_triggers",
    "disable_off_triggers",
    "enable_off_triggers",
    "capture_triggers",
}
_AUTOMATION_CONDITION_FIELDS = {
    "custom_conditions",
    "activation_conditions",
    "off_conditions",
}


def config_revision(config: Mapping[str, Any]) -> str:
    """Return a stable optimistic-lock revision for one normalized room."""
    encoded = json.dumps(
        config,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _entry_config(entry: ConfigEntry) -> dict[str, Any]:
    raw = dict(entry.data)
    raw.update(dict(entry.options))
    return normalize_config(raw)


def _string_options(hass: HomeAssistant, entity_id: str | None) -> list[str]:
    if not entity_id:
        return []
    state = hass.states.get(entity_id)
    if state is None:
        return []
    raw = state.attributes.get("options")
    if not isinstance(raw, (list, tuple, set)):
        return []
    return list(dict.fromkeys(str(value) for value in raw if str(value)))


def _mode_entity_options(hass: HomeAssistant) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for state in hass.states.async_all(["input_select", "select"]):
        result.append(
            {
                "entity_id": state.entity_id,
                "name": str(state.attributes.get("friendly_name") or state.entity_id),
            }
        )
    return sorted(result, key=lambda item: item["name"].casefold())


def _area_options(hass: HomeAssistant) -> list[dict[str, str]]:
    """Return loaded areas while keeping lightweight helper tests usable."""
    registry = ar.async_get(hass)
    if not hasattr(registry, "areas"):
        return []
    return [
        {"area_id": area.id, "name": area.name}
        for area in sorted(
            registry.async_list_areas(), key=lambda item: item.name.casefold()
        )
    ]


def _controlled_entity_options(
    hass: HomeAssistant, selected: Sequence[str]
) -> list[dict[str, Any]]:
    """Return supported live-state choices plus any retained unavailable IDs."""
    selected_set = set(selected)
    entity_ids = {
        state.entity_id for state in hass.states.async_all(list(_CONTROLLED_DOMAINS))
    }
    entity_ids.update(selected_set)

    result: list[dict[str, Any]] = []
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        name = state.attributes.get("friendly_name") if state is not None else None
        result.append(
            {
                "entity_id": entity_id,
                "domain": domain_of(entity_id),
                "name": str(name or entity_id),
                "available": state is not None and state.state != "unavailable",
                "selected": entity_id in selected_set,
            }
        )
    return sorted(
        result,
        key=lambda item: (item["name"].casefold(), item["entity_id"]),
    )


def _referenced_entity_ids(value: Any) -> set[str]:
    """Collect retained entity IDs so unavailable choices remain editable."""
    if isinstance(value, str):
        return {value} if valid_entity_id(value) else set()
    if isinstance(value, Mapping):
        result: set[str] = set()
        for key, item in value.items():
            if isinstance(key, str) and valid_entity_id(key):
                result.add(key)
            result.update(_referenced_entity_ids(item))
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        result: set[str] = set()
        for item in value:
            result.update(_referenced_entity_ids(item))
        return result
    return set()


def _entity_options(
    hass: HomeAssistant, config: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Return live, registered, and retained entities for complete panel forms."""
    entity_ids = {state.entity_id for state in hass.states.async_all()}
    registry = er.async_get(hass)
    if hasattr(registry, "entities"):
        entity_ids.update(registry.entities)
    entity_ids.update(_referenced_entity_ids(config))
    result: list[dict[str, Any]] = []
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        registry_entry = (
            registry.async_get(entity_id) if hasattr(registry, "entities") else None
        )
        result.append(
            {
                "entity_id": entity_id,
                "domain": domain_of(entity_id),
                "name": str(
                    (state.attributes.get("friendly_name") if state else None)
                    or (registry_entry.name if registry_entry else None)
                    or entity_id
                ),
                "device_class": (
                    state.attributes.get("device_class") if state else None
                ),
                "available": state is not None and state.state != "unavailable",
            }
        )
    return sorted(result, key=lambda item: (item["name"].casefold(), item["entity_id"]))


def _room_summary(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return compact section counts for the panel overview."""
    activation = config.get("activation", {})
    turn_off = config.get("turn_off", {})
    blockers_on = config.get("activation_blockers", {})
    blockers_off = config.get("off_blockers", {})

    def selected(section: Mapping[str, Any], groups: Sequence[Sequence[str]]) -> int:
        return sum(
            any(
                section.get(key) not in (None, False, 0, 0.0, "", [], {})
                for key in group
            )
            for group in groups
        )

    return {
        "activation_means": selected(
            activation,
            (
                ("motion_entities",),
                ("contact_entities",),
                ("contact_close_entities",),
                ("illuminance_entities",),
                ("switch_on_entities",),
                ("switch_off_entities",),
                ("button_entities", "button_triggers"),
                ("toggle_entities", "toggle_triggers"),
                ("arrival_entities",),
                ("acceleration_entities",),
                ("boolean_entities",),
                ("mode_values",),
                ("time",),
                ("lock_entities", "lock_locked_entities"),
                ("custom_triggers",),
                ("do_not_activate",),
            ),
        ),
        "turn_off_means": selected(
            turn_off,
            (
                ("any_motion_entities",),
                ("all_motion_entities",),
                ("any_contact_entities",),
                ("any_contact_open_entities",),
                ("all_contact_entities",),
                ("illuminance_entities",),
                ("switch_on_entities",),
                ("switch_off_entities",),
                ("button_entities", "button_triggers"),
                ("departure_entities",),
                ("lock_locked_entities", "lock_unlocked_entities"),
                ("mode_values",),
                ("time",),
                ("elapsed_seconds", "elapsed_entity"),
                ("custom_triggers",),
                ("do_not_turn_off",),
            ),
        ),
        "activation_blockers": selected(
            blockers_on,
            (
                ("switch_on_entities", "switch_off_entities"),
                ("contact_entities", "contact_close_entities"),
                ("illuminance_entities",),
                ("presence_entities",),
                ("time_start", "time_end"),
                ("mode_values",),
                ("manual_off",),
                ("custom_conditions",),
            ),
        ),
        "turn_off_blockers": selected(
            blockers_off,
            (
                ("switch_on_entities", "switch_off_entities"),
                ("contact_entities", "contact_close_entities"),
                ("motion_entities",),
                ("illuminance_entities",),
                ("presence_entities",),
                ("time_start", "time_end"),
                ("mode_values",),
                ("preexisting_on",),
                ("stays_pending",),
                ("custom_conditions",),
            ),
        ),
    }


def build_editor_payload(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry | None = None,
) -> dict[str, Any]:
    """Build the complete editor representation for one room subentry.

    ``subentry=None`` preserves the old helper contract for focused tests and
    does not participate in the root runtime architecture.
    """
    config = (
        room_config_from_subentry(subentry)
        if subentry is not None
        else _entry_config(entry)
    )
    mode_entity = config.get(CONF_MODE_ENTITY)
    available_modes = _string_options(hass, mode_entity)
    mappings = config.get(CONF_MODE_PROFILES, {})
    mode_values = list(dict.fromkeys([*available_modes, *mappings]))
    current_state = hass.states.get(mode_entity) if mode_entity else None
    if (
        current_state is not None
        and current_state.state not in {"unknown", "unavailable"}
        and current_state.state not in mode_values
    ):
        mode_values.append(current_state.state)

    devices: list[dict[str, Any]] = []
    for entity_id in config[CONF_CONTROLLED_ENTITIES]:
        state = hass.states.get(entity_id)
        base = config[CONF_DEVICE_SETTINGS][entity_id]
        devices.append(
            {
                "entity_id": entity_id,
                "domain": domain_of(entity_id),
                "name": str(
                    (state.attributes.get("friendly_name") or entity_id)
                    if state is not None
                    else entity_id
                ),
                "base_row": {
                    CONF_ACTIVATE: bool(base.get(CONF_ACTIVATE, True)),
                    CONF_TURN_OFF: bool(base.get(CONF_TURN_OFF, True)),
                    CONF_FORCE: bool(base.get(CONF_FORCE, False)),
                    CONF_CONTROL_AS: str(base.get(CONF_CONTROL_AS, "auto")),
                    "target": deepcopy(base.get(CONF_TARGET) or {"state": "on"}),
                    "off_target": deepcopy(
                        base.get("off_target") or default_off_target(entity_id)
                    ),
                },
            }
        )

    profiles = config[CONF_PROFILES]
    default_devices: dict[str, dict[str, Any]] = {}
    for entity_id in config[CONF_CONTROLLED_ENTITIES]:
        settings = settings_for_entity(config, PROFILE_DEFAULT, entity_id)
        default_devices[entity_id] = {
            CONF_ACTIVATE: bool(settings.get(CONF_ACTIVATE, True)),
            CONF_TURN_OFF: bool(settings.get(CONF_TURN_OFF, True)),
            CONF_FORCE: bool(settings.get(CONF_FORCE, False)),
            CONF_CONTROL_AS: str(settings.get(CONF_CONTROL_AS, "auto")),
            "target": target_for_entity(
                config, PROFILE_DEFAULT, entity_id, turning_off=False
            ),
            "off_target": target_for_entity(
                config, PROFILE_DEFAULT, entity_id, turning_off=True
            ),
        }
    modes: list[dict[str, Any]] = []
    for mode in mode_values:
        profile_key = mappings.get(mode)
        configured = bool(
            isinstance(profile_key, str)
            and profile_key in profiles
            and profile_key not in {PROFILE_TRANSITION_SOURCE, PROFILE_MODE_INACTIVE}
        )
        profile = profiles.get(profile_key, {}) if configured else {}
        rows: dict[str, Any] = {}
        for entity_id in config[CONF_CONTROLLED_ENTITIES]:
            if configured:
                settings = settings_for_entity(config, profile_key, entity_id)
                target = target_for_entity(
                    config, profile_key, entity_id, turning_off=False
                )
                off_target = target_for_entity(
                    config, profile_key, entity_id, turning_off=True
                )
            else:
                settings = deepcopy(config[CONF_DEVICE_SETTINGS][entity_id])
                settings.update(
                    {CONF_ACTIVATE: False, CONF_TURN_OFF: False, CONF_FORCE: False}
                )
                target = deepcopy(settings.get(CONF_TARGET) or {"state": "on"})
                off_target = deepcopy(
                    settings.get("off_target") or default_off_target(entity_id)
                )
            rows[entity_id] = {
                CONF_ACTIVATE: bool(settings.get(CONF_ACTIVATE, True)),
                CONF_TURN_OFF: bool(settings.get(CONF_TURN_OFF, True)),
                CONF_FORCE: bool(settings.get(CONF_FORCE, False)),
                CONF_CONTROL_AS: str(settings.get(CONF_CONTROL_AS, "auto")),
                "target": target,
                "off_target": off_target,
            }
        modes.append(
            {
                "mode": mode,
                "configured": configured,
                "profile_key": profile_key if configured else None,
                "orphaned": bool(available_modes and mode not in available_modes),
                "current": bool(
                    current_state is not None and current_state.state == mode
                ),
                "motion_stay_enabled": bool(
                    profile.get("motion_stay_enabled", configured)
                ),
                "motion_stay_seconds": float(
                    profile.get(
                        "motion_stay_seconds",
                        config[CONF_TURN_OFF].get("motion_stay_seconds", 60),
                    )
                    or 0
                ),
                "contact_stay_enabled": bool(
                    profile.get("contact_stay_enabled", configured)
                ),
                "contact_stay_seconds": float(
                    profile.get(
                        "contact_stay_seconds",
                        config[CONF_TURN_OFF].get("contact_stay_seconds", 60),
                    )
                    or 0
                ),
                "devices": rows,
            }
        )

    runtime = getattr(entry, "runtime_data", None)
    if subentry is not None and isinstance(runtime, RoomLightingManager):
        room_id = room_id_for_subentry(subentry)
        room = runtime.room_for_id(room_id)
        controller = room.controller if room is not None else None
        subentry_id = subentry.subentry_id
        title = subentry.title
    else:
        room_id = entry.entry_id
        controller = getattr(runtime, "controller", None)
        subentry_id = None
        title = entry.title
    return {
        # ``entry_id`` remains a response alias for the 0.3 frontend cache. New
        # commands use stable room_id and root_entry_id explicitly.
        "entry_id": room_id,
        "room_id": room_id,
        "root_entry_id": entry.entry_id,
        "subentry_id": subentry_id,
        "title": title,
        "revision": config_revision(config),
        "config": deepcopy(config),
        "name": config[CONF_NAME],
        "profile_strategy": config[CONF_PROFILE_STRATEGY],
        "mode_entity": mode_entity,
        "mode_entity_options": _mode_entity_options(hass),
        "entity_options": _entity_options(hass, config),
        "controlled_entity_options": _controlled_entity_options(
            hass, config[CONF_CONTROLLED_ENTITIES]
        ),
        "available_modes": available_modes,
        "current_mode": current_state.state if current_state is not None else None,
        "devices": devices,
        "default_devices": default_devices,
        "modes": modes,
        "summary": _room_summary(config),
        "status": deepcopy(controller.status) if controller is not None else None,
        "areas": _area_options(hass),
    }


def _finite_number(value: Any, minimum: float, maximum: float, path: str) -> float:
    if isinstance(value, bool):
        raise vol.Invalid(f"{path} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as err:
        raise vol.Invalid(f"{path} must be numeric") from err
    if not isfinite(number) or not minimum <= number <= maximum:
        raise vol.Invalid(f"{path} must be between {minimum:g} and {maximum:g}")
    return number


def _validate_sequence(
    value: Any,
    *,
    length: int,
    minimum: float,
    maximum: float,
    path: str,
) -> list[float]:
    if (
        not isinstance(value, Sequence)
        or isinstance(value, (str, bytes, bytearray))
        or len(value) != length
    ):
        raise vol.Invalid(f"{path} must contain exactly {length} values")
    return [_finite_number(part, minimum, maximum, path) for part in value]


def _validate_target(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise vol.Invalid(f"{path} must be an object")
    unknown = set(value) - _TARGET_KEYS
    if unknown:
        raise vol.Invalid(f"{path} contains unsupported fields: {sorted(unknown)!r}")
    state = str(value.get("state", "on"))
    if state not in _TARGET_STATES:
        raise vol.Invalid(f"{path}.state is invalid")
    result: dict[str, Any] = {"state": state}
    for key, bounds in {
        "brightness_pct": (0, 100),
        "color_temp_kelvin": (1000, 12000),
        "percentage": (0, 100),
        "position": (0, 100),
        "tilt_position": (0, 100),
    }.items():
        if key in value:
            number = _finite_number(value[key], *bounds, f"{path}.{key}")
            result[key] = round(number)
    for key in ("brightness_pct_entity", "color_temp_kelvin_entity"):
        if key not in value:
            continue
        entity_id = str(value[key]).strip()
        if not valid_entity_id(entity_id):
            raise vol.Invalid(f"{path}.{key} is not an entity ID")
        result[key] = entity_id
    if "rgb_color" in value:
        result["rgb_color"] = [
            round(part)
            for part in _validate_sequence(
                value["rgb_color"],
                length=3,
                minimum=0,
                maximum=255,
                path=f"{path}.rgb_color",
            )
        ]
    if "hs_color" in value:
        result["hs_color"] = _validate_sequence(
            value["hs_color"],
            length=2,
            minimum=0,
            maximum=360,
            path=f"{path}.hs_color",
        )
        if result["hs_color"][1] > 100:
            raise vol.Invalid(f"{path}.hs_color saturation must be at most 100")
    if "xy_color" in value:
        result["xy_color"] = _validate_sequence(
            value["xy_color"],
            length=2,
            minimum=0,
            maximum=1,
            path=f"{path}.xy_color",
        )
    if "effect" in value:
        effect = str(value["effect"]).strip()
        if effect:
            result["effect"] = effect
    color_fields = sum(
        key in result
        for key in ("color_temp_kelvin", "rgb_color", "hs_color", "xy_color")
    )
    if color_fields > 1:
        raise vol.Invalid(f"{path} contains mutually exclusive color fields")
    return result


def _next_profile_key(mode: str, profiles: Mapping[str, Any]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", mode.casefold()).strip("_") or "mode"
    base = f"mode_{base}"
    candidate = base
    suffix = 2
    while candidate in profiles or candidate in {
        PROFILE_DEFAULT,
        PROFILE_TRANSITION_SOURCE,
        PROFILE_MODE_INACTIVE,
    }:
        candidate = f"{base}_{suffix}"
        suffix += 1
    return candidate


def _default_activation_target(entity_id: str) -> dict[str, str]:
    """Return a safe domain-appropriate default activation target."""
    domain = domain_of(entity_id)
    if domain == "cover":
        return {"state": "open"}
    if domain in {"button", "input_button"}:
        return {"state": "press"}
    return {"state": "on"}


def apply_entity_scope(
    raw_config: Mapping[str, Any], controlled_entities: Any
) -> dict[str, Any]:
    """Validate and apply the controlled-device scope without enabling new rows."""
    if (
        not isinstance(controlled_entities, Sequence)
        or isinstance(controlled_entities, (str, bytes, bytearray))
        or len(controlled_entities) > _MAX_CONTROLLED_ENTITIES
    ):
        raise vol.Invalid(
            "Controlled entities must be a list of at most "
            f"{_MAX_CONTROLLED_ENTITIES} entity IDs"
        )

    selected: list[str] = []
    for raw_entity_id in controlled_entities:
        entity_id = str(raw_entity_id).strip()
        if (
            not valid_entity_id(entity_id)
            or domain_of(entity_id) not in _CONTROLLED_DOMAINS
        ):
            raise vol.Invalid(f"Unsupported controlled entity: {entity_id!r}")
        if entity_id not in selected:
            selected.append(entity_id)

    config = normalize_config(raw_config)
    existing = set(config[CONF_CONTROLLED_ENTITIES])
    settings = config[CONF_DEVICE_SETTINGS]
    for entity_id in selected:
        if entity_id in existing:
            continue
        settings[entity_id] = {
            CONF_ACTIVATE: False,
            CONF_TURN_OFF: False,
            CONF_FORCE: False,
            CONF_CONTROL_AS: (
                "button"
                if domain_of(entity_id) in {"button", "input_button"}
                else "auto"
            ),
            CONF_TARGET: _default_activation_target(entity_id),
            "off_target": default_off_target(entity_id),
        }

    selected_set = set(selected)
    config[CONF_DEVICE_SETTINGS] = {
        entity_id: row
        for entity_id, row in settings.items()
        if entity_id in selected_set
    }
    for profile in config[CONF_PROFILES].values():
        if not isinstance(profile, dict):
            continue
        for key in (
            CONF_ACTIVATION_TARGETS,
            CONF_OFF_TARGETS,
            CONF_DEVICE_SETTINGS,
        ):
            values = profile.get(key)
            if isinstance(values, dict):
                profile[key] = {
                    entity_id: value
                    for entity_id, value in values.items()
                    if entity_id in selected_set
                }
    config[CONF_CONTROLLED_ENTITIES] = selected
    return normalize_config(config)


def apply_mode_table(
    raw_config: Mapping[str, Any],
    *,
    name: str,
    profile_strategy: str,
    mode_entity: str | None,
    rows: Any,
) -> dict[str, Any]:
    """Validate and apply a complete panel mode-table submission."""
    config = normalize_config(raw_config)
    name = name.strip()
    if not name:
        raise vol.Invalid("Room name is required")
    if profile_strategy not in {
        PROFILE_STRATEGY_DEFAULT,
        PROFILE_STRATEGY_MODE,
        PROFILE_STRATEGY_PERIOD,
    }:
        raise vol.Invalid("Invalid profile strategy")
    if mode_entity is not None:
        mode_entity = mode_entity.strip() or None
    if mode_entity is not None and (
        not valid_entity_id(mode_entity)
        or domain_of(mode_entity) not in {"select", "input_select"}
    ):
        raise vol.Invalid("Mode entity must be a select or input_select entity")
    if profile_strategy == PROFILE_STRATEGY_MODE and mode_entity is None:
        raise vol.Invalid("Mode strategy requires a mode entity")
    if not isinstance(rows, list) or len(rows) > _MAX_MODES:
        raise vol.Invalid(f"Modes must be a list of at most {_MAX_MODES} rows")

    config[CONF_NAME] = name
    config[CONF_PROFILE_STRATEGY] = profile_strategy
    config[CONF_MODE_ENTITY] = mode_entity
    profiles = config[CONF_PROFILES]
    mappings = config[CONF_MODE_PROFILES]
    controlled = set(config[CONF_CONTROLLED_ENTITIES])
    submitted_modes: set[str] = set()

    for index, raw_row in enumerate(rows):
        path = f"modes[{index}]"
        if not isinstance(raw_row, Mapping):
            raise vol.Invalid(f"{path} must be an object")
        mode = str(raw_row.get("mode", "")).strip()
        if not mode or len(mode) > _MAX_MODE_LENGTH:
            raise vol.Invalid(f"{path}.mode is required and must be short")
        if mode in submitted_modes:
            raise vol.Invalid(f"Duplicate mode {mode!r}")
        submitted_modes.add(mode)
        if not bool(raw_row.get("configured", False)):
            mappings.pop(mode, None)
            continue

        existing_key = mappings.get(mode)
        source_profile = (
            profiles.get(existing_key) if isinstance(existing_key, str) else None
        )
        shared_profile = bool(
            isinstance(existing_key, str)
            and any(
                other_mode != mode and other_key == existing_key
                for other_mode, other_key in mappings.items()
            )
        )
        if (
            not isinstance(existing_key, str)
            or existing_key not in profiles
            or existing_key
            in {
                PROFILE_DEFAULT,
                PROFILE_TRANSITION_SOURCE,
                PROFILE_MODE_INACTIVE,
            }
            or shared_profile
        ):
            existing_key = _next_profile_key(mode, profiles)
        existing = source_profile or profiles.get(existing_key)
        profile = deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
        profile["name"] = mode

        devices = raw_row.get("devices")
        if not isinstance(devices, Mapping) or set(devices) != controlled:
            raise vol.Invalid(f"{path}.devices must contain every controlled entity")
        activation_targets: dict[str, dict[str, Any]] = {}
        off_targets: dict[str, dict[str, Any]] = {}
        device_settings: dict[str, dict[str, Any]] = {}
        for entity_id in config[CONF_CONTROLLED_ENTITIES]:
            raw_device = devices[entity_id]
            device_path = f"{path}.devices.{entity_id}"
            if not isinstance(raw_device, Mapping):
                raise vol.Invalid(f"{device_path} must be an object")
            control_as = str(raw_device.get(CONF_CONTROL_AS, "auto"))
            if control_as not in _CONTROL_TYPES:
                raise vol.Invalid(f"{device_path}.control_as is invalid")
            activation_targets[entity_id] = _validate_target(
                raw_device.get("target", {"state": "on"}),
                f"{device_path}.target",
            )
            off_targets[entity_id] = _validate_target(
                raw_device.get("off_target", default_off_target(entity_id)),
                f"{device_path}.off_target",
            )
            device_settings[entity_id] = {
                CONF_ACTIVATE: bool(raw_device.get(CONF_ACTIVATE, False)),
                CONF_TURN_OFF: bool(raw_device.get(CONF_TURN_OFF, False)),
                CONF_FORCE: bool(raw_device.get(CONF_FORCE, False)),
                CONF_CONTROL_AS: control_as,
            }
        profile[CONF_ACTIVATION_TARGETS] = activation_targets
        profile[CONF_OFF_TARGETS] = off_targets
        profile[CONF_DEVICE_SETTINGS] = device_settings
        for kind in ("motion", "contact"):
            profile[f"{kind}_stay_enabled"] = bool(
                raw_row.get(f"{kind}_stay_enabled", False)
            )
            profile[f"{kind}_stay_seconds"] = _finite_number(
                raw_row.get(f"{kind}_stay_seconds", 0),
                0,
                86400,
                f"{path}.{kind}_stay_seconds",
            )
        profiles[existing_key] = profile
        mappings[mode] = existing_key

    return normalize_config(config)


def _validate_json_value(value: Any, path: str = "config", depth: int = 0) -> int:
    """Reject unbounded or non-JSON draft values before normalization."""
    if depth > 20:
        raise vol.Invalid(f"{path} is nested too deeply")
    if value is None or isinstance(value, (str, bool)):
        if isinstance(value, str) and len(value) > 16384:
            raise vol.Invalid(f"{path} is too long")
        return 1
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not isfinite(value):
            raise vol.Invalid(f"{path} must be finite")
        return 1
    if isinstance(value, Mapping):
        if len(value) > 1024:
            raise vol.Invalid(f"{path} contains too many fields")
        count = 1
        for key, item in value.items():
            if not isinstance(key, str):
                raise vol.Invalid(f"{path} contains a non-string key")
            count += _validate_json_value(item, f"{path}.{key}", depth + 1)
        if count > 20000:
            raise vol.Invalid("Room configuration is too large")
        return count
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if len(value) > 2048:
            raise vol.Invalid(f"{path} contains too many rows")
        count = 1 + sum(
            _validate_json_value(item, f"{path}[{index}]", depth + 1)
            for index, item in enumerate(value)
        )
        if count > 20000:
            raise vol.Invalid("Room configuration is too large")
        return count
    raise vol.Invalid(f"{path} contains unsupported {type(value).__name__} data")


def _validate_time_text(value: Any, path: str) -> str | None:
    """Validate a local wall-clock value without silently repairing it."""
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise vol.Invalid(f"{path} must be a local time")
    try:
        parsed = time.fromisoformat(value)
    except ValueError as err:
        raise vol.Invalid(f"{path} must be a valid local time") from err
    if parsed.tzinfo is not None:
        raise vol.Invalid(f"{path} must not include a time zone")
    return parsed.replace(microsecond=0).isoformat()


def _validate_string_list(
    value: Any,
    path: str,
    *,
    maximum: int,
    allowed: set[str] | None = None,
) -> list[str]:
    """Validate a bounded list of unique, non-empty strings."""
    if (
        not isinstance(value, Sequence)
        or isinstance(value, (str, bytes, bytearray))
        or len(value) > maximum
    ):
        raise vol.Invalid(f"{path} must be a list of at most {maximum} values")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item or len(item) > _MAX_MODE_LENGTH:
            raise vol.Invalid(f"{path} contains an invalid value")
        if allowed is not None and item not in allowed:
            raise vol.Invalid(f"{path} contains unsupported value {item!r}")
        if item not in result:
            result.append(item)
    return result


def _validate_entity_list(value: Any, path: str) -> list[str]:
    """Validate a bounded entity-ID list while retaining unavailable entities."""
    values = _validate_string_list(value, path, maximum=_MAX_CONTROLLED_ENTITIES)
    if not all(valid_entity_id(entity_id) for entity_id in values):
        raise vol.Invalid(f"{path} must contain entity IDs")
    return values


def _validate_automation_list(value: Any, path: str, *, trigger: bool) -> None:
    """Run Home Assistant's pinned trigger/condition schema on advanced rows."""
    if not isinstance(value, list) or len(value) > 256:
        raise vol.Invalid(f"{path} must be a list of at most 256 rows")
    try:
        if trigger:
            cv.TRIGGER_SCHEMA(deepcopy(value))
        else:
            for row in value:
                cv.CONDITION_SCHEMA(deepcopy(row))
    except vol.Invalid as err:
        raise vol.Invalid(f"{path} is invalid: {err}") from err


def _validate_static_sections(config: dict[str, Any], raw: Mapping[str, Any]) -> None:
    """Validate the complete guided settings schema and dependencies."""
    sections = (
        "activation",
        "turn_off",
        "behavior",
        "advanced",
        "activation_blockers",
        "off_blockers",
        "scene_transition",
    )
    for section_name in sections:
        raw_section = raw.get(section_name, {})
        allowed = set(DEFAULT_CONFIG[section_name])
        unknown = set(raw_section) - allowed
        if unknown:
            raise vol.Invalid(
                f"{section_name} contains unsupported fields: {sorted(unknown)!r}"
            )
        section = config[section_name]
        defaults = DEFAULT_CONFIG[section_name]
        for key, default in defaults.items():
            path = f"{section_name}.{key}"
            value = section.get(key)
            if isinstance(default, bool) and not isinstance(value, bool):
                raise vol.Invalid(f"{path} must be true or false")
            if key.endswith("_entities"):
                section[key] = _validate_entity_list(value, path)
            elif key == "zigbee_group_members":
                section[key] = _validate_entity_list(value, path)
            elif key.endswith("_entity") and value is not None:
                if not isinstance(value, str) or not valid_entity_id(value):
                    raise vol.Invalid(f"{path} must be an entity ID")
            elif key in _TIME_FIELDS:
                section[key] = _validate_time_text(value, path)
            elif key in _TIME_EVENT_FIELDS and value not in PERIOD_START_EVENTS:
                raise vol.Invalid(f"{path} must be time, sunrise, or sunset")
            elif key == "weekdays":
                section[key] = _validate_string_list(
                    value, path, maximum=7, allowed=set(WEEKDAYS)
                )
            elif key == "mode_values":
                section[key] = _validate_string_list(value, path, maximum=_MAX_MODES)
            elif key in _AUTOMATION_TRIGGER_FIELDS:
                _validate_automation_list(value, path, trigger=True)
            elif key in _AUTOMATION_CONDITION_FIELDS:
                _validate_automation_list(value, path, trigger=False)

    numeric_fields: dict[str, dict[str, tuple[float, float, bool]]] = {
        "activation": {
            "illuminance_below": (0, 1_000_000_000, False),
            "sun_offset": (-86400, 86400, False),
            "day_sun_offset": (-86400, 86400, False),
        },
        "turn_off": {
            "motion_stay_seconds": (0, 86400, False),
            "contact_stay_seconds": (0, 86400, False),
            "illuminance_above": (0, 1_000_000_000, False),
            "sun_offset": (-86400, 86400, False),
            "day_sun_offset": (-86400, 86400, False),
            "elapsed_seconds": (0, 86400, False),
        },
        "behavior": {
            "activation_delay": (0, 86400, False),
            "off_delay": (0, 86400, False),
            "fade_seconds": (0, 86400, False),
            "transition_seconds": (0, 86400, False),
            "transition_interval": (0, 86400, False),
            "off_transition_seconds": (0, 86400, False),
            "off_transition_interval": (0, 86400, False),
            "grace_seconds": (0, 86400, False),
        },
        "activation_blockers": {
            "illuminance_above": (0, 1_000_000_000, True),
        },
        "off_blockers": {
            "illuminance_below": (0, 1_000_000_000, True),
        },
        "scene_transition": {
            "duration": (0, 86400, False),
            "interval": (0, 86400, False),
        },
    }
    for section_name, fields in numeric_fields.items():
        section = config[section_name]
        for key, (minimum, maximum, nullable) in fields.items():
            if nullable and section.get(key) is None:
                continue
            section[key] = _finite_number(
                section.get(key), minimum, maximum, f"{section_name}.{key}"
            )

    enumerations = {
        "turn_off.elapsed_from": (
            config["turn_off"],
            "elapsed_from",
            {"first", "last"},
        ),
        "turn_off.elapsed_entity_unit": (
            config["turn_off"],
            "elapsed_entity_unit",
            {"seconds", "minutes"},
        ),
        "behavior.transition_mode": (
            config["behavior"],
            "transition_mode",
            {"native", "stepped"},
        ),
        "behavior.off_method": (
            config["behavior"],
            "off_method",
            {"off", "restore", "preset"},
        ),
        "behavior.indicator": (
            config["behavior"],
            "indicator",
            {"last_command", "all_on", "any_on", "all_set"},
        ),
        "behavior.activator_type": (
            config["behavior"],
            "activator_type",
            {"switch", "dimmer", "bulb", "full", "shade"},
        ),
    }
    for path, (section, key, allowed) in enumerations.items():
        if section.get(key) not in allowed:
            raise vol.Invalid(f"{path} is invalid")

    mode_entity = config.get(CONF_MODE_ENTITY)
    for section_name in (
        "activation",
        "turn_off",
        "activation_blockers",
        "off_blockers",
    ):
        if config[section_name].get("mode_values") and mode_entity is None:
            raise vol.Invalid(f"{section_name}.mode_values requires a Home Mode entity")

    for section_name, threshold, threshold_entity in (
        ("activation_blockers", "illuminance_above", "illuminance_above_entity"),
        ("off_blockers", "illuminance_below", "illuminance_below_entity"),
    ):
        section = config[section_name]
        if (
            section.get("illuminance_entities")
            and section.get(threshold) is None
            and not section.get(threshold_entity)
        ):
            raise vol.Invalid(
                f"{section_name}.{threshold} or {threshold_entity} is required"
            )
        if bool(section.get("time_start")) != bool(section.get("time_end")):
            raise vol.Invalid(f"{section_name} time range requires both start and end")

    advanced = config["advanced"]
    if (
        advanced["disable_activation_triggers"]
        and not advanced["enable_activation_triggers"]
    ):
        raise vol.Invalid(
            "advanced.enable_activation_triggers is required for the activation latch"
        )
    if advanced["disable_off_triggers"] and not advanced["enable_off_triggers"]:
        raise vol.Invalid(
            "advanced.enable_off_triggers is required for the turn-off latch"
        )

    behavior = config["behavior"]
    if not isinstance(behavior.get("activator_name"), (str, type(None))):
        raise vol.Invalid("behavior.activator_name must be text")
    if (
        isinstance(behavior.get("activator_name"), str)
        and len(behavior["activator_name"]) > 255
    ):
        raise vol.Invalid("behavior.activator_name is too long")


def _validate_profiles(config: dict[str, Any]) -> None:
    """Validate every profile and its participation overrides."""
    profiles = config[CONF_PROFILES]
    if not isinstance(profiles, Mapping) or PROFILE_DEFAULT not in profiles:
        raise vol.Invalid("profiles must contain the default profile")
    if len(profiles) > 256:
        raise vol.Invalid("profiles contains too many profiles")
    controlled = set(config[CONF_CONTROLLED_ENTITIES])
    for profile_key, profile in profiles.items():
        if (
            not isinstance(profile_key, str)
            or not profile_key
            or len(profile_key) > 255
        ):
            raise vol.Invalid("Profile keys must be non-empty short strings")
        if not isinstance(profile, Mapping):
            raise vol.Invalid(f"profiles.{profile_key} must be an object")
        unknown = set(profile) - _PROFILE_KEYS
        if unknown:
            raise vol.Invalid(
                f"profiles.{profile_key} contains unsupported fields: "
                f"{sorted(unknown)!r}"
            )
        name = profile.get("name", profile_key)
        if not isinstance(name, str) or not name.strip() or len(name) > 255:
            raise vol.Invalid(f"profiles.{profile_key}.name is invalid")
        for target_key in (CONF_ACTIVATION_TARGETS, CONF_OFF_TARGETS):
            targets = profile.get(target_key, {})
            if not isinstance(targets, Mapping) or set(targets) - controlled:
                raise vol.Invalid(
                    f"profiles.{profile_key}.{target_key} contains an "
                    "out-of-scope entity"
                )
            for entity_id, target in targets.items():
                targets[entity_id] = _validate_target(
                    target, f"profiles.{profile_key}.{target_key}.{entity_id}"
                )
        profile_settings = profile.get(CONF_DEVICE_SETTINGS, {})
        if (
            not isinstance(profile_settings, Mapping)
            or set(profile_settings) - controlled
        ):
            raise vol.Invalid(
                f"profiles.{profile_key}.device_settings contains an "
                "out-of-scope entity"
            )
        for entity_id, row in profile_settings.items():
            path = f"profiles.{profile_key}.device_settings.{entity_id}"
            if not isinstance(row, Mapping):
                raise vol.Invalid(f"{path} must be an object")
            unknown = set(row) - _DEVICE_SETTING_KEYS
            if unknown:
                raise vol.Invalid(f"{path} contains unsupported fields")
            for flag in (CONF_ACTIVATE, CONF_TURN_OFF, CONF_FORCE):
                if flag in row and not isinstance(row[flag], bool):
                    raise vol.Invalid(f"{path}.{flag} must be true or false")
            if row.get(CONF_CONTROL_AS, "auto") not in _CONTROL_TYPES:
                raise vol.Invalid(f"{path}.control_as is invalid")
        for kind in ("motion", "contact"):
            enabled_key = f"{kind}_stay_enabled"
            seconds_key = f"{kind}_stay_seconds"
            if enabled_key in profile and not isinstance(profile[enabled_key], bool):
                raise vol.Invalid(
                    f"profiles.{profile_key}.{enabled_key} must be true or false"
                )
            if seconds_key in profile:
                profile[seconds_key] = _finite_number(
                    profile[seconds_key],
                    0,
                    86400,
                    f"profiles.{profile_key}.{seconds_key}",
                )


def _period_schedule_key(period: Mapping[str, Any]) -> tuple[str, float]:
    """Return a normalized period boundary for conflict detection."""
    event = str(period["start_event"])
    offset = float(period["start_offset_seconds"])
    if event != "time":
        return event, offset
    parsed = time.fromisoformat(str(period["start"]))
    seconds = parsed.hour * 3600 + parsed.minute * 60 + parsed.second
    return event, (seconds + offset) % 86400


def _period_schedule_weekdays(
    config: Mapping[str, Any], period: Mapping[str, Any]
) -> set[str]:
    """Return effective weekdays after a fixed offset crosses midnight."""
    weekdays = set(effective_period_weekdays(config, period))
    if period["start_event"] != "time":
        return weekdays
    parsed = time.fromisoformat(str(period["start"]))
    seconds = parsed.hour * 3600 + parsed.minute * 60 + parsed.second
    shift = int((seconds + float(period["start_offset_seconds"])) // 86400)
    if shift == 0:
        return weekdays
    return {
        WEEKDAYS[(WEEKDAYS.index(weekday) + shift) % len(WEEKDAYS)]
        for weekday in weekdays
    }


def _validate_periods(config: dict[str, Any], raw: Mapping[str, Any]) -> None:
    """Validate reusable day groups and deterministic period schedules."""
    raw_groups = raw.get("day_groups", {})
    if len(raw_groups) > 128:
        raise vol.Invalid("day_groups contains too many groups")
    for group_id, group in raw_groups.items():
        path = f"day_groups.{group_id}"
        if not isinstance(group_id, str) or not group_id or len(group_id) > 255:
            raise vol.Invalid("Day group IDs must be non-empty short strings")
        if not isinstance(group, Mapping):
            raise vol.Invalid(f"{path} must be an object")
        if unknown := set(group) - {"name", "weekdays"}:
            raise vol.Invalid(
                f"{path} contains unsupported fields: {sorted(unknown)!r}"
            )
        name = group.get("name", group_id)
        if not isinstance(name, str) or not name.strip() or len(name) > 255:
            raise vol.Invalid(f"{path}.name is invalid")
        weekdays = _validate_string_list(
            group.get("weekdays", []),
            f"{path}.weekdays",
            maximum=7,
            allowed=set(WEEKDAYS),
        )
        if not weekdays:
            raise vol.Invalid(f"{path}.weekdays must not be empty")

    for index, period in enumerate(raw.get("periods", [])):
        path = f"periods[{index}]"
        if unknown := set(period) - _PERIOD_KEYS:
            raise vol.Invalid(
                f"{path} contains unsupported fields: {sorted(unknown)!r}"
            )
        event = period.get("start_event", "time")
        if event not in PERIOD_START_EVENTS:
            raise vol.Invalid(f"{path}.start_event is invalid")
        offset = _finite_number(
            period.get("start_offset_seconds", 0),
            -PERIOD_OFFSET_LIMIT_SECONDS,
            PERIOD_OFFSET_LIMIT_SECONDS,
            f"{path}.start_offset_seconds",
        )
        if not offset.is_integer():
            raise vol.Invalid(f"{path}.start_offset_seconds must be whole seconds")
        if (
            event == "time"
            and _validate_time_text(period.get("start"), f"{path}.start") is None
        ):
            raise vol.Invalid(f"{path}.start is required for a fixed time")
        for key, maximum in (("weekdays", 7), ("day_group_ids", 128)):
            value = period.get(key, [])
            if not isinstance(value, list) or len(value) > maximum:
                raise vol.Invalid(f"{path}.{key} must be a list")

    periods = config["periods"]
    if len(periods) > 256:
        raise vol.Invalid("periods contains too many rows")
    schedule_rows: list[tuple[tuple[str, float], set[str], str]] = []
    for index, period in enumerate(periods):
        path = f"periods[{index}]"
        if not isinstance(period, Mapping):
            raise vol.Invalid(f"{path} must be an object")
        if unknown := set(period) - _PERIOD_KEYS:
            raise vol.Invalid(
                f"{path} contains unsupported fields: {sorted(unknown)!r}"
            )
        name = period.get("name", "")
        if not isinstance(name, str) or len(name) > 255:
            raise vol.Invalid(f"{path}.name is invalid")
        event = period.get("start_event", "time")
        if event not in PERIOD_START_EVENTS:
            raise vol.Invalid(f"{path}.start_event is invalid")
        period["start_event"] = event
        offset = _finite_number(
            period.get("start_offset_seconds", 0),
            -PERIOD_OFFSET_LIMIT_SECONDS,
            PERIOD_OFFSET_LIMIT_SECONDS,
            f"{path}.start_offset_seconds",
        )
        if not offset.is_integer():
            raise vol.Invalid(f"{path}.start_offset_seconds must be whole seconds")
        period["start_offset_seconds"] = offset
        if event == "time":
            start = _validate_time_text(period.get("start"), f"{path}.start")
            if start is None:
                raise vol.Invalid(f"{path}.start is required for a fixed time")
            period["start"] = start
        else:
            period["start"] = (
                _validate_time_text(period.get("start"), f"{path}.start") or "00:00:00"
            )
        period["weekdays"] = _validate_string_list(
            period.get("weekdays", []),
            f"{path}.weekdays",
            maximum=7,
            allowed=set(WEEKDAYS),
        )
        period["day_group_ids"] = _validate_string_list(
            period.get("day_group_ids", []),
            f"{path}.day_group_ids",
            maximum=128,
        )
        missing_groups = set(period["day_group_ids"]) - set(config["day_groups"])
        if missing_groups:
            raise vol.Invalid(f"{path} references missing day groups")
        profile_key = period.get("profile", PROFILE_DEFAULT)
        if profile_key not in config[CONF_PROFILES] or profile_key in {
            PROFILE_TRANSITION_SOURCE,
            PROFILE_MODE_INACTIVE,
        }:
            raise vol.Invalid(f"{path}.profile references a missing profile")
        period["profile"] = profile_key
        effective = _period_schedule_weekdays(config, period)
        if not effective:
            raise vol.Invalid(f"{path} has no effective weekdays")
        schedule_key = _period_schedule_key(period)
        for other_key, other_days, other_path in schedule_rows:
            if schedule_key == other_key and effective.intersection(other_days):
                raise vol.Invalid(f"{path} conflicts with {other_path}")
        schedule_rows.append((schedule_key, effective, path))


def validate_room_config(
    hass: HomeAssistant, raw_config: Mapping[str, Any]
) -> dict[str, Any]:
    """Authoritatively validate and normalize a complete room draft."""
    if not isinstance(raw_config, Mapping):
        raise vol.Invalid("Room config must be an object")
    _validate_json_value(raw_config)
    unknown = set(raw_config) - set(DEFAULT_CONFIG)
    if unknown:
        raise vol.Invalid(f"Unsupported top-level fields: {sorted(unknown)!r}")
    for section in (
        "activation",
        "turn_off",
        "behavior",
        "advanced",
        "activation_blockers",
        "off_blockers",
        "device_settings",
        "profiles",
        "mode_profiles",
        "day_groups",
        "scene_transition",
        "import_metadata",
    ):
        if section in raw_config and not isinstance(raw_config[section], Mapping):
            raise vol.Invalid(f"{section} must be an object")
    if "periods" in raw_config and not isinstance(raw_config["periods"], list):
        raise vol.Invalid("periods must be a list")

    raw_controlled = raw_config.get(CONF_CONTROLLED_ENTITIES, [])
    if not isinstance(raw_controlled, list):
        raise vol.Invalid("controlled_entities must be a list")
    if not all(isinstance(entity_id, str) for entity_id in raw_controlled):
        raise vol.Invalid("controlled_entities must contain entity IDs")
    raw_settings = raw_config.get(CONF_DEVICE_SETTINGS, {})
    for entity_id, row in raw_settings.items():
        if not isinstance(row, Mapping):
            raise vol.Invalid(f"device_settings.{entity_id} must be an object")
    raw_profiles = raw_config.get(CONF_PROFILES, {})
    for profile_key, profile in raw_profiles.items():
        if not isinstance(profile, Mapping):
            raise vol.Invalid(f"profiles.{profile_key} must be an object")
    for group_id, group in raw_config.get("day_groups", {}).items():
        if not isinstance(group, Mapping):
            raise vol.Invalid(f"day_groups.{group_id} must be an object")
        weekdays = group.get("weekdays", [])
        if not isinstance(weekdays, list):
            raise vol.Invalid(f"day_groups.{group_id}.weekdays must be a list")
    for index, period in enumerate(raw_config.get("periods", [])):
        if not isinstance(period, Mapping):
            raise vol.Invalid(f"periods[{index}] must be an object")

    config = normalize_config(deepcopy(dict(raw_config)))
    name = config.get(CONF_NAME)
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 255:
        raise vol.Invalid("Room name is required and must be at most 255 characters")
    config[CONF_NAME] = name.strip()
    area_id = config.get("area_id")
    if isinstance(area_id, list):
        config["area_id"] = _validate_string_list(area_id, "area_id", maximum=128)
    elif area_id is not None and (
        not isinstance(area_id, str) or not area_id or len(area_id) > 255
    ):
        raise vol.Invalid("area_id must be an area ID, a list of area IDs, or null")

    controlled = config.get(CONF_CONTROLLED_ENTITIES)
    if not isinstance(controlled, list) or len(controlled) > _MAX_CONTROLLED_ENTITIES:
        raise vol.Invalid(
            f"controlled_entities must contain at most {_MAX_CONTROLLED_ENTITIES} IDs"
        )
    for entity_id in controlled:
        if (
            not isinstance(entity_id, str)
            or not valid_entity_id(entity_id)
            or domain_of(entity_id) not in _CONTROLLED_DOMAINS
        ):
            raise vol.Invalid(f"Unsupported controlled entity: {entity_id!r}")

    strategy = config.get(CONF_PROFILE_STRATEGY)
    if strategy not in {
        PROFILE_STRATEGY_DEFAULT,
        PROFILE_STRATEGY_MODE,
        PROFILE_STRATEGY_PERIOD,
    }:
        raise vol.Invalid("Invalid profile strategy")
    mode_entity = config.get(CONF_MODE_ENTITY)
    if mode_entity is not None and (
        not isinstance(mode_entity, str)
        or not valid_entity_id(mode_entity)
        or domain_of(mode_entity) not in {"select", "input_select"}
    ):
        raise vol.Invalid("Home Mode entity must be a select or input_select")
    if strategy == PROFILE_STRATEGY_MODE and mode_entity is None:
        raise vol.Invalid("Mode profile strategy requires a Home Mode entity")

    settings = config[CONF_DEVICE_SETTINGS]
    if set(settings) - set(controlled):
        raise vol.Invalid("device_settings contains an entity outside room scope")
    for entity_id in controlled:
        row = settings.get(entity_id)
        if not isinstance(row, Mapping):
            raise vol.Invalid(f"device_settings.{entity_id} must be an object")
        control_as = row.get(CONF_CONTROL_AS, "auto")
        if control_as not in _CONTROL_TYPES:
            raise vol.Invalid(f"device_settings.{entity_id}.control_as is invalid")
        unknown = set(row) - _DEVICE_SETTING_KEYS
        if unknown:
            raise vol.Invalid(
                f"device_settings.{entity_id} contains unsupported fields: "
                f"{sorted(unknown)!r}"
            )
        for flag in (CONF_ACTIVATE, CONF_TURN_OFF, CONF_FORCE):
            if not isinstance(row.get(flag), bool):
                raise vol.Invalid(
                    f"device_settings.{entity_id}.{flag} must be true or false"
                )
        row[CONF_TARGET] = _validate_target(
            row.get(CONF_TARGET, {"state": "on"}),
            f"device_settings.{entity_id}.target",
        )
        row["off_target"] = _validate_target(
            row.get("off_target", default_off_target(entity_id)),
            f"device_settings.{entity_id}.off_target",
        )

    _validate_profiles(config)
    profiles = config[CONF_PROFILES]

    mappings = config[CONF_MODE_PROFILES]
    if len(mappings) > _MAX_MODES:
        raise vol.Invalid(f"At most {_MAX_MODES} Home Mode mappings are supported")
    for mode, profile_key in mappings.items():
        if not isinstance(mode, str) or not mode or len(mode) > _MAX_MODE_LENGTH:
            raise vol.Invalid("Home Mode values must be non-empty short strings")
        if not isinstance(profile_key, str) or profile_key not in profiles:
            raise vol.Invalid(f"Home Mode {mode!r} references a missing profile")
        if profile_key in {PROFILE_TRANSITION_SOURCE, PROFILE_MODE_INACTIVE}:
            raise vol.Invalid(f"Home Mode {mode!r} references a reserved profile")

    _validate_static_sections(config, raw_config)
    _validate_periods(config, raw_config)

    requested_transition = raw_config.get("scene_transition", {})
    if (
        requested_transition.get("from_profile", PROFILE_TRANSITION_SOURCE)
        != (PROFILE_TRANSITION_SOURCE)
        or requested_transition.get("to_profile", "active") != "active"
    ):
        raise vol.Invalid(
            "scene_transition must use the captured source and active profile"
        )
    if requested_transition.get("enabled", False):
        source = config[CONF_PROFILES].get(PROFILE_TRANSITION_SOURCE, {})
        source_targets = source.get(CONF_ACTIVATION_TARGETS, {})
        if not any(
            entity_id in controlled
            and domain_of(entity_id) not in {"button", "input_button"}
            and target.get("state", "on") not in {"ignore", "press"}
            for entity_id, target in source_targets.items()
            if isinstance(target, Mapping)
        ):
            raise vol.Invalid("scene_transition requires a captured transition source")
        if config["scene_transition"]["duration"] <= 0:
            raise vol.Invalid("scene_transition.duration must be positive when enabled")
        if config["scene_transition"]["interval"] <= 0:
            raise vol.Invalid("scene_transition.interval must be positive when enabled")

    # Existing unavailable entities and orphan Home Mode values are retained;
    # they are valid fail-closed configuration, not validation failures.
    return normalize_config(config)


def _force_new_devices_inert(
    current: Mapping[str, Any], candidate: dict[str, Any]
) -> None:
    """Prevent a draft from arming newly scoped devices."""
    new_entities = set(candidate[CONF_CONTROLLED_ENTITIES]) - set(
        current[CONF_CONTROLLED_ENTITIES]
    )
    for entity_id in new_entities:
        row = candidate[CONF_DEVICE_SETTINGS][entity_id]
        row.update({CONF_ACTIVATE: False, CONF_TURN_OFF: False, CONF_FORCE: False})
        for profile in candidate[CONF_PROFILES].values():
            profile_row = profile.get(CONF_DEVICE_SETTINGS, {}).get(entity_id)
            if isinstance(profile_row, dict):
                profile_row.update(
                    {CONF_ACTIVATE: False, CONF_TURN_OFF: False, CONF_FORCE: False}
                )


def _root_or_error(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    *,
    loaded: bool = False,
) -> ConfigEntry | None:
    try:
        entry = root_entry(hass)
    except HomeAssistantError as err:
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
        return None
    if entry is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Room Lighting workspace not found"
        )
        return None
    if loaded and (
        entry.state is not ConfigEntryState.LOADED
        or not isinstance(getattr(entry, "runtime_data", None), RoomLightingManager)
    ):
        connection.send_error(
            msg["id"],
            websocket_api.ERR_NOT_FOUND,
            "Room Lighting workspace is not loaded",
        )
        return None
    return entry


def _requested_room_id(msg: Mapping[str, Any]) -> str | None:
    value = msg.get("room_id", msg.get("entry_id"))
    return value if isinstance(value, str) and value else None


def _room_or_error(
    entry: ConfigEntry,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> ConfigSubentry | None:
    requested = _requested_room_id(msg)
    for subentry in entry.get_subentries_of_type(SUBENTRY_TYPE_ROOM):
        if requested in {subentry.subentry_id, room_id_for_subentry(subentry)}:
            return subentry
    connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Room not found")
    return None


async def _async_reload_or_rollback(
    hass: HomeAssistant,
    entry: ConfigEntry,
    rollback: Any,
) -> None:
    """Reload a root change and restore the prior storage on failure."""
    try:
        if await hass.config_entries.async_reload(entry.entry_id):
            return
        raise HomeAssistantError("Home Assistant rejected the Room Lighting reload")
    except Exception:
        if rollback():
            mark_entry_update_handled(hass, entry)
        await hass.config_entries.async_reload(entry.entry_id)
        raise


async def _async_create_room(
    hass: HomeAssistant,
    entry: ConfigEntry,
    config: Mapping[str, Any],
) -> ConfigSubentry:
    room_id = uuid4().hex
    normalized = validate_room_config(hass, config)
    subentry = ConfigSubentry(
        data=MappingProxyType(room_subentry_data(room_id, normalized)),
        subentry_type=SUBENTRY_TYPE_ROOM,
        title=normalized[CONF_NAME],
        unique_id=room_id,
    )
    if hass.config_entries.async_add_subentry(entry, subentry):
        mark_entry_update_handled(hass, entry)

    def rollback() -> bool:
        if subentry.subentry_id in entry.subentries:
            return hass.config_entries.async_remove_subentry(
                entry, subentry.subentry_id
            )
        return False

    await _async_reload_or_rollback(hass, entry, rollback)
    return subentry


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/panel/state"})
@websocket_api.require_admin
@callback
def websocket_application_state(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return singleton application state."""
    if (entry := _root_or_error(hass, connection, msg)) is None:
        return
    connection.send_result(
        msg["id"],
        {
            "root_entry_id": entry.entry_id,
            "title": entry.title,
            "state": entry.state.value,
            "version": VERSION,
            "room_count": len(entry.get_subentries_of_type(SUBENTRY_TYPE_ROOM)),
            "global_settings": deepcopy(dict(entry.data.get("global_settings") or {})),
            "migration": deepcopy(dict(entry.data.get("migration") or {})),
            "areas": _area_options(hass),
        },
    )


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/panel/list"})
@websocket_api.require_admin
@callback
def websocket_list_rooms(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """List room subentries under the singleton root."""
    if (entry := _root_or_error(hass, connection, msg)) is None:
        return
    connection.send_result(
        msg["id"],
        [
            {
                "entry_id": room_id_for_subentry(subentry),
                "room_id": room_id_for_subentry(subentry),
                "subentry_id": subentry.subentry_id,
                "title": subentry.title,
                "state": entry.state.value,
            }
            for subentry in entry.get_subentries_of_type(SUBENTRY_TYPE_ROOM)
        ],
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/create",
        vol.Required("name"): str,
        vol.Optional("area_id"): vol.Any(str, list, None),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_create_room(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Create an inert room subentry and reload the root atomically."""
    if (entry := _root_or_error(hass, connection, msg, loaded=True)) is None:
        return
    config = normalize_config(
        {CONF_NAME: msg["name"].strip(), "area_id": msg.get("area_id")}
    )
    try:
        subentry = await _async_create_room(hass, entry, config)
    except (HomeAssistantError, vol.Invalid, ValueError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, str(err))
        return
    connection.send_result(msg["id"], build_editor_payload(hass, entry, subentry))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/get",
        vol.Optional("room_id"): str,
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.require_admin
@callback
def websocket_get_room(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return one complete room draft and runtime state."""
    if (entry := _root_or_error(hass, connection, msg)) is None or (
        subentry := _room_or_error(entry, connection, msg)
    ) is None:
        return
    connection.send_result(msg["id"], build_editor_payload(hass, entry, subentry))


def _draft_from_message(
    hass: HomeAssistant,
    current: Mapping[str, Any],
    msg: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    raw = msg.get("config")
    if raw is None:
        raw = deepcopy(dict(current))
    if not isinstance(raw, Mapping):
        raise vol.Invalid("config must be an object")
    candidate = validate_room_config(hass, raw)
    if "modes" in msg:
        candidate = apply_mode_table(
            candidate,
            name=str(msg.get("name", candidate[CONF_NAME])),
            profile_strategy=str(
                msg.get("profile_strategy", candidate[CONF_PROFILE_STRATEGY])
            ),
            mode_entity=msg.get("mode_entity", candidate.get(CONF_MODE_ENTITY)),
            rows=msg["modes"],
        )
    if "controlled_entities" in msg:
        candidate = apply_entity_scope(candidate, msg["controlled_entities"])
    candidate = validate_room_config(hass, candidate)
    _force_new_devices_inert(current, candidate)
    candidate = validate_room_config(hass, candidate)
    removed = sorted(
        set(current[CONF_CONTROLLED_ENTITIES])
        - set(candidate[CONF_CONTROLLED_ENTITIES])
    )
    return candidate, removed


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/validate",
        vol.Optional("room_id"): str,
        vol.Optional("entry_id"): str,
        vol.Required("config"): dict,
        vol.Optional("controlled_entities"): list,
        vol.Optional("modes"): list,
        vol.Optional("name"): str,
        vol.Optional("profile_strategy"): str,
        vol.Optional("mode_entity"): vol.Any(str, None),
    }
)
@websocket_api.require_admin
@callback
def websocket_validate_room(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Validate a draft without changing the active controller."""
    if (entry := _root_or_error(hass, connection, msg)) is None or (
        subentry := _room_or_error(entry, connection, msg)
    ) is None:
        return
    try:
        config, removed = _draft_from_message(
            hass, room_config_from_subentry(subentry), msg
        )
    except vol.Invalid as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, str(err))
        return
    connection.send_result(
        msg["id"],
        {
            "valid": True,
            "config": config,
            "revision": config_revision(config),
            "removed_entities": removed,
            "warnings": (
                ["Removed controlled devices require confirmation"] if removed else []
            ),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/save",
        vol.Optional("room_id"): str,
        vol.Optional("entry_id"): str,
        vol.Required("revision"): str,
        vol.Optional("config"): dict,
        vol.Optional("name"): str,
        vol.Optional("profile_strategy"): str,
        vol.Optional("mode_entity"): vol.Any(str, None),
        vol.Optional("controlled_entities"): list,
        vol.Optional("modes"): list,
        vol.Optional("confirmed_removals", default=[]): list,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_save_room(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Validate, persist, and reload one room with rollback on failure."""
    if (entry := _root_or_error(hass, connection, msg, loaded=True)) is None or (
        subentry := _room_or_error(entry, connection, msg)
    ) is None:
        return
    current = room_config_from_subentry(subentry)
    if msg["revision"] != config_revision(current):
        connection.send_error(
            msg["id"],
            websocket_api.ERR_INVALID_FORMAT,
            "This room changed after the editor loaded; reload before saving",
        )
        return
    try:
        config, removed = _draft_from_message(hass, current, msg)
        if set(msg["confirmed_removals"]) != set(removed):
            raise vol.Invalid(
                "Confirm the exact controlled devices that will be removed"
            )
    except vol.Invalid as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, str(err))
        return

    old_data = dict(subentry.data)
    old_title = subentry.title
    room_id = room_id_for_subentry(subentry)
    changed = hass.config_entries.async_update_subentry(
        entry,
        subentry,
        title=config[CONF_NAME],
        data=room_subentry_data(room_id, config),
    )
    if changed:
        mark_entry_update_handled(hass, entry)

    def rollback() -> bool:
        return hass.config_entries.async_update_subentry(
            entry, subentry, title=old_title, data=old_data
        )

    try:
        await _async_reload_or_rollback(hass, entry, rollback)
    except Exception as err:
        connection.send_error(
            msg["id"], websocket_api.ERR_UNKNOWN_ERROR, f"Save rolled back: {err}"
        )
        return
    connection.send_result(msg["id"], build_editor_payload(hass, entry, subentry))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/clone",
        vol.Optional("room_id"): str,
        vol.Optional("entry_id"): str,
        vol.Optional("name"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_clone_room(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Clone a room paused so duplicate automation cannot start silently."""
    if (entry := _root_or_error(hass, connection, msg, loaded=True)) is None or (
        source := _room_or_error(entry, connection, msg)
    ) is None:
        return
    config = room_config_from_subentry(source)
    config[CONF_NAME] = str(msg.get("name") or f"{config[CONF_NAME]} copy").strip()
    metadata = config.setdefault("import_metadata", {})
    metadata["initially_paused"] = True
    metadata["cloned_from_room_id"] = room_id_for_subentry(source)
    metadata["runtime_revision"] = uuid4().hex
    try:
        clone = await _async_create_room(hass, entry, config)
    except (HomeAssistantError, vol.Invalid, ValueError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, str(err))
        return
    connection.send_result(msg["id"], build_editor_payload(hass, entry, clone))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/delete",
        vol.Optional("room_id"): str,
        vol.Optional("entry_id"): str,
        vol.Required("confirm"): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_delete_room(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Delete a confirmed room subentry and its stable runtime snapshot."""
    if not msg["confirm"]:
        connection.send_error(
            msg["id"],
            websocket_api.ERR_INVALID_FORMAT,
            "Room deletion requires confirmation",
        )
        return
    if (entry := _root_or_error(hass, connection, msg, loaded=True)) is None or (
        subentry := _room_or_error(entry, connection, msg)
    ) is None:
        return
    room_id = room_id_for_subentry(subentry)
    if hass.config_entries.async_remove_subentry(entry, subentry.subentry_id):
        mark_entry_update_handled(hass, entry)

    def rollback() -> bool:
        if subentry.subentry_id not in entry.subentries:
            return hass.config_entries.async_add_subentry(entry, subentry)
        return False

    try:
        await _async_reload_or_rollback(hass, entry, rollback)
    except Exception as err:
        connection.send_error(
            msg["id"], websocket_api.ERR_UNKNOWN_ERROR, f"Delete rolled back: {err}"
        )
        return
    await Store[dict[str, Any]](
        hass, STORAGE_VERSION, f"{ROOM_STORAGE_KEY_PREFIX}.{room_id}"
    ).async_remove()
    connection.send_result(msg["id"], {"deleted": True, "room_id": room_id})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/suggest_entities",
        vol.Required("area_id"): str,
        vol.Optional("room_id"): str,
    }
)
@websocket_api.require_admin
@callback
def websocket_suggest_entities(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Preview capability-aware area suggestions without changing room scope."""
    if ar.async_get(hass).async_get_area(msg["area_id"]) is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Area not found")
        return
    registry = er.async_get(hass)
    suggestions: list[dict[str, Any]] = []
    for entity in er.async_entries_for_area(registry, msg["area_id"]):
        if domain_of(entity.entity_id) not in _CONTROLLED_DOMAINS:
            continue
        state = hass.states.get(entity.entity_id)
        suggestions.append(
            {
                "entity_id": entity.entity_id,
                "domain": domain_of(entity.entity_id),
                "name": str(
                    (state.attributes.get("friendly_name") if state else None)
                    or entity.name
                    or entity.entity_id
                ),
                "available": state is not None and state.state != "unavailable",
                "act": False,
                "off": False,
                "force": False,
            }
        )
    connection.send_result(
        msg["id"],
        {"area_id": msg["area_id"], "armed": False, "suggestions": suggestions},
    )


def _loaded_room(
    entry: ConfigEntry,
    subentry: ConfigSubentry,
) -> Any:
    manager: RoomLightingManager = entry.runtime_data
    return manager.room_for_id(room_id_for_subentry(subentry))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/probe",
        vol.Optional("room_id"): str,
        vol.Optional("entry_id"): str,
        vol.Required("entity_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_probe_entity(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Run the controller's reversible capability probe."""
    if (entry := _root_or_error(hass, connection, msg, loaded=True)) is None or (
        subentry := _room_or_error(entry, connection, msg)
    ) is None:
        return
    room = _loaded_room(entry, subentry)
    if (
        room is None
        or msg["entity_id"] not in room.controller.config[CONF_CONTROLLED_ENTITIES]
    ):
        connection.send_error(
            msg["id"],
            websocket_api.ERR_INVALID_FORMAT,
            "Entity is not controlled by this room",
        )
        return
    connection.send_result(
        msg["id"], await room.controller.async_probe_device(msg["entity_id"])
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/capture",
        vol.Optional("room_id"): str,
        vol.Optional("entry_id"): str,
        vol.Optional("profile"): vol.Any(str, None),
        vol.Optional("turning_off", default=False): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_capture_profile(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Capture current device values into a selected profile."""
    if (entry := _root_or_error(hass, connection, msg, loaded=True)) is None or (
        subentry := _room_or_error(entry, connection, msg)
    ) is None:
        return
    room = _loaded_room(entry, subentry)
    try:
        captured = await room.controller.async_capture_profile(
            msg.get("profile"), turning_off=msg["turning_off"]
        )
    except HomeAssistantError as err:
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
        return
    connection.send_result(
        msg["id"], {"captured_entities": captured, "room_id": room.room_id}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/export",
        vol.Optional("room_id"): str,
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.require_admin
@callback
def websocket_export_room(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Export one bounded Room Lighting configuration document."""
    if (entry := _root_or_error(hass, connection, msg)) is None or (
        subentry := _room_or_error(entry, connection, msg)
    ) is None:
        return
    connection.send_result(
        msg["id"],
        {
            "format": "room_lighting_room",
            "version": 1,
            "source_room_id": room_id_for_subentry(subentry),
            "config": room_config_from_subentry(subentry),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/import_room",
        vol.Required("document"): dict,
        vol.Optional("name"): str,
        vol.Required("confirm"): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_import_room(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Import an exported room as a new paused subentry."""
    if not msg["confirm"]:
        connection.send_error(
            msg["id"], websocket_api.ERR_INVALID_FORMAT, "Import requires confirmation"
        )
        return
    if (entry := _root_or_error(hass, connection, msg, loaded=True)) is None:
        return
    document = msg["document"]
    if document.get("format") != "room_lighting_room" or not isinstance(
        document.get("config"), Mapping
    ):
        connection.send_error(
            msg["id"], websocket_api.ERR_INVALID_FORMAT, "Unsupported room export"
        )
        return
    config = deepcopy(dict(document["config"]))
    if msg.get("name"):
        config[CONF_NAME] = msg["name"].strip()
    metadata = config.setdefault("import_metadata", {})
    metadata["initially_paused"] = True
    metadata["runtime_revision"] = uuid4().hex
    try:
        subentry = await _async_create_room(hass, entry, config)
    except (HomeAssistantError, vol.Invalid, ValueError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, str(err))
        return
    connection.send_result(msg["id"], build_editor_payload(hass, entry, subentry))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/import_hubitat",
        vol.Required("payload"): vol.Any(str, dict),
        vol.Optional("app_id"): str,
        vol.Optional("device_entity_map", default={}): dict,
        vol.Optional("mode_entity"): vol.Any(str, None),
        vol.Optional("area_id"): vol.Any(str, None),
        vol.Optional("name"): str,
        vol.Optional("confirm", default=False): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_import_hubitat(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Preview or create a conservative paused Hubitat import."""
    if (entry := _root_or_error(hass, connection, msg, loaded=msg["confirm"])) is None:
        return
    try:
        parsed = parse_hubitat_export(msg["payload"])
        apps = [
            {
                "app_id": app_id,
                "kind": detect_hubitat_app_kind(parsed, app_id),
            }
            for app_id in parsed.apps
        ]
        app_id = msg.get("app_id")
        if app_id is None:
            if len(parsed.apps) != 1:
                connection.send_result(
                    msg["id"], {"requires_app_selection": True, "apps": apps}
                )
                return
            app_id = next(iter(parsed.apps))
        result = normalize_hubitat_lighting_export(
            parsed,
            app_id=app_id,
            device_entity_map=msg["device_entity_map"],
            mode_entity=msg.get("mode_entity"),
        )
        candidate = deepcopy(result.config)
        if msg.get("area_id") is not None:
            candidate["area_id"] = msg["area_id"]
        if msg.get("name"):
            candidate[CONF_NAME] = msg["name"].strip()
        metadata = candidate.setdefault("import_metadata", {})
        metadata["initially_paused"] = True
        metadata["runtime_revision"] = uuid4().hex
        metadata["review_audit"] = build_import_review_audit(result)
        warning_codes = {warning.code for warning in result.warnings}
        if warning_codes.intersection({"mode_entity_required", "missing_mode_capture"}):
            candidate[CONF_PROFILE_STRATEGY] = PROFILE_STRATEGY_DEFAULT
            candidate["behavior"]["adjust_on_profile_change"] = False
        candidate["scene_transition"]["enabled"] = False
        candidate["behavior"]["use_transition_for_activation"] = False
        candidate = validate_room_config(hass, candidate)
    except (HubitatImportError, vol.Invalid, TypeError, ValueError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, str(err))
        return
    preview = {
        "requires_app_selection": False,
        "apps": apps,
        "selected_app_id": app_id,
        "candidate": candidate,
        "paused": True,
        "warnings": [
            {"code": warning.code, "path": warning.path, "message": warning.message}
            for warning in result.warnings
        ],
        "review_audit": metadata["review_audit"],
    }
    if not msg["confirm"]:
        connection.send_result(msg["id"], preview)
        return
    try:
        subentry = await _async_create_room(hass, entry, candidate)
    except (HomeAssistantError, vol.Invalid, ValueError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
        return
    connection.send_result(
        msg["id"], {**preview, "room": build_editor_payload(hass, entry, subentry)}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/test",
        vol.Optional("room_id"): str,
        vol.Optional("entry_id"): str,
        vol.Required("action"): vol.In(
            ["activate", "turn_off", "evaluate", "stop_transition", "enable", "disable"]
        ),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_test_action(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Run an explicit runtime test without saving a draft."""
    if (entry := _root_or_error(hass, connection, msg, loaded=True)) is None or (
        subentry := _room_or_error(entry, connection, msg)
    ) is None:
        return
    controller = _loaded_room(entry, subentry).controller
    action = msg["action"]
    if action == "activate":
        await controller.async_activate(
            reason="Sidebar test Activate", force=True, source_kind="test"
        )
    elif action == "turn_off":
        await controller.async_turn_off(
            reason="Sidebar test Turn Off", force=True, source_kind="test"
        )
    elif action == "evaluate":
        await controller.async_evaluate()
    elif action == "stop_transition":
        await controller.async_stop_transition("Sidebar test Stop Transition")
    else:
        await controller.async_set_paused(action == "disable")
    connection.send_result(
        msg["id"],
        {"test_only": True, "action": action, "status": deepcopy(controller.status)},
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/diagnostics",
        vol.Optional("room_id"): str,
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.require_admin
@callback
def websocket_room_diagnostics(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return room and shared-device conflict diagnostics."""
    if (entry := _root_or_error(hass, connection, msg, loaded=True)) is None:
        return
    manager: RoomLightingManager = entry.runtime_data
    connection.send_result(msg["id"], manager.diagnostics(_requested_room_id(msg)))


async def async_register_frontend(hass: HomeAssistant) -> None:
    """Register the complete panel resources and admin WebSocket API once."""
    for command in (
        websocket_application_state,
        websocket_list_rooms,
        websocket_create_room,
        websocket_get_room,
        websocket_validate_room,
        websocket_save_room,
        websocket_clone_room,
        websocket_delete_room,
        websocket_suggest_entities,
        websocket_probe_entity,
        websocket_capture_profile,
        websocket_export_room,
        websocket_import_room,
        websocket_import_hubitat,
        websocket_test_action,
        websocket_room_diagnostics,
    ):
        websocket_api.async_register_command(hass, command)
    frontend_dir = Path(__file__).parent / "frontend"
    await hass.http.async_register_static_paths(
        [StaticPathConfig(_URL_BASE, str(frontend_dir), cache_headers=False)]
    )
    await panel_custom.async_register_panel(
        hass=hass,
        frontend_url_path=_PANEL_URL,
        config_panel_domain=DOMAIN,
        webcomponent_name=_PANEL_ELEMENT,
        module_url=f"{_URL_BASE}/room-lighting-panel.js?v={VERSION}",
        sidebar_title=NAME,
        sidebar_icon="mdi:lightbulb-group",
        require_admin=True,
    )

"""Admin-only Room Lighting configuration panel and WebSocket API."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from math import isfinite
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback, valid_entity_id
from homeassistant.data_entry_flow import FlowResultType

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
    VERSION,
)
from .model import (
    default_off_target,
    domain_of,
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


def _room_summary(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return compact section counts for the panel overview."""
    activation = config.get("activation", {})
    turn_off = config.get("turn_off", {})
    blockers_on = config.get("activation_blockers", {})
    blockers_off = config.get("off_blockers", {})

    def selected(section: Mapping[str, Any]) -> int:
        return sum(
            1
            for value in section.values()
            if value not in (None, False, 0, 0.0, "", [], {})
        )

    return {
        "activation_means": selected(activation),
        "turn_off_means": selected(turn_off),
        "activation_blockers": selected(blockers_on),
        "turn_off_blockers": selected(blockers_off),
    }


def build_editor_payload(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Build the multi-room editor representation for one config entry."""
    config = _entry_config(entry)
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
    controller = getattr(runtime, "controller", None)
    return {
        "entry_id": entry.entry_id,
        "title": entry.title,
        "revision": config_revision(config),
        "name": config[CONF_NAME],
        "profile_strategy": config[CONF_PROFILE_STRATEGY],
        "mode_entity": mode_entity,
        "mode_entity_options": _mode_entity_options(hass),
        "controlled_entity_options": _controlled_entity_options(
            hass, config[CONF_CONTROLLED_ENTITIES]
        ),
        "available_modes": available_modes,
        "current_mode": current_state.state if current_state is not None else None,
        "devices": devices,
        "modes": modes,
        "summary": _room_summary(config),
        "status": deepcopy(controller.status) if controller is not None else None,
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


def _entry_or_error(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> ConfigEntry | None:
    entry = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None or entry.domain != DOMAIN:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "Room not found")
        return None
    return entry


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/create",
        vol.Required("name"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_create_room(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Create an inert room entry from the global editor."""
    name = msg["name"].strip()
    if not name:
        connection.send_error(
            msg["id"], websocket_api.ERR_INVALID_FORMAT, "Room name is required"
        )
        return
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "panel"},
        data={CONF_NAME: name},
    )
    if result["type"] is not FlowResultType.CREATE_ENTRY or not isinstance(
        entry := result.get("result"), ConfigEntry
    ):
        reason = result.get("reason", "Room creation did not complete")
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(reason))
        return
    connection.send_result(msg["id"], build_editor_payload(hass, entry))


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/panel/list"})
@websocket_api.require_admin
@callback
def websocket_list_rooms(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """List Room Lighting entries for the global editor."""
    connection.send_result(
        msg["id"],
        [
            {
                "entry_id": entry.entry_id,
                "title": entry.title,
                "state": entry.state.value,
            }
            for entry in hass.config_entries.async_entries(DOMAIN)
        ],
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/get",
        vol.Required("entry_id"): str,
    }
)
@websocket_api.require_admin
@callback
def websocket_get_room(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return one room and its lossless mode matrix."""
    if (entry := _entry_or_error(hass, connection, msg)) is None:
        return
    connection.send_result(msg["id"], build_editor_payload(hass, entry))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/panel/save",
        vol.Required("entry_id"): str,
        vol.Required("revision"): str,
        vol.Required("name"): str,
        vol.Required("profile_strategy"): vol.In(
            [
                PROFILE_STRATEGY_DEFAULT,
                PROFILE_STRATEGY_MODE,
                PROFILE_STRATEGY_PERIOD,
            ]
        ),
        vol.Optional("mode_entity"): vol.Any(str, None),
        vol.Required("controlled_entities"): list,
        vol.Required("modes"): list,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_save_room(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Optimistically save one room and reload only that entry."""
    if (entry := _entry_or_error(hass, connection, msg)) is None:
        return
    current = _entry_config(entry)
    if msg["revision"] != config_revision(current):
        connection.send_error(
            msg["id"],
            websocket_api.ERR_INVALID_FORMAT,
            "This room changed after the editor loaded; reload before saving",
        )
        return
    try:
        config = apply_mode_table(
            current,
            name=msg["name"],
            profile_strategy=msg["profile_strategy"],
            mode_entity=msg.get("mode_entity"),
            rows=msg["modes"],
        )
        config = apply_entity_scope(config, msg["controlled_entities"])
    except vol.Invalid as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, str(err))
        return
    hass.config_entries.async_update_entry(
        entry,
        title=config[CONF_NAME],
        options=config,
        minor_version=max(entry.minor_version, 2),
    )
    await hass.config_entries.async_reload(entry.entry_id)
    connection.send_result(msg["id"], build_editor_payload(hass, entry))


async def async_register_frontend(hass: HomeAssistant) -> None:
    """Register the panel resources and WebSocket commands once."""
    websocket_api.async_register_command(hass, websocket_create_room)
    websocket_api.async_register_command(hass, websocket_list_rooms)
    websocket_api.async_register_command(hass, websocket_get_room)
    websocket_api.async_register_command(hass, websocket_save_room)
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

"""Normalized v2 configuration model."""

from __future__ import annotations

import math
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from homeassistant.core import valid_entity_id

from . import const

_LIST_FIELDS = (
    const.CONF_AREA_IDS,
    const.CONF_CONTROLLED_ENTITIES,
    const.CONF_ACTIVATE_ENTITIES,
    const.CONF_OFF_ENTITIES,
    const.CONF_FORCE_ENTITIES,
    const.CONF_ACTIVATION_MOTION_ENTITIES,
    const.CONF_ACTIVATION_CONTACT_OPEN_ENTITIES,
    const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES,
    const.CONF_ACTIVATION_PRESENCE_ENTITIES,
    const.CONF_ACTIVATION_SWITCH_ON_ENTITIES,
    const.CONF_ACTIVATION_SWITCH_OFF_ENTITIES,
    const.CONF_ACTIVATION_TRIGGERS,
    const.CONF_ALL_MOTION_STAY_ENTITIES,
    const.CONF_BLOCKING_MOTION_ENTITIES,
    const.CONF_TURN_OFF_BLOCK_ON_ENTITIES,
    const.CONF_ALL_OFF_ENTITIES,
    const.CONF_TURN_OFF_MOTION_ENTITIES,
    const.CONF_TURN_OFF_CONTACT_CLOSED_ENTITIES,
    const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES,
    const.CONF_TURN_OFF_PRESENCE_ENTITIES,
    const.CONF_TURN_OFF_SWITCH_ON_ENTITIES,
    const.CONF_TURN_OFF_SWITCH_OFF_ENTITIES,
    const.CONF_TURN_OFF_TRIGGERS,
)

_ORIGIN_FIELDS = (
    const.CONF_ACTIVATION_SWITCH_ON_ORIGIN,
    const.CONF_ACTIVATION_SWITCH_OFF_ORIGIN,
    const.CONF_TURN_OFF_SWITCH_ON_ORIGIN,
    const.CONF_TURN_OFF_SWITCH_OFF_ORIGIN,
    const.CONF_MANUAL_OFF_ORIGIN,
    const.CONF_MANUAL_LEVEL_ORIGIN,
)


def _stable_unique(values: list[Any]) -> list[Any]:
    """Deduplicate selector values without requiring them to be hashable."""

    unique: list[Any] = []
    for value in values:
        if value not in unique:
            unique.append(value)
    return unique


def _normalize_activation_levels(
    raw: Any, *, active_entities: set[Any]
) -> dict[str, float]:
    """Keep only safe light-level targets for Act-enabled controlled lights."""

    if not isinstance(raw, Mapping):
        return {}
    normalized: dict[str, float] = {}
    for entity_id, level in raw.items():
        if (
            not isinstance(entity_id, str)
            or not valid_entity_id(entity_id)
            or not entity_id.startswith("light.")
            or entity_id not in active_entities
            or isinstance(level, bool)
            or not isinstance(level, (int, float))
            or not math.isfinite(float(level))
            or not 0 <= level <= 100
        ):
            continue
        normalized[entity_id] = float(level)
    return {entity_id: normalized[entity_id] for entity_id in sorted(normalized)}


def _normalize_optional_nonnegative_number(value: Any) -> float | None:
    """Keep one finite, nonnegative threshold or fail closed to absent."""

    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) < 0
    ):
        return None
    return float(value)


def normalize_rule(raw: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return a complete, JSON-safe live rule configuration."""

    data = deepcopy(dict(raw or {}))
    # Remove the v0.2 guarded-pilot markers during normal read/write migration.
    data.pop("shadow_only", None)
    data.pop("commands_enabled", None)
    data[const.CONF_SCHEMA_VERSION] = const.SCHEMA_VERSION
    data[const.CONF_NAME] = str(data.get(const.CONF_NAME) or "Unnamed rule").strip()
    data[const.CONF_ENABLED] = bool(data.get(const.CONF_ENABLED, True))
    for key in _LIST_FIELDS:
        value = data.get(key, [])
        data[key] = _stable_unique(value if isinstance(value, list) else [])
    for key in _ORIGIN_FIELDS:
        policy = str(data.get(key, const.ORIGIN_POLICY_ANY_EXTERNAL))
        data[key] = (
            policy
            if policy in const.ORIGIN_POLICIES
            else const.ORIGIN_POLICY_ANY_EXTERNAL
        )

    activation_lux = _normalize_optional_nonnegative_number(
        data.get(const.CONF_ACTIVATION_ILLUMINANCE_BELOW)
    )
    turn_off_lux = _normalize_optional_nonnegative_number(
        data.get(const.CONF_TURN_OFF_ILLUMINANCE_ABOVE)
    )
    if (
        activation_lux is not None
        and turn_off_lux is not None
        and activation_lux > turn_off_lux
    ):
        activation_lux = None
        turn_off_lux = None
    data[const.CONF_ACTIVATION_ILLUMINANCE_BELOW] = activation_lux
    data[const.CONF_TURN_OFF_ILLUMINANCE_ABOVE] = turn_off_lux

    controlled = data[const.CONF_CONTROLLED_ENTITIES]
    activate = set(data[const.CONF_ACTIVATE_ENTITIES]) & set(controlled)
    turn_off = set(data[const.CONF_OFF_ENTITIES]) & set(controlled)
    force = set(data[const.CONF_FORCE_ENTITIES]) & set(controlled)
    data[const.CONF_ACTIVATE_ENTITIES] = [
        item for item in controlled if item in activate
    ]
    data[const.CONF_OFF_ENTITIES] = [item for item in controlled if item in turn_off]
    data[const.CONF_FORCE_ENTITIES] = [item for item in controlled if item in force]
    activation_levels = _normalize_activation_levels(
        data.get(const.CONF_ACTIVATION_LEVELS), active_entities=activate
    )
    data[const.CONF_ACTIVATION_LEVELS] = activation_levels
    data[const.CONF_DEVICE_ROWS] = {
        entity_id: {
            "act": entity_id in activate,
            "off": entity_id in turn_off,
            "force": entity_id in force,
            **(
                {"activation_level": activation_levels[entity_id]}
                if entity_id in activation_levels
                else {}
            ),
        }
        for entity_id in controlled
    }

    delay = data.get(const.CONF_TURN_OFF_DELAY, {"minutes": 5})
    data[const.CONF_TURN_OFF_DELAY] = (
        dict(delay) if isinstance(delay, Mapping) else {"minutes": 5}
    )
    for key in (
        const.CONF_ACTIVATION_DELAY,
        const.CONF_ELAPSED_TURN_OFF,
        const.CONF_MOTION_STAY,
    ):
        duration = data.get(key, {})
        data[key] = dict(duration) if isinstance(duration, Mapping) else {}
    elapsed_from = str(data.get(const.CONF_ELAPSED_FROM, const.ELAPSED_FROM_LAST))
    data[const.CONF_ELAPSED_FROM] = (
        elapsed_from
        if elapsed_from in const.ELAPSED_FROM_OPTIONS
        else const.ELAPSED_FROM_LAST
    )
    data[const.CONF_BLOCK_WHILE_STAYS_PENDING] = bool(
        data.get(const.CONF_BLOCK_WHILE_STAYS_PENDING, False)
    )
    data[const.CONF_BLOCK_WHILE_MOTION_ACTIVE] = bool(
        data.get(const.CONF_BLOCK_WHILE_MOTION_ACTIVE, False)
    )
    data[const.CONF_DO_NOT_ACTIVATE] = bool(data.get(const.CONF_DO_NOT_ACTIVATE, False))
    data[const.CONF_TURN_OFF_EVEN_IF_PARTIAL] = bool(
        data.get(const.CONF_TURN_OFF_EVEN_IF_PARTIAL, False)
    )
    data[const.CONF_MANUAL_OFF_LOCKOUT] = bool(
        data.get(const.CONF_MANUAL_OFF_LOCKOUT, False)
    )
    data[const.CONF_MANUAL_LEVEL_OVERRIDE] = bool(
        data.get(const.CONF_MANUAL_LEVEL_OVERRIDE, False)
    )
    return data

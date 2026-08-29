"""Validated, revisioned live-rule drafts backed by config subentries."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType
from typing import Any
from uuid import uuid4

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import ATTR_DEVICE_CLASS, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er

from . import const
from .direct_trigger_catalog import direct_trigger_reference
from .direct_triggers import DirectTriggerConfigError, validate_direct_trigger_config
from .model import normalize_rule
from .runtime import shadow_rule_from_subentry


class RuleDraftError(ValueError):
    """A user-correctable validation failure for a rule draft."""


@dataclass(frozen=True, slots=True)
class ValidatedRuleDraft:
    """A normalized draft and its non-blocking repair/conflict warnings."""

    config: dict[str, Any]
    warnings: list[dict[str, Any]]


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
_WRITABLE_FIELDS = frozenset(
    {
        const.CONF_NAME,
        const.CONF_ENABLED,
        *_LIST_FIELDS,
        *_ORIGIN_FIELDS,
        const.CONF_TURN_OFF_DELAY,
        const.CONF_ACTIVATION_DELAY,
        const.CONF_ELAPSED_TURN_OFF,
        const.CONF_MOTION_STAY,
        const.CONF_ELAPSED_FROM,
        const.CONF_BLOCK_WHILE_STAYS_PENDING,
        const.CONF_BLOCK_WHILE_MOTION_ACTIVE,
        const.CONF_DO_NOT_ACTIVATE,
        const.CONF_TURN_OFF_EVEN_IF_PARTIAL,
        const.CONF_MANUAL_OFF_LOCKOUT,
        const.CONF_MANUAL_LEVEL_OVERRIDE,
        const.CONF_ACTIVATION_LEVELS,
        const.CONF_ACTIVATION_ILLUMINANCE_BELOW,
        const.CONF_TURN_OFF_ILLUMINANCE_ABOVE,
        const.CONF_SCHEMA_VERSION,
    }
)
_DURATION_KEYS = frozenset({"days", "hours", "minutes", "seconds", "milliseconds"})
_MOTION_DOMAINS = {"binary_sensor"}
_MOTION_CLASSES = set(const.MOTION_DEVICE_CLASSES)
_CONTACT_CLASSES = set(const.CONTACT_DEVICE_CLASSES)
_PRESENCE_DOMAINS = {"person", "device_tracker", "binary_sensor"}
_SWITCH_DOMAINS = {"switch", "input_boolean"}
_STATEFUL_DOMAINS = set(const.STATEFUL_DOMAINS)


def config_revision(config: Mapping[str, Any]) -> str:
    """Return a stable SHA-256 revision for one normalized configuration."""

    encoded = json.dumps(
        config, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()
    return sha256(encoded).hexdigest()


def _entity_values(raw: Mapping[str, Any], field: str) -> list[str]:
    value = raw.get(field, [])
    if not isinstance(value, list):
        raise RuleDraftError(f"{field} must be a list")
    if not all(isinstance(item, str) and valid_entity_id(item) for item in value):
        raise RuleDraftError(f"{field} contains an invalid entity_id")
    return value


def _entity_device_class(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    if state is not None and state.attributes.get(ATTR_DEVICE_CLASS) is not None:
        return str(state.attributes[ATTR_DEVICE_CLASS])
    entry = er.async_get(hass).async_get(entity_id)
    if entry is not None and entry.original_device_class is not None:
        return str(entry.original_device_class)
    return None


def _validate_source(
    hass: HomeAssistant,
    entity_id: str,
    *,
    field: str,
    domains: set[str],
    device_classes: set[str] | None = None,
) -> None:
    domain = entity_id.split(".", 1)[0]
    if domain not in domains:
        raise RuleDraftError(f"{field} does not accept {entity_id}")
    device_class = _entity_device_class(hass, entity_id)
    if (
        device_classes
        and device_class is not None
        and device_class not in device_classes
    ):
        raise RuleDraftError(f"{field} does not accept {entity_id}")


def _validate_duration(value: Any, field: str, *, allow_empty: bool) -> None:
    if not isinstance(value, Mapping):
        raise RuleDraftError(f"{field} must be a duration object")
    if not value and not allow_empty:
        raise RuleDraftError(f"{field} cannot be empty")
    unknown = set(value) - _DURATION_KEYS
    if unknown:
        raise RuleDraftError(f"Unsupported duration field: {sorted(unknown)[0]}")
    for key, amount in value.items():
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            raise RuleDraftError(f"{key} must be a nonnegative number")
        if not math.isfinite(float(amount)) or amount < 0:
            raise RuleDraftError(f"{key} must be a finite nonnegative number")


def _validate_illuminance_threshold(
    data: dict[str, Any], field: str, *, required: bool
) -> float | None:
    """Validate one optional finite, nonnegative lux threshold."""

    value = data.get(field)
    if value is None:
        if required:
            raise RuleDraftError(f"{field} is required when illuminance is selected")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuleDraftError(f"{field} must be a nonnegative number")
    threshold = float(value)
    if not math.isfinite(threshold) or threshold < 0:
        raise RuleDraftError(f"{field} must be a finite nonnegative number")
    data[field] = threshold
    return threshold


def _validate_activation_levels(data: Mapping[str, Any]) -> None:
    """Validate per-light Activation targets without accepting arbitrary objects."""

    value = data.get(const.CONF_ACTIVATION_LEVELS, {})
    if not isinstance(value, Mapping):
        raise RuleDraftError(f"{const.CONF_ACTIVATION_LEVELS} must be an object")
    controlled = set(data[const.CONF_CONTROLLED_ENTITIES])
    active = set(data[const.CONF_ACTIVATE_ENTITIES])
    for entity_id, level in value.items():
        if not isinstance(entity_id, str) or not valid_entity_id(entity_id):
            raise RuleDraftError(
                f"{const.CONF_ACTIVATION_LEVELS} contains an invalid entity_id"
            )
        if not entity_id.startswith("light."):
            raise RuleDraftError(
                f"{const.CONF_ACTIVATION_LEVELS} accepts only light entities"
            )
        if entity_id not in controlled or entity_id not in active:
            raise RuleDraftError(
                f"{const.CONF_ACTIVATION_LEVELS} must target Act-enabled "
                "controlled lights"
            )
        if isinstance(level, bool) or not isinstance(level, (int, float)):
            raise RuleDraftError(
                f"{const.CONF_ACTIVATION_LEVELS} values must be finite percentages"
            )
        if not math.isfinite(float(level)) or not 0 <= level <= 100:
            raise RuleDraftError(
                f"{const.CONF_ACTIVATION_LEVELS} values must be "
                "percentages from 0 to 100"
            )


def _validate_trigger_list(value: list[Any], field: str) -> None:
    for trigger in value:
        try:
            validate_direct_trigger_config(trigger)
        except DirectTriggerConfigError as err:
            raise RuleDraftError(f"{field}: {err}") from err


def _validate_areas(hass: HomeAssistant, area_ids: Sequence[str]) -> None:
    if not all(isinstance(area_id, str) and area_id for area_id in area_ids):
        raise RuleDraftError(f"{const.CONF_AREA_IDS} contains an invalid area")
    areas = ar.async_get(hass)
    for area_id in area_ids:
        if areas.async_get_area(area_id) is None:
            raise RuleDraftError(f"Unknown area_id: {area_id}")


def _validate_name(
    entry: ConfigEntry,
    name: Any,
    *,
    except_subentry_id: str | None,
) -> str:
    if not isinstance(name, str):
        raise RuleDraftError("name must be text")
    normalized = name.strip()
    if not normalized:
        raise RuleDraftError("name is required")
    if len(normalized) > 128:
        raise RuleDraftError("name must be 128 characters or fewer")
    duplicate = next(
        (
            subentry
            for subentry in entry.subentries.values()
            if subentry.subentry_type == const.SUBENTRY_TYPE_RULE
            and subentry.subentry_id != except_subentry_id
            and subentry.title.casefold() == normalized.casefold()
        ),
        None,
    )
    if duplicate is not None:
        raise RuleDraftError("A rule with this name already exists")
    return normalized


def _configured_entity_ids(subentry: ConfigSubentry) -> set[str]:
    """Return entity IDs retained by one already-saved rule."""

    config = shadow_rule_from_subentry(subentry).config
    entity_ids: set[str] = set()
    for field in _LIST_FIELDS:
        if field in {
            const.CONF_AREA_IDS,
            const.CONF_ACTIVATION_TRIGGERS,
            const.CONF_TURN_OFF_TRIGGERS,
        }:
            continue
        entity_ids.update(
            entity_id
            for entity_id in config.get(field, [])
            if isinstance(entity_id, str) and valid_entity_id(entity_id)
        )
    return entity_ids


def _is_missing_entity(hass: HomeAssistant, entity_id: str) -> bool:
    """Return whether an ID is absent from both state and entity registries."""

    return (
        hass.states.get(entity_id) is None
        and er.async_get(hass).async_get(entity_id) is None
    )


def _reject_new_missing_entities(
    hass: HomeAssistant,
    data: Mapping[str, Any],
    *,
    retained_entity_ids: set[str],
) -> None:
    """Allow only an edited rule's previously saved missing entities as repair items."""

    for field in _LIST_FIELDS:
        if field in {
            const.CONF_AREA_IDS,
            const.CONF_ACTIVATION_TRIGGERS,
            const.CONF_TURN_OFF_TRIGGERS,
        }:
            continue
        for entity_id in data[field]:
            if entity_id not in retained_entity_ids and _is_missing_entity(
                hass, entity_id
            ):
                raise RuleDraftError(
                    f"{field} references a missing entity: {entity_id}"
                )


def _repair_warnings(
    hass: HomeAssistant, config: Mapping[str, Any]
) -> list[dict[str, Any]]:
    fields_by_entity: dict[str, list[str]] = defaultdict(list)
    for field in _LIST_FIELDS:
        if field in {
            const.CONF_AREA_IDS,
            const.CONF_ACTIVATION_TRIGGERS,
            const.CONF_TURN_OFF_TRIGGERS,
        }:
            continue
        for entity_id in config.get(field, []):
            if isinstance(entity_id, str) and valid_entity_id(entity_id):
                fields_by_entity[entity_id].append(field)

    warnings: list[dict[str, Any]] = []
    registry = er.async_get(hass)
    for entity_id, fields in sorted(fields_by_entity.items()):
        state = hass.states.get(entity_id)
        entity = registry.async_get(entity_id)
        if state is None:
            warnings.append(
                {"code": "missing_state", "entity_id": entity_id, "fields": fields}
            )
        elif state.state in {STATE_UNKNOWN, STATE_UNAVAILABLE}:
            warnings.append(
                {"code": "unavailable", "entity_id": entity_id, "fields": fields}
            )
        if entity is not None and entity.disabled_by is not None:
            warnings.append(
                {"code": "disabled", "entity_id": entity_id, "fields": fields}
            )

    conflict_pairs = (
        (
            const.CONF_ACTIVATION_SWITCH_ON_ENTITIES,
            const.CONF_TURN_OFF_SWITCH_ON_ENTITIES,
        ),
        (
            const.CONF_ACTIVATION_SWITCH_OFF_ENTITIES,
            const.CONF_TURN_OFF_SWITCH_OFF_ENTITIES,
        ),
    )
    for activation_field, turn_off_field in conflict_pairs:
        for entity_id in sorted(
            set(config.get(activation_field, [])) & set(config.get(turn_off_field, []))
        ):
            warnings.append(
                {
                    "code": "ambiguous_event_overlap",
                    "entity_id": entity_id,
                    "fields": [activation_field, turn_off_field],
                }
            )
    activation_triggers = {
        json.dumps(item, sort_keys=True, separators=(",", ":"))
        for item in config.get(const.CONF_ACTIVATION_TRIGGERS, [])
    }
    for trigger in config.get(const.CONF_TURN_OFF_TRIGGERS, []):
        if (
            json.dumps(trigger, sort_keys=True, separators=(",", ":"))
            in activation_triggers
        ):
            warnings.append(
                {
                    "code": "ambiguous_trigger_overlap",
                    "fields": [
                        const.CONF_ACTIVATION_TRIGGERS,
                        const.CONF_TURN_OFF_TRIGGERS,
                    ],
                }
            )
            break
    return warnings


def _cross_rule_output_warnings(
    entry: ConfigEntry,
    config: Mapping[str, Any],
    *,
    except_subentry_id: str | None,
) -> list[dict[str, Any]]:
    """Warn when another rule controls an output selected by this rule."""

    selected = set(config.get(const.CONF_CONTROLLED_ENTITIES, []))
    if not selected:
        return []
    owners: dict[str, list[dict[str, str]]] = defaultdict(list)
    for subentry in entry.subentries.values():
        if (
            subentry.subentry_type != const.SUBENTRY_TYPE_RULE
            or subentry.subentry_id == except_subentry_id
        ):
            continue
        other = shadow_rule_from_subentry(subentry)
        for entity_id in selected & set(
            other.config.get(const.CONF_CONTROLLED_ENTITIES, [])
        ):
            owners[entity_id].append(
                {
                    "rule_id": other.rule_id,
                    "subentry_id": other.subentry_id,
                    "name": str(other.config[const.CONF_NAME]),
                }
            )
    return [
        {
            "code": "controlled_output_overlap",
            "entity_id": entity_id,
            "other_rules": sorted(
                other_rules, key=lambda item: (item["name"].casefold(), item["rule_id"])
            ),
        }
        for entity_id, other_rules in sorted(owners.items())
    ]


def _reject_enabled_output_overlap(
    entry: ConfigEntry,
    config: Mapping[str, Any],
    *,
    except_subentry_id: str | None,
) -> None:
    """Ensure one enabled rule is the sole controller for each selected output."""

    if not bool(config.get(const.CONF_ENABLED, True)):
        return
    selected = set(config.get(const.CONF_CONTROLLED_ENTITIES, []))
    conflicts: set[str] = set()
    for subentry in entry.subentries.values():
        if (
            subentry.subentry_type != const.SUBENTRY_TYPE_RULE
            or subentry.subentry_id == except_subentry_id
        ):
            continue
        other = shadow_rule_from_subentry(subentry)
        if not bool(other.config.get(const.CONF_ENABLED, True)):
            continue
        conflicts.update(
            selected & set(other.config.get(const.CONF_CONTROLLED_ENTITIES, []))
        )
    if conflicts:
        raise RuleDraftError(
            "Enabled rules cannot share controlled outputs: "
            + ", ".join(sorted(conflicts))
        )


def _rule_warnings(
    hass: HomeAssistant,
    config: Mapping[str, Any],
    *,
    entry: ConfigEntry | None = None,
    except_subentry_id: str | None = None,
) -> list[dict[str, Any]]:
    """Collect non-blocking repair and cross-rule ownership warnings."""

    warnings = _repair_warnings(hass, config)
    if entry is not None:
        warnings.extend(
            _cross_rule_output_warnings(
                entry, config, except_subentry_id=except_subentry_id
            )
        )
    return warnings


def validate_rule_draft(
    hass: HomeAssistant,
    entry: ConfigEntry,
    raw: Mapping[str, Any],
    *,
    except_subentry_id: str | None = None,
) -> ValidatedRuleDraft:
    """Validate a draft without mutating Home Assistant or issuing commands."""

    unknown = set(raw) - _WRITABLE_FIELDS
    if unknown:
        raise RuleDraftError(f"Unsupported rule field: {sorted(unknown)[0]}")
    data = dict(raw)
    if const.CONF_ENABLED in data and not isinstance(data[const.CONF_ENABLED], bool):
        raise RuleDraftError(f"{const.CONF_ENABLED} must be true or false")
    data.setdefault(const.CONF_ENABLED, True)
    data[const.CONF_NAME] = _validate_name(
        entry, data.get(const.CONF_NAME), except_subentry_id=except_subentry_id
    )
    for field in _LIST_FIELDS:
        if field == const.CONF_AREA_IDS:
            value = data.get(field, [])
            if not isinstance(value, list):
                raise RuleDraftError(f"{field} must be a list")
            data[field] = value
            continue
        if field in {
            const.CONF_ACTIVATION_TRIGGERS,
            const.CONF_TURN_OFF_TRIGGERS,
        }:
            value = data.get(field, [])
            if not isinstance(value, list):
                raise RuleDraftError(f"{field} must be a list")
            data[field] = value
            continue
        values = _entity_values(data, field)
        data[field] = values
    _validate_areas(hass, data[const.CONF_AREA_IDS])

    retained_entity_ids: set[str] = set()
    if except_subentry_id is not None:
        subentry = entry.subentries.get(except_subentry_id)
        if subentry is None or subentry.subentry_type != const.SUBENTRY_TYPE_RULE:
            raise RuleDraftError("Unknown rule")
        retained_entity_ids = _configured_entity_ids(subentry)
    _reject_new_missing_entities(hass, data, retained_entity_ids=retained_entity_ids)

    controlled = data[const.CONF_CONTROLLED_ENTITIES]
    if not controlled:
        raise RuleDraftError("At least one controlled entity is required")
    for entity_id in controlled:
        _validate_source(
            hass,
            entity_id,
            field=const.CONF_CONTROLLED_ENTITIES,
            domains=set(const.CONTROLLED_DOMAINS),
        )
    controlled_set = set(controlled)
    for field in (
        const.CONF_ACTIVATE_ENTITIES,
        const.CONF_OFF_ENTITIES,
        const.CONF_FORCE_ENTITIES,
    ):
        if not set(data[field]) <= controlled_set:
            raise RuleDraftError(f"{field} must be selected from controlled_entities")

    source_specs = (
        (
            const.CONF_ACTIVATION_MOTION_ENTITIES,
            _MOTION_DOMAINS,
            _MOTION_CLASSES,
        ),
        (
            const.CONF_TURN_OFF_MOTION_ENTITIES,
            _MOTION_DOMAINS,
            _MOTION_CLASSES,
        ),
        (
            const.CONF_ALL_MOTION_STAY_ENTITIES,
            _MOTION_DOMAINS,
            _MOTION_CLASSES,
        ),
        (
            const.CONF_BLOCKING_MOTION_ENTITIES,
            _MOTION_DOMAINS,
            _MOTION_CLASSES,
        ),
        (const.CONF_TURN_OFF_BLOCK_ON_ENTITIES, _STATEFUL_DOMAINS, None),
        (const.CONF_ALL_OFF_ENTITIES, _STATEFUL_DOMAINS, None),
        (
            const.CONF_ACTIVATION_CONTACT_OPEN_ENTITIES,
            _MOTION_DOMAINS,
            _CONTACT_CLASSES,
        ),
        (
            const.CONF_TURN_OFF_CONTACT_CLOSED_ENTITIES,
            _MOTION_DOMAINS,
            _CONTACT_CLASSES,
        ),
        (const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES, {"sensor"}, {"illuminance"}),
        (const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES, {"sensor"}, {"illuminance"}),
        (
            const.CONF_ACTIVATION_PRESENCE_ENTITIES,
            _PRESENCE_DOMAINS,
            None,
        ),
        (
            const.CONF_TURN_OFF_PRESENCE_ENTITIES,
            _PRESENCE_DOMAINS,
            None,
        ),
        (const.CONF_ACTIVATION_SWITCH_ON_ENTITIES, _SWITCH_DOMAINS, None),
        (const.CONF_ACTIVATION_SWITCH_OFF_ENTITIES, _SWITCH_DOMAINS, None),
        (const.CONF_TURN_OFF_SWITCH_ON_ENTITIES, _SWITCH_DOMAINS, None),
        (const.CONF_TURN_OFF_SWITCH_OFF_ENTITIES, _SWITCH_DOMAINS, None),
    )
    for field, domains, device_classes in source_specs:
        for entity_id in data[field]:
            _validate_source(
                hass,
                entity_id,
                field=field,
                domains=domains,
                device_classes=device_classes,
            )
    activation_lux = _validate_illuminance_threshold(
        data,
        const.CONF_ACTIVATION_ILLUMINANCE_BELOW,
        required=bool(data[const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES]),
    )
    turn_off_lux = _validate_illuminance_threshold(
        data,
        const.CONF_TURN_OFF_ILLUMINANCE_ABOVE,
        required=bool(data[const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES]),
    )
    if (
        activation_lux is not None
        and turn_off_lux is not None
        and activation_lux > turn_off_lux
    ):
        raise RuleDraftError(
            f"{const.CONF_ACTIVATION_ILLUMINANCE_BELOW} cannot exceed "
            f"{const.CONF_TURN_OFF_ILLUMINANCE_ABOVE}"
        )
    for field in (
        const.CONF_ACTIVATION_PRESENCE_ENTITIES,
        const.CONF_TURN_OFF_PRESENCE_ENTITIES,
    ):
        for entity_id in data[field]:
            if entity_id.startswith("binary_sensor."):
                device_class = _entity_device_class(hass, entity_id)
                if device_class is not None and device_class not in {
                    "occupancy",
                    "presence",
                }:
                    raise RuleDraftError(f"{field} does not accept {entity_id}")

    _validate_trigger_list(
        data[const.CONF_ACTIVATION_TRIGGERS], const.CONF_ACTIVATION_TRIGGERS
    )
    _validate_trigger_list(
        data[const.CONF_TURN_OFF_TRIGGERS], const.CONF_TURN_OFF_TRIGGERS
    )
    if const.CONF_TURN_OFF_DELAY in data:
        _validate_duration(
            data[const.CONF_TURN_OFF_DELAY],
            const.CONF_TURN_OFF_DELAY,
            allow_empty=False,
        )
    for field in (
        const.CONF_ACTIVATION_DELAY,
        const.CONF_ELAPSED_TURN_OFF,
        const.CONF_MOTION_STAY,
    ):
        if field in data:
            _validate_duration(data[field], field, allow_empty=True)
    if (
        const.CONF_ELAPSED_FROM in data
        and data[const.CONF_ELAPSED_FROM] not in const.ELAPSED_FROM_OPTIONS
    ):
        raise RuleDraftError(f"Unsupported {const.CONF_ELAPSED_FROM} policy")
    for field in (
        const.CONF_BLOCK_WHILE_STAYS_PENDING,
        const.CONF_BLOCK_WHILE_MOTION_ACTIVE,
        const.CONF_DO_NOT_ACTIVATE,
        const.CONF_TURN_OFF_EVEN_IF_PARTIAL,
        const.CONF_MANUAL_OFF_LOCKOUT,
        const.CONF_MANUAL_LEVEL_OVERRIDE,
    ):
        if field in data and not isinstance(data[field], bool):
            raise RuleDraftError(f"{field} must be true or false")
    _validate_activation_levels(data)
    for field in _ORIGIN_FIELDS:
        if field in data and data[field] not in const.ORIGIN_POLICIES:
            raise RuleDraftError(f"Unsupported origin policy for {field}")

    config = normalize_rule(data)
    _reject_enabled_output_overlap(entry, config, except_subentry_id=except_subentry_id)
    return ValidatedRuleDraft(
        config=config,
        warnings=_rule_warnings(
            hass,
            config,
            entry=entry,
            except_subentry_id=except_subentry_id,
        ),
    )


def rule_payload(
    hass: HomeAssistant,
    subentry: ConfigSubentry,
    *,
    entry: ConfigEntry | None = None,
) -> dict[str, Any]:
    """Return a full, revisioned payload with repair warnings."""

    shadow_rule = shadow_rule_from_subentry(subentry)
    direct_inputs = {
        role: [
            reference
            for trigger in shadow_rule.config[field]
            if (reference := direct_trigger_reference(trigger)) is not None
        ]
        for role, field in (
            ("activation", const.CONF_ACTIVATION_TRIGGERS),
            ("turn_off", const.CONF_TURN_OFF_TRIGGERS),
        )
    }
    return {
        "rule_id": shadow_rule.rule_id,
        "subentry_id": shadow_rule.subentry_id,
        "name": shadow_rule.config[const.CONF_NAME],
        "revision": config_revision(shadow_rule.config),
        "config": shadow_rule.config,
        "direct_inputs": direct_inputs,
        "warnings": _rule_warnings(
            hass,
            shadow_rule.config,
            entry=entry,
            except_subentry_id=shadow_rule.subentry_id,
        ),
        "control": {
            "enabled": bool(shadow_rule.config[const.CONF_ENABLED]),
            "commands_enabled": bool(shadow_rule.config[const.CONF_ENABLED]),
        },
    }


def create_rule_subentry(
    hass: HomeAssistant, entry: ConfigEntry, config: Mapping[str, Any]
) -> ConfigSubentry:
    """Persist a validated rule through Home Assistant's config-entry API."""

    data = normalize_rule(config)
    rule_id = uuid4().hex
    data[const.CONF_RULE_ID] = rule_id
    subentry = ConfigSubentry(
        data=MappingProxyType(data),
        subentry_type=const.SUBENTRY_TYPE_RULE,
        title=str(data[const.CONF_NAME]),
        unique_id=rule_id,
    )
    if not hass.config_entries.async_add_subentry(entry, subentry):
        raise RuntimeError("Home Assistant could not create the rule")
    return subentry


def update_rule_subentry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    config: Mapping[str, Any],
) -> ConfigSubentry:
    """Persist a validated edit through Home Assistant's config-entry API."""

    data = normalize_rule(config)
    data[const.CONF_RULE_ID] = str(subentry.unique_id or subentry.subentry_id)
    if not hass.config_entries.async_update_subentry(
        entry, subentry, data=MappingProxyType(data), title=str(data[const.CONF_NAME])
    ):
        raise RuntimeError("Home Assistant could not update the rule")
    return entry.subentries[subentry.subentry_id]


def remove_rule_subentry(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry
) -> None:
    """Delete exactly one confirmed subentry through Home Assistant's API."""

    if not hass.config_entries.async_remove_subentry(entry, subentry.subentry_id):
        raise RuntimeError("Home Assistant could not delete the rule")

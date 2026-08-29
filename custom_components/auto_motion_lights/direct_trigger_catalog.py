"""Filtered, opaque direct-input catalog for Lutron and Z-Wave devices."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Final

import voluptuous_serialize
from homeassistant.components.device_automation import (
    DeviceAutomationType,
    async_get_device_automation_platform,
    async_get_device_automations,
)
from homeassistant.components.device_automation.trigger import (
    async_validate_trigger_config,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import (
    area_registry as ar,
)
from homeassistant.helpers import (
    config_validation as cv,
)
from homeassistant.helpers import (
    device_registry as dr,
)

_SUPPORTED_DOMAINS: Final = frozenset({"lutron_caseta", "zwave_js"})
_LUTRON_TYPES: Final = frozenset({"press", "release", "multi_tap"})
_ZWAVE_TYPES: Final = frozenset(
    {
        "event.value_notification.central_scene",
        "event.value_notification.scene_activation",
    }
)
_LUTRON_KEYS: Final = frozenset({"platform", "device_id", "domain", "type", "subtype"})
_ZWAVE_KEYS: Final = frozenset(
    {
        "platform",
        "device_id",
        "domain",
        "type",
        "command_class",
        "property",
        "property_key",
        "endpoint",
        "subtype",
    }
)
_ZWAVE_SELECTED_KEYS: Final = frozenset({*_ZWAVE_KEYS, "value"})
_MAX_CANDIDATE_DEVICES: Final = 500
_MAX_CHOICES_PER_DEVICE: Final = 256


class DirectTriggerCatalogError(ValueError):
    """The requested direct-input catalog cannot be proven safe and current."""


@dataclass(frozen=True, slots=True)
class DirectTriggerChoice:
    """One server-owned direct input with an opaque browser identifier."""

    source_id: str
    family: str
    label: str
    gesture: str
    config: dict[str, Any]

    def public_payload(self) -> dict[str, str]:
        """Return presentation data without exposing a raw trigger config."""

        return {
            "source_id": self.source_id,
            "family": self.family,
            "label": self.label,
            "gesture": self.gesture,
            "state_provenance": "not_available",
        }


@dataclass(frozen=True, slots=True)
class DirectTriggerCatalog:
    """A revision-bound set of choices for exactly one HA device."""

    device_id: str
    revision: str
    choices: tuple[DirectTriggerChoice, ...]

    def public_payload(self) -> dict[str, object]:
        """Return the bounded add-on-facing catalog."""

        return {
            "schema_version": 1,
            "device_id": self.device_id,
            "catalog_revision": self.revision,
            "inputs": [choice.public_payload() for choice in self.choices],
            "safety": {
                "direct_inputs_only": True,
                "physical_state_provenance": False,
                "actions": False,
                "services": False,
            },
        }


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _json_copy(value: object) -> dict[str, Any] | None:
    """Normalize enum-like scalar values and reject non-JSON trigger data."""

    try:
        encoded = _canonical_json(value)
        decoded = json.loads(encoded)
    except (TypeError, ValueError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _source_id(config: Mapping[str, object]) -> str:
    return f"direct_{sha256(_canonical_json(config).encode()).hexdigest()}"


def _humanize(value: object) -> str:
    text = str(value or "").replace("_", " ").strip()
    return text[:1].upper() + text[1:] if text else "Unknown"


def _base_allowed_trigger(raw: object, *, device_id: str) -> dict[str, Any] | None:
    """Accept only enumerated Lutron gestures and Z-Wave scene reports."""

    if not isinstance(raw, Mapping):
        return None
    candidate = dict(raw)
    candidate.pop("metadata", None)
    if "trigger" in candidate and "platform" not in candidate:
        candidate["platform"] = candidate.pop("trigger")
    trigger = _json_copy(candidate)
    if trigger is None or trigger.get("device_id") != device_id:
        return None
    if trigger.get("platform") != "device":
        return None
    domain = trigger.get("domain")
    trigger_type = trigger.get("type")
    if domain == "lutron_caseta":
        if (
            set(trigger) != _LUTRON_KEYS
            or trigger_type not in _LUTRON_TYPES
            or not isinstance(trigger.get("subtype"), str)
            or not trigger["subtype"]
        ):
            return None
        return trigger
    if domain == "zwave_js":
        if (
            set(trigger) != _ZWAVE_KEYS
            or trigger_type not in _ZWAVE_TYPES
            or isinstance(trigger.get("endpoint"), bool)
            or not isinstance(trigger.get("endpoint"), int)
            or not isinstance(trigger.get("subtype"), str)
            or not trigger["subtype"]
            or trigger.get("property") in {None, ""}
            or trigger.get("property_key") in {None, ""}
            or isinstance(trigger.get("command_class"), bool)
            or not isinstance(trigger.get("command_class"), int)
        ):
            return None
        return trigger
    return None


def direct_trigger_reference(raw: object) -> dict[str, str] | None:
    """Identify one persisted picker-owned trigger without exposing its fields."""

    if not isinstance(raw, Mapping):
        return None
    candidate = dict(raw)
    candidate.pop("metadata", None)
    if "trigger" in candidate and "platform" not in candidate:
        candidate["platform"] = candidate.pop("trigger")
    trigger = _json_copy(candidate)
    if trigger is None:
        return None
    device_id = trigger.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        return None
    if trigger.get("domain") == "zwave_js" and "value" in trigger:
        value = trigger.get("value")
        if (
            set(trigger) != _ZWAVE_SELECTED_KEYS
            or isinstance(value, bool)
            or not isinstance(value, int)
        ):
            return None
        base = dict(trigger)
        base.pop("value")
        if _base_allowed_trigger(base, device_id=device_id) is None:
            return None
    elif _base_allowed_trigger(trigger, device_id=device_id) is None:
        return None
    return {"device_id": device_id, "source_id": _source_id(trigger)}


def _loaded_supported_domains(hass, device: dr.DeviceEntry) -> set[str]:
    """Return supported integrations that still own this enabled device."""

    domains: set[str] = set()
    for entry_id in device.config_entries:
        entry = hass.config_entries.async_get_entry(entry_id)
        if (
            entry is not None
            and entry.domain in _SUPPORTED_DOMAINS
            and entry.state is ConfigEntryState.LOADED
        ):
            domains.add(entry.domain)
    return domains


def _device_name(device: dr.DeviceEntry) -> str:
    return str(device.name_by_user or device.name or device.id)


async def _zwave_values(hass, trigger: dict[str, Any]) -> tuple[tuple[int, str], ...]:
    """Read the official optional Central Scene value choices, if available."""

    try:
        platform = await async_get_device_automation_platform(
            hass, "zwave_js", DeviceAutomationType.TRIGGER
        )
        capabilities = await platform.async_get_trigger_capabilities(hass, trigger)
        extra = capabilities.get("extra_fields")
        if extra is None:
            return ()
        serialized = voluptuous_serialize.convert(
            extra, custom_serializer=cv.custom_serializer
        )
    except Exception as err:
        raise DirectTriggerCatalogError(
            "Z-Wave scene capabilities are unavailable"
        ) from err
    if not isinstance(serialized, list):
        return ()
    for field in serialized:
        if not isinstance(field, Mapping) or field.get("name") != "value":
            continue
        options = field.get("options")
        if not isinstance(options, list):
            return ()
        values: list[tuple[int, str]] = []
        for option in options:
            if (
                not isinstance(option, (list, tuple))
                or len(option) != 2
                or isinstance(option[0], bool)
            ):
                return ()
            try:
                raw_value = int(option[0])
            except (TypeError, ValueError):
                return ()
            values.append((raw_value, str(option[1])))
        return tuple(values)
    return ()


async def _choices_from_base(
    hass, device: dr.DeviceEntry, base: dict[str, Any]
) -> list[DirectTriggerChoice]:
    name = _device_name(device)
    domain = str(base["domain"])
    if domain == "lutron_caseta":
        gesture = str(base["type"])
        label = f"{name} — {_humanize(base['subtype'])} — {_humanize(gesture)}"
        return [
            DirectTriggerChoice(
                _source_id(base),
                "lutron_caseta_button",
                label,
                gesture,
                base,
            )
        ]

    family = (
        "zwave_js_central_scene"
        if base["type"] == "event.value_notification.central_scene"
        else "zwave_js_scene_activation"
    )
    scene = _humanize(base["subtype"])
    values = await _zwave_values(hass, base)
    if not values:
        label = f"{name} — {scene} — Any reported gesture"
        return [
            DirectTriggerChoice(
                _source_id(base), family, label, "any_reported_gesture", base
            )
        ]
    choices: list[DirectTriggerChoice] = []
    for raw_value, value_label in values:
        config = {**base, "value": raw_value}
        gesture = str(value_label)
        choices.append(
            DirectTriggerChoice(
                _source_id(config),
                family,
                f"{name} — {scene} — {_humanize(value_label)}",
                gesture,
                config,
            )
        )
    return choices


async def _enumerated_device_triggers(hass, device_id: str) -> list[dict[str, Any]]:
    try:
        by_device = await async_get_device_automations(
            hass, DeviceAutomationType.TRIGGER, [device_id]
        )
    except Exception as err:
        raise DirectTriggerCatalogError("Device triggers are unavailable") from err
    raw_triggers = by_device.get(device_id, [])
    return [
        trigger
        for raw in raw_triggers
        if (trigger := _base_allowed_trigger(raw, device_id=device_id)) is not None
    ]


async def async_build_device_trigger_catalog(
    hass, device_id: str
) -> DirectTriggerCatalog:
    """Enumerate one exact device and return opaque, revision-bound choices."""

    if not isinstance(device_id, str) or not device_id or len(device_id) > 128:
        raise DirectTriggerCatalogError("Invalid device_id")
    device = dr.async_get(hass).async_get(device_id)
    if device is None or device.disabled_by is not None:
        raise DirectTriggerCatalogError("Direct-input device is unavailable")
    if not _loaded_supported_domains(hass, device):
        raise DirectTriggerCatalogError("Direct-input integration is not loaded")

    choices: list[DirectTriggerChoice] = []
    for base in await _enumerated_device_triggers(hass, device_id):
        choices.extend(await _choices_from_base(hass, device, base))
        if len(choices) > _MAX_CHOICES_PER_DEVICE:
            raise DirectTriggerCatalogError("Direct-input catalog is too large")
    choices.sort(key=lambda item: (item.label.casefold(), item.source_id))
    canonical_configs = [choice.config for choice in choices]
    revision = sha256(_canonical_json(canonical_configs).encode()).hexdigest()
    return DirectTriggerCatalog(device_id, revision, tuple(choices))


async def async_resolve_device_trigger(
    hass,
    *,
    device_id: str,
    source_id: str,
    catalog_revision: str,
) -> dict[str, Any]:
    """Resolve and revalidate one opaque choice against the current catalog."""

    catalog = await async_build_device_trigger_catalog(hass, device_id)
    if catalog_revision != catalog.revision:
        raise DirectTriggerCatalogError("Direct-input catalog changed; refresh it")
    matches = [choice for choice in catalog.choices if choice.source_id == source_id]
    if len(matches) != 1:
        raise DirectTriggerCatalogError("Unknown direct-input selection")
    try:
        validated = await async_validate_trigger_config(hass, matches[0].config)
    except Exception as err:
        raise DirectTriggerCatalogError(
            "Direct-input selection is no longer valid"
        ) from err
    normalized = _json_copy(validated)
    if normalized is None:
        raise DirectTriggerCatalogError("Direct-input validation was not JSON-safe")
    normalized.pop("metadata", None)
    return normalized


async def async_build_trigger_devices(
    hass, *, area_id: str | None = None, limit: int = 100
) -> dict[str, object]:
    """Return enabled supported devices that expose at least one direct input."""

    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise DirectTriggerCatalogError("limit must be an integer from 1 to 100")
    if area_id is not None:
        if not isinstance(area_id, str) or not area_id:
            raise DirectTriggerCatalogError("Invalid area_id")
        if ar.async_get(hass).async_get_area(area_id) is None:
            raise DirectTriggerCatalogError("Unknown area_id")

    registry = dr.async_get(hass)
    candidates = [
        device
        for device in registry.devices.values()
        if device.disabled_by is None
        and (area_id is None or device.area_id == area_id)
        and _loaded_supported_domains(hass, device)
    ]
    candidates.sort(key=lambda item: (_device_name(item).casefold(), item.id))
    if len(candidates) > _MAX_CANDIDATE_DEVICES:
        raise DirectTriggerCatalogError("Too many direct-input device candidates")
    if not candidates:
        raw_by_device: Mapping[str, list[dict[str, Any]]] = {}
    else:
        try:
            raw_by_device = await async_get_device_automations(
                hass,
                DeviceAutomationType.TRIGGER,
                [device.id for device in candidates],
            )
        except Exception as err:
            raise DirectTriggerCatalogError(
                "Direct-input devices are unavailable"
            ) from err

    rows: list[dict[str, object]] = []
    for device in candidates:
        allowed = [
            trigger
            for raw in raw_by_device.get(device.id, [])
            if (trigger := _base_allowed_trigger(raw, device_id=device.id)) is not None
        ]
        if not allowed:
            continue
        domains = sorted({str(item["domain"]) for item in allowed})
        family = (
            "lutron_caseta_button"
            if domains == ["lutron_caseta"]
            else "zwave_js_scene"
            if domains == ["zwave_js"]
            else "direct_button_or_scene"
        )
        rows.append(
            {
                "device_id": device.id,
                "name": _device_name(device),
                "area_id": device.area_id,
                "family": family,
                "input_count": len(allowed),
            }
        )
        if len(rows) == limit:
            break
    return {
        "schema_version": 1,
        "area_id": area_id,
        "devices": rows,
        "safety": {
            "direct_inputs_only": True,
            "physical_state_provenance": False,
            "actions": False,
            "services": False,
        },
    }

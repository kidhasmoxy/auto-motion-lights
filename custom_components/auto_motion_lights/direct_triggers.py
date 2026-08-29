"""Conservative structural gate for live direct-trigger configurations."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Final

SUPPORTED_DIRECT_TRIGGER_PLATFORMS: Final = frozenset({"device", "event"})
_ACTION_KEYS: Final = frozenset(
    {
        "action",
        "choose",
        "condition",
        "else",
        "if",
        "parallel",
        "repeat",
        "sequence",
        "service",
        "then",
        "wait_for_trigger",
    }
)
_TEMPLATE_MARKERS: Final = ("{{", "{%", "{#")
_MAX_TRIGGER_BYTES: Final = 8192
_MAX_EVENT_TYPES: Final = 8
_FORBIDDEN_EVENT_TYPES: Final = frozenset(
    {"call_service", "state_changed", "state_reported"}
)


class DirectTriggerConfigError(ValueError):
    """A configured direct trigger is outside the supported safe subset."""


def validate_direct_trigger_config(value: object) -> dict[str, Any]:
    """Return a JSON copy of one static event/device trigger or raise."""

    if not isinstance(value, Mapping):
        raise DirectTriggerConfigError("direct trigger must be an object")
    if ("trigger" in value) == ("platform" in value):
        raise DirectTriggerConfigError(
            "direct trigger requires exactly one of trigger or platform"
        )
    if _contains_action_shape(value):
        raise DirectTriggerConfigError("action-shaped trigger configuration rejected")
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as err:
        raise DirectTriggerConfigError("direct trigger must be JSON-safe") from err
    if len(encoded.encode()) > _MAX_TRIGGER_BYTES:
        raise DirectTriggerConfigError("direct trigger exceeds the size limit")
    if _contains_template(value):
        raise DirectTriggerConfigError("templated direct triggers are unsupported")

    trigger = json.loads(encoded)
    if "trigger" in trigger:
        trigger["platform"] = trigger.pop("trigger")
    platform = trigger.get("platform")
    if platform not in SUPPORTED_DIRECT_TRIGGER_PLATFORMS:
        raise DirectTriggerConfigError(
            "only static event and device triggers are supported live"
        )
    if "enabled" in trigger and not isinstance(trigger["enabled"], bool):
        raise DirectTriggerConfigError("enabled must be a static boolean")
    if platform == "event":
        _validate_event_trigger(trigger)
    else:
        _validate_device_trigger(trigger)
    return trigger


def _contains_template(value: object) -> bool:
    if isinstance(value, str):
        return any(marker in value for marker in _TEMPLATE_MARKERS)
    if isinstance(value, Mapping):
        return any(
            _contains_template(key) or _contains_template(item)
            for key, item in value.items()
        )
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return any(_contains_template(item) for item in value)
    return False


def _contains_action_shape(value: object) -> bool:
    if not isinstance(value, Mapping):
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return any(_contains_action_shape(item) for item in value)
        return False
    for key, item in value.items():
        if key in _ACTION_KEYS:
            return True
        if key == "event_data":
            continue
        if _contains_action_shape(item):
            return True
    return False


def _validate_event_trigger(trigger: dict[str, Any]) -> None:
    allowed = {"platform", "event_type", "event_data", "id", "alias", "enabled"}
    if set(trigger) - allowed:
        raise DirectTriggerConfigError("unsupported event-trigger option")
    event_types = trigger.get("event_type")
    if isinstance(event_types, str):
        event_types = [event_types]
    if (
        not isinstance(event_types, list)
        or not 1 <= len(event_types) <= _MAX_EVENT_TYPES
        or not all(isinstance(item, str) and item.strip() for item in event_types)
        or len(event_types) != len(set(event_types))
        or any(item in _FORBIDDEN_EVENT_TYPES for item in event_types)
    ):
        raise DirectTriggerConfigError("event_type must be a safe static event name")
    event_data = trigger.get("event_data", {})
    if not isinstance(event_data, dict):
        raise DirectTriggerConfigError("event_data must be an object")


def _validate_device_trigger(trigger: dict[str, Any]) -> None:
    for key in ("domain", "device_id", "type"):
        if not isinstance(trigger.get(key), str) or not trigger[key].strip():
            raise DirectTriggerConfigError(f"device trigger requires a nonempty {key}")
    for key in ("entity_id", "subtype"):
        if key in trigger and (
            not isinstance(trigger[key], str) or not trigger[key].strip()
        ):
            raise DirectTriggerConfigError(f"device trigger {key} must be text")

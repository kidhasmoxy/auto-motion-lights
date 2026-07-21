"""Safe, pure import helpers for Hubitat lighting-app exports.

Hubitat's Export/Import/Clone file is JSON, but app ``state`` is private
implementation data rather than a stable public API.  This module therefore
maps only fields whose semantics are known and reports every other field.  It
never evaluates source text and it never invents Home Assistant entity IDs.
"""

from __future__ import annotations

import html
import json
import math
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from typing import Any, Final, Literal

from .const import (
    ACTIVATOR_TYPE_BULB,
    ACTIVATOR_TYPE_DIMMER,
    ACTIVATOR_TYPE_FULL,
    ACTIVATOR_TYPE_SHADE,
    ACTIVATOR_TYPE_SWITCH,
    PROFILE_TRANSITION_SOURCE,
)
from .model import DEFAULT_CONFIG, normalize_config

MAX_EXPORT_BYTES: Final = 4 * 1024 * 1024
MAX_JSON_DEPTH: Final = 64
MAX_JSON_NODES: Final = 100_000
MAX_REVIEW_AUDIT_WARNINGS: Final = 20
MAX_REVIEW_AUDIT_GROUPS: Final = 12
MAX_REVIEW_AUDIT_FIELDS_PER_GROUP: Final = 20
MAX_REVIEW_AUDIT_TEXT: Final = 300
REDACTED: Final = "<redacted>"

_ENTITY_ID = re.compile(r"^[a-z][a-z0-9_]*\.[a-z0-9_]+$")
_SENSITIVE_KEY = re.compile(
    r"(?:access.?token|refresh.?token|token|secret|passw(?:or)?d|authorization|"
    r"credential|api.?key|private.?key|cookie|session|referrer)",
    re.IGNORECASE,
)
_SENSITIVE_TEXT = re.compile(
    r"(?i)(?P<key>access_token|refresh_token|token|api[_-]?key|password)="
    r"(?P<value>[^&\s]+)"
)
_BEARER = re.compile(r"(?i)\bbearer\s+[a-z0-9._~+/=-]+")
_HTML_TAG = re.compile(r"<[^>]*>")


class HubitatImportError(ValueError):
    """A safe-to-display validation error for an import payload."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ImportWarning:
    """One source field that needs review or could not be represented."""

    code: str
    path: str
    message: str


@dataclass(frozen=True, slots=True)
class HubitatSetting:
    """One normalized Hubitat app setting."""

    name: str
    type: str | None
    value: Any
    multiple: bool = False
    device_list: Any = None


@dataclass(frozen=True, slots=True)
class HubitatAppData:
    """The normalized data for one exported child app."""

    state: Mapping[str, Any]
    app_settings: Mapping[str, HubitatSetting]
    subscriptions: tuple[Mapping[str, Any], ...]
    extras: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class HubitatExport:
    """A validated and redacted Hubitat Export/Import/Clone document."""

    device_replacements: Mapping[str, Any]
    app_replacements: Mapping[str, Any]
    apps: Mapping[str, HubitatAppData]
    extras: Mapping[str, Any]


@dataclass(slots=True)
class ImportResult:
    """A candidate Room Lighting config and a complete review report."""

    config: dict[str, Any]
    warnings: tuple[ImportWarning, ...]
    unmapped: dict[str, Any]
    source_kind: Literal[
        "room_lighting",
        "motion_lighting",
        "mode_lighting",
        "group_2_1",
        "scene_1_2",
        "scene_transition",
    ]
    source_app_id: str | None = None

    @property
    def requires_attention(self) -> bool:
        """Return whether a human must resolve any import warning."""
        return bool(self.warnings)

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable diagnostic representation."""
        return {
            "config": deepcopy(self.config),
            "warnings": [asdict(item) for item in self.warnings],
            "unmapped": deepcopy(self.unmapped),
            "source_kind": self.source_kind,
            "source_app_id": self.source_app_id,
        }


@dataclass(frozen=True, slots=True)
class LegacyMotionLightingInput:
    """Explicit, product-neutral representation of a Motion Lighting app.

    Device values may already be Home Assistant entity IDs.  Numeric Hubitat
    IDs require ``device_entity_map`` when :func:`map_legacy_motion_lighting`
    is called.
    """

    name: str
    controlled_devices: tuple[str, ...]
    motion_sensors: tuple[str, ...]
    inactivity_seconds: float = 60.0
    mode_entity: str | None = None
    mode_values: tuple[str, ...] = ()
    mode_targets: Mapping[str, Mapping[str, Mapping[str, Any]]] = field(
        default_factory=dict
    )
    mode_off_targets: Mapping[str, Mapping[str, Mapping[str, Any]]] = field(
        default_factory=dict
    )
    mode_activate_devices: Mapping[str, Mapping[str, bool]] = field(
        default_factory=dict
    )
    mode_turn_off_devices: Mapping[str, Mapping[str, bool]] = field(
        default_factory=dict
    )
    mode_force_devices: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    mode_motion_stay_seconds: Mapping[str, float] = field(default_factory=dict)
    mode_contact_stay_seconds: Mapping[str, float] = field(default_factory=dict)
    adjust_on_mode_change: bool = False
    activation_contact_sensors: tuple[str, ...] = ()
    contact_closed_turn_off_sensors: tuple[str, ...] = ()
    contact_stay_seconds: float = 60.0
    illuminance_sensors: tuple[str, ...] = ()
    illuminance_below: float | None = None
    turn_off_illuminance_sensors: tuple[str, ...] = ()
    illuminance_above: float | None = None
    additional_motion_off_blockers: tuple[str, ...] = ()
    activation_switches: tuple[str, ...] = ()
    turn_off_switches: tuple[str, ...] = ()
    activation_delay_seconds: float = 0.0
    off_delay_seconds: float = 0.0
    activate_even_if_partial: bool = False
    turn_off_even_if_partial: bool = False
    manual_level_override: bool = False
    manual_level_physical_only: bool = False
    manual_off_lockout: bool = False
    manual_off_reset_on_mode_change: bool = False
    do_not_activate: bool = False
    do_not_turn_off: bool = False
    activation_blocked_modes: tuple[str, ...] = ()
    off_blocked_modes: tuple[str, ...] = ()
    default_targets: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    activate_devices: Mapping[str, bool] = field(default_factory=dict)
    turn_off_devices: Mapping[str, bool] = field(default_factory=dict)
    force_devices: tuple[str, ...] = ()
    unsupported_settings: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LegacyModeLightingInput:
    """Explicit representation of a Mode Lighting app."""

    name: str
    controlled_devices: tuple[str, ...]
    mode_targets: Mapping[str, Mapping[str, Mapping[str, Any]]]
    mode_entity: str | None = None
    default_targets: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    mode_off_targets: Mapping[str, Mapping[str, Mapping[str, Any]]] = field(
        default_factory=dict
    )
    adjust_on_mode_change: bool = True
    activator_name: str | None = None
    unsupported_settings: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LegacyGroup21Input:
    """Explicit representation of a legacy Group-2.1 app."""

    name: str
    controlled_devices: tuple[str, ...]
    activator_name: str | None = None
    default_targets: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    unsupported_settings: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LegacyScene12Input:
    """Explicit representation of a legacy Scene-1.2 app."""

    name: str
    controlled_devices: tuple[str, ...]
    captured_targets: Mapping[str, Mapping[str, Any]]
    activator_name: str | None = None
    unsupported_settings: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LegacySceneTransitionInput:
    """Explicit representation of a legacy Scene Transition app."""

    name: str
    controlled_devices: tuple[str, ...]
    from_targets: Mapping[str, Mapping[str, Any]]
    to_targets: Mapping[str, Mapping[str, Any]]
    duration: float | None = None
    interval: float | None = None
    stop_device: str | None = None
    activator_name: str | None = None
    unsupported_settings: Mapping[str, Any] = field(default_factory=dict)


def _loads_json_text(text: str) -> Any:
    """Load ordinary, nested, or whole-document-escaped JSON without eval."""
    candidate: Any = text.lstrip("\ufeff").strip()
    if not candidate:
        raise HubitatImportError("empty_payload", "The Hubitat export is empty")

    last_error: json.JSONDecodeError | None = None
    for _attempt in range(4):
        if not isinstance(candidate, str):
            return candidate
        try:
            decoded = json.loads(candidate)
        except json.JSONDecodeError as err:
            last_error = err
            # Some Hubitat pages expose the file body as one escaped string,
            # e.g. {\"appData\":...}, without the surrounding JSON quotes.
            # Asking the JSON decoder to unwrap that string is deterministic
            # and does not interpret code or Python escape syntax.
            if candidate.startswith((r"{\"", r"[\"")):
                # Remove exactly the document-level quote escaping.  Existing
                # JSON string escapes have two backslashes at this layer and
                # therefore retain one (``[\\\"1\\\"]`` -> ``[\"1\"]``).
                candidate = candidate.replace(r"\"", '"')
                continue
            # Platform 2.5.0 Export/Import/Clone can emit nested enum arrays
            # with every quote escaped twice (``[\\"Day\\"]``). That is not
            # valid JSON. Repair exactly one escape layer only after the
            # ordinary decoder rejected the document, then validate normally.
            if r'\\"' in candidate:
                candidate = candidate.replace(r'\\"', r"\"")
                continue
            break
        if isinstance(decoded, str) and decoded.lstrip().startswith(("{", "[")):
            candidate = decoded.strip()
            continue
        return decoded
    detail = (
        f" at line {last_error.lineno}, column {last_error.colno}" if last_error else ""
    )
    raise HubitatImportError(
        "invalid_json", f"The Hubitat export is not valid JSON{detail}"
    ) from last_error


def _validate_json_tree(value: Any) -> None:
    """Reject non-JSON values and resource-exhaustion-shaped documents."""
    nodes = 0
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if nodes > MAX_JSON_NODES:
            raise HubitatImportError(
                "payload_too_complex", "The Hubitat export has too many values"
            )
        if depth > MAX_JSON_DEPTH:
            raise HubitatImportError(
                "payload_too_deep", "The Hubitat export is nested too deeply"
            )
        if isinstance(current, float) and not math.isfinite(current):
            raise HubitatImportError(
                "invalid_number", "The Hubitat export contains a non-finite number"
            )
        if current is None or isinstance(current, (bool, int, float, str)):
            continue
        if isinstance(current, Mapping):
            for key, child in current.items():
                if not isinstance(key, str):
                    raise HubitatImportError(
                        "invalid_key", "Every Hubitat export object key must be text"
                    )
                stack.append((child, depth + 1))
            continue
        if isinstance(current, list):
            stack.extend((child, depth + 1) for child in current)
            continue
        raise HubitatImportError(
            "invalid_value", "The supplied object contains a non-JSON value"
        )


def _redact_text(value: str) -> str:
    value = _SENSITIVE_TEXT.sub(lambda match: f"{match.group('key')}={REDACTED}", value)
    return _BEARER.sub(f"Bearer {REDACTED}", value)


def _redact_tree(value: Any, *, parent_key: str = "") -> Any:
    """Return a deep redacted copy suitable for diagnostics."""
    if parent_key and _SENSITIVE_KEY.search(parent_key):
        return REDACTED
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, Mapping):
        return {
            str(key): _redact_tree(child, parent_key=str(key))
            for key, child in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_tree(child) for child in value]
    return value


def _bounded_review_text(value: Any) -> str:
    """Return one redacted review label without allowing unbounded metadata."""
    text = _redact_text(str(value))
    if len(text) <= MAX_REVIEW_AUDIT_TEXT:
        return text
    return f"{text[: MAX_REVIEW_AUDIT_TEXT - 3]}..."


def build_import_review_audit(result: ImportResult) -> dict[str, Any]:
    """Build a bounded, JSON-safe summary of an import review.

    The full redacted import report is intentionally transient.  This summary
    retains warning context and unmapped field names/counts without copying any
    unmapped values, subscriptions, replacement rows, or other source payloads
    into the config entry.
    """
    warning_rows = [
        {
            "code": _bounded_review_text(warning.code),
            "path": _bounded_review_text(warning.path),
            "message": _bounded_review_text(warning.message),
        }
        for warning in result.warnings[:MAX_REVIEW_AUDIT_WARNINGS]
    ]

    group_rows: list[dict[str, Any]] = []
    total_items = 0
    for raw_group, value in sorted(
        result.unmapped.items(), key=lambda item: str(item[0])
    ):
        field_names: list[str] = []
        field_names_omitted = 0
        if isinstance(value, Mapping):
            count = len(value)
            all_names = sorted(_bounded_review_text(name) for name in value)
            field_names = all_names[:MAX_REVIEW_AUDIT_FIELDS_PER_GROUP]
            field_names_omitted = max(0, len(all_names) - len(field_names))
            kind = "fields"
        elif isinstance(value, Sequence) and not isinstance(
            value, (str, bytes, bytearray)
        ):
            count = len(value)
            kind = "rows"
        elif value is None or value == "":
            count = 0
            kind = "value"
        else:
            count = 1
            kind = "value"
        total_items += count
        if count == 0:
            continue
        group_rows.append(
            {
                "group": _bounded_review_text(raw_group),
                "kind": kind,
                "count": count,
                "field_names": field_names,
                "field_names_omitted": field_names_omitted,
            }
        )

    visible_groups = group_rows[:MAX_REVIEW_AUDIT_GROUPS]
    return {
        "version": 1,
        "warning_count": len(result.warnings),
        "warnings": warning_rows,
        "warnings_omitted": max(0, len(result.warnings) - len(warning_rows)),
        "unmapped_item_count": total_items,
        "unmapped_groups": visible_groups,
        "unmapped_groups_omitted": max(0, len(group_rows) - len(visible_groups)),
    }


def _decode_setting_value(value: Any, setting_type: str | None) -> Any:
    """Decode Hubitat's typed string values without guessing enum semantics."""
    if not isinstance(value, str):
        return deepcopy(value)
    stripped = value.strip()
    lowered_type = (setting_type or "").casefold()
    if lowered_type == "bool":
        if stripped.casefold() == "true":
            return True
        if stripped.casefold() == "false":
            return False
    if lowered_type in {"number", "decimal"} and stripped:
        try:
            number = float(stripped)
        except ValueError:
            pass
        else:
            if math.isfinite(number):
                return int(number) if number.is_integer() else number
    if stripped.startswith(("[", "{")):
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:
            pass
        else:
            _validate_json_tree(decoded)
            return decoded
    return value


def _parse_settings(raw: Any, path: str) -> dict[str, HubitatSetting]:
    """Normalize both list and name-keyed Hubitat setting encodings."""
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        rows: Sequence[Any] = [
            {
                **(dict(row) if isinstance(row, Mapping) else {"value": row}),
                "name": str(name),
            }
            for name, row in raw.items()
        ]
    elif isinstance(raw, list):
        rows = raw
    else:
        raise HubitatImportError(
            "invalid_app_settings", f"{path} must be a list or object"
        )

    result: dict[str, HubitatSetting] = {}
    for index, row in enumerate(rows):
        row_path = f"{path}[{index}]"
        if not isinstance(row, Mapping) or not isinstance(row.get("name"), str):
            raise HubitatImportError(
                "invalid_app_setting", f"{row_path} must have a text name"
            )
        name = row["name"]
        if name in result:
            raise HubitatImportError(
                "duplicate_app_setting", f"{path} contains duplicate setting {name!r}"
            )
        setting_type = str(row["type"]) if row.get("type") is not None else None
        value = _decode_setting_value(row.get("value"), setting_type)
        if _SENSITIVE_KEY.search(name):
            value = REDACTED
        else:
            value = _redact_tree(value)
        result[name] = HubitatSetting(
            name=name,
            type=setting_type,
            value=value,
            multiple=_as_bool(row.get("multiple", False)) is True,
            device_list=_redact_tree(row.get("deviceList")),
        )
    return result


def parse_hubitat_export(
    payload: str | bytes | bytearray | Mapping[str, Any],
) -> HubitatExport:
    """Validate and redact a Hubitat Export/Import/Clone JSON document.

    The function accepts a decoded mapping for callers that already used a JSON
    transport.  Arbitrary objects, non-text keys, excessive nesting, and large
    text payloads are rejected before normalization.
    """
    if isinstance(payload, (bytes, bytearray)):
        if len(payload) > MAX_EXPORT_BYTES:
            raise HubitatImportError("payload_too_large", "The export exceeds 4 MiB")
        try:
            raw: Any = _loads_json_text(bytes(payload).decode("utf-8-sig"))
        except UnicodeDecodeError as err:
            raise HubitatImportError(
                "invalid_encoding", "The Hubitat export must use UTF-8"
            ) from err
    elif isinstance(payload, str):
        if len(payload.encode("utf-8")) > MAX_EXPORT_BYTES:
            raise HubitatImportError("payload_too_large", "The export exceeds 4 MiB")
        raw = _loads_json_text(payload)
    elif isinstance(payload, Mapping):
        raw = deepcopy(dict(payload))
    else:
        raise HubitatImportError(
            "invalid_payload_type", "The export must be JSON text, bytes, or an object"
        )

    _validate_json_tree(raw)
    if not isinstance(raw, Mapping):
        raise HubitatImportError("invalid_root", "The export root must be an object")
    app_data = raw.get("appData")
    if not isinstance(app_data, Mapping) or not app_data:
        raise HubitatImportError(
            "missing_app_data", "The export does not contain any appData"
        )
    for key in ("deviceReplacements", "appReplacements"):
        if key in raw and not isinstance(raw[key], Mapping):
            raise HubitatImportError("invalid_replacements", f"{key} must be an object")

    apps: dict[str, HubitatAppData] = {}
    for raw_app_id, raw_app in app_data.items():
        app_id = str(raw_app_id)
        if not isinstance(raw_app, Mapping):
            raise HubitatImportError(
                "invalid_app_data", f"appData.{app_id} must be an object"
            )
        state = raw_app.get("state", {})
        if not isinstance(state, Mapping):
            raise HubitatImportError(
                "invalid_app_state", f"appData.{app_id}.state must be an object"
            )
        subscriptions = raw_app.get("subscriptions") or []
        if not isinstance(subscriptions, list) or any(
            not isinstance(item, Mapping) for item in subscriptions
        ):
            raise HubitatImportError(
                "invalid_subscriptions",
                f"appData.{app_id}.subscriptions must be a list of objects",
            )
        settings = _parse_settings(
            raw_app.get("appSettings", []), f"appData.{app_id}.appSettings"
        )
        apps[app_id] = HubitatAppData(
            state=_redact_tree(state),
            app_settings=settings,
            subscriptions=tuple(_redact_tree(item) for item in subscriptions),
            extras=_redact_tree(
                {
                    key: value
                    for key, value in raw_app.items()
                    if key not in {"state", "appSettings", "subscriptions"}
                }
            ),
        )

    return HubitatExport(
        device_replacements=_redact_tree(raw.get("deviceReplacements", {})),
        app_replacements=_redact_tree(raw.get("appReplacements", {})),
        apps=apps,
        extras=_redact_tree(
            {
                key: value
                for key, value in raw.items()
                if key not in {"deviceReplacements", "appReplacements", "appData"}
            }
        ),
    )


def _plain_label(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    label = html.unescape(_HTML_TAG.sub("", value)).strip()
    return label or None


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str):
        if value.strip().casefold() in {"true", "yes", "on", "1"}:
            return True
        if value.strip().casefold() in {"false", "no", "off", "0", ""}:
            return False
    return None


def _as_list(value: Any) -> list[Any]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("["):
            try:
                decoded = json.loads(stripped)
            except json.JSONDecodeError:
                return [value]
            return decoded if isinstance(decoded, list) else [decoded]
        return [value]
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return list(value)
    return [value]


def _setting_list(settings: Mapping[str, HubitatSetting], name: str) -> list[str]:
    setting = settings.get(name)
    if setting is None:
        return []
    return [
        str(item) for item in _as_list(setting.value) if item is not None and item != ""
    ]


def _warning(warnings: list[ImportWarning], code: str, path: str, message: str) -> None:
    warnings.append(ImportWarning(code=code, path=path, message=message))


def infer_activator_type(
    entity_targets: Mapping[str, Mapping[str, Any]],
) -> str | None:
    """Infer an Activator driver only from explicit mapped domains and targets."""
    if not entity_targets:
        return None
    domains = {entity_id.partition(".")[0] for entity_id in entity_targets}
    if not domains <= {
        "light",
        "switch",
        "input_boolean",
        "fan",
        "cover",
        "button",
        "input_button",
    }:
        return None
    # Hubitat added PushableButton to every Room Lights Activator driver. A
    # controlled stateless button therefore does not select the driver's
    # stateful capability family and can be ignored for type inference.
    domains -= {"button", "input_button"}
    if not domains:
        return None
    families: set[str] = set()
    if domains & {"switch", "input_boolean"}:
        families.add(ACTIVATOR_TYPE_SWITCH)
    if "cover" in domains:
        families.add(ACTIVATOR_TYPE_SHADE)
    if "fan" in domains:
        families.add(ACTIVATOR_TYPE_DIMMER)
    if "light" in domains:
        light_targets = [
            target
            for entity_id, target in entity_targets.items()
            if entity_id.startswith("light.")
        ]
        if any(
            set(target)
            & {
                "color_temp_kelvin",
                "rgb_color",
                "hs_color",
                "xy_color",
                "effect",
            }
            for target in light_targets
        ):
            families.add(ACTIVATOR_TYPE_BULB)
        elif any("brightness_pct" in target for target in light_targets):
            families.add(ACTIVATOR_TYPE_DIMMER)
        elif len(domains) > 1:
            # The light subtype is opaque, but mixed domains still prove that
            # one single-capability Activator driver cannot represent the set.
            families.add(ACTIVATOR_TYPE_BULB)
        else:
            return None
    if len(families) > 1:
        return ACTIVATOR_TYPE_FULL
    return next(iter(families), None)


def _activator_inference_targets(
    *target_tables: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Combine every endpoint/profile attribute used to infer capabilities."""
    combined: dict[str, dict[str, Any]] = {}
    for table in target_tables:
        for entity_id, target in table.items():
            combined.setdefault(str(entity_id), {}).update(dict(target))
    return combined


def _apply_activator_type_inference(
    config: dict[str, Any],
    entity_targets: Mapping[str, Mapping[str, Any]],
    warnings: list[ImportWarning],
) -> None:
    """Apply a proven type or retain the legacy bulb default with a warning."""
    if not config["behavior"].get("create_activator", False):
        return
    inferred = infer_activator_type(entity_targets)
    if inferred is not None:
        config["behavior"]["activator_type"] = inferred
        return
    _warning(
        warnings,
        "activator_type_requires_review",
        "behavior.activator_type",
        "Activator capabilities were opaque; the legacy bulb default was retained",
    )


def _resolve_entities(
    source_ids: Sequence[str],
    device_entity_map: Mapping[str, str],
    warnings: list[ImportWarning],
    path: str,
) -> tuple[list[str], dict[str, str]]:
    entities: list[str] = []
    resolved: dict[str, str] = {}
    for source in dict.fromkeys(str(item) for item in source_ids):
        entity_id = device_entity_map.get(source)
        if entity_id is None and _ENTITY_ID.fullmatch(source):
            entity_id = source
        if entity_id is None:
            _warning(
                warnings,
                "device_mapping_required",
                f"{path}.{source}",
                f"Hubitat device {source!r} needs a Home Assistant entity mapping",
            )
            continue
        if not isinstance(entity_id, str) or not _ENTITY_ID.fullmatch(entity_id):
            _warning(
                warnings,
                "invalid_entity_mapping",
                f"{path}.{source}",
                f"The mapping for Hubitat device {source!r} is not a valid entity ID",
            )
            continue
        if entity_id in entities:
            _warning(
                warnings,
                "duplicate_entity_mapping",
                f"{path}.{source}",
                f"More than one Hubitat device maps to {entity_id}",
            )
        else:
            entities.append(entity_id)
        resolved[source] = entity_id
    return entities, resolved


def _capture_rows(value: Any) -> dict[str, Mapping[str, Any]]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    if isinstance(value, Mapping):
        return {
            str(device_id): row
            for device_id, row in value.items()
            if isinstance(row, Mapping)
        }
    if isinstance(value, list):
        rows: dict[str, Mapping[str, Any]] = {}
        for row in value:
            if not isinstance(row, Mapping):
                continue
            device_id = row.get("deviceId", row.get("device_id", row.get("id")))
            if device_id is not None:
                rows[str(device_id)] = row
        return rows
    return {}


def _first(row: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = row.get(key)
        if value is not None and value != "":
            return value
    return None


def _control_as(value: Any) -> str:
    lowered = str(value or "").casefold()
    if "rgb" in lowered or ("color" in lowered and "temp" not in lowered):
        return "rgb"
    if "temperature" in lowered or lowered in {"ct", "color_temp"}:
        return "color_temp"
    if "dimmer" in lowered or "level" in lowered:
        return "dimmer"
    if "switch" in lowered:
        return "switch"
    if "blind" in lowered:
        return "blind"
    if "shade" in lowered or "cover" in lowered:
        return "shade"
    return "auto"


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _rgb(value: Any) -> list[int] | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("["):
            try:
                value = json.loads(stripped)
            except json.JSONDecodeError:
                return None
        elif re.fullmatch(r"#[0-9a-fA-F]{6}", stripped):
            return [int(stripped[index : index + 2], 16) for index in (1, 3, 5)]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        parts = list(value)
        if len(parts) == 3 and all(_number(part) is not None for part in parts):
            return [max(0, min(255, round(float(part)))) for part in parts]
    if isinstance(value, Mapping):
        parts = [value.get(key) for key in ("red", "green", "blue")]
        if all(_number(part) is not None for part in parts):
            return [max(0, min(255, round(float(part)))) for part in parts]
    return None


def _target_from_row(
    row: Mapping[str, Any], warnings: list[ImportWarning], path: str
) -> tuple[dict[str, Any], str]:
    control_as = _control_as(
        _first(row, "type", "devType", "deviceType", "controlAs", "control_as")
    )
    state = str(_first(row, "switchState", "switch", "state") or "on").casefold()
    target: dict[str, Any] = {"state": "off" if state == "off" else "on"}

    level = _number(_first(row, "level", "dimmerValue", "brightness", "brightness_pct"))
    if level is not None and target["state"] == "on" and control_as != "switch":
        target["brightness_pct"] = max(0.0, min(100.0, level))

    color_temp = _number(
        _first(
            row,
            "colorTemperature",
            "colorTemp",
            "color_temp",
            "color_temp_kelvin",
            "ct",
        )
    )
    rgb = _rgb(_first(row, "rgb", "rgbColor", "rgb_color", "color"))
    if control_as == "rgb" and rgb is not None:
        target["rgb_color"] = rgb
    elif control_as == "color_temp" and color_temp is not None:
        target["color_temp_kelvin"] = round(color_temp)
    elif rgb is not None:
        target["rgb_color"] = rgb
    elif color_temp is not None:
        target["color_temp_kelvin"] = round(color_temp)

    position = _number(_first(row, "position", "shadePosition", "coverPosition"))
    tilt = _number(_first(row, "tilt", "tiltPosition", "tilt_position"))
    if position is not None:
        target = {
            "state": "position",
            "position": max(0, min(100, round(position))),
        }
        if tilt is not None:
            target["tilt_position"] = max(0, min(100, round(tilt)))
    elif tilt is not None:
        target = {
            "state": "tilt",
            "tilt_position": max(0, min(100, round(tilt))),
        }

    hue = _first(row, "hue")
    saturation = _first(row, "saturation")
    if (hue is not None and hue != "") or (saturation is not None and saturation != ""):
        _warning(
            warnings,
            "unmapped_color_encoding",
            path,
            "Hubitat hue/saturation is retained for review; RGB is mapped only "
            "when explicit",
        )
    return target, control_as


def _capture_table_config(
    rows: Mapping[str, Mapping[str, Any]],
    resolved: Mapping[str, str],
    warnings: list[ImportWarning],
    path: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    device_settings: dict[str, dict[str, Any]] = {}
    targets: dict[str, dict[str, Any]] = {}
    for source_id, row in rows.items():
        entity_id = resolved.get(source_id)
        if entity_id is None:
            continue
        target, control_as = _target_from_row(row, warnings, f"{path}.{source_id}")
        act = _as_bool(_first(row, "act", "activate", "activated"))
        off = _as_bool(_first(row, "off", "turnOff", "turn_off"))
        force = _as_bool(_first(row, "force", "forceAll"))
        device_settings[entity_id] = {
            "activate": True if act is None else act,
            "turn_off": True if off is None else off,
            "force": False if force is None else force,
            "control_as": control_as,
            "target": target,
        }
        targets[entity_id] = deepcopy(target)
    return device_settings, targets


def _profile_settings_from_capture(
    device_settings: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Retain the per-table control columns without duplicating target values."""
    return {
        entity_id: {
            key: deepcopy(row[key])
            for key in ("activate", "turn_off", "force", "control_as")
            if key in row
        }
        for entity_id, row in device_settings.items()
    }


def _slug(value: str, used: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_") or "profile"
    candidate = base
    suffix = 2
    while candidate in used or candidate in {"default", PROFILE_TRANSITION_SOURCE}:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _selected_app(
    export: HubitatExport, app_id: str | None
) -> tuple[str, HubitatAppData]:
    if app_id is not None:
        key = str(app_id)
        if key not in export.apps:
            raise HubitatImportError(
                "unknown_app", f"The export has no appData for {key}"
            )
        return key, export.apps[key]
    if len(export.apps) == 1:
        return next(iter(export.apps.items()))

    room_candidates: list[str] = []
    for key, replacement in export.app_replacements.items():
        if key not in export.apps or not isinstance(replacement, Mapping):
            continue
        app_type = " ".join(
            str(replacement.get(name, ""))
            for name in ("appTypeName", "appName", "appLabel")
        ).casefold()
        if "room light" in app_type:
            room_candidates.append(str(key))
    if len(room_candidates) == 1:
        key = room_candidates[0]
        return key, export.apps[key]
    raise HubitatImportError(
        "ambiguous_app", "The export contains multiple apps; select an app_id"
    )


def detect_hubitat_app_kind(
    export: HubitatExport, app_id: str
) -> (
    Literal[
        "room_lighting",
        "motion_lighting",
        "mode_lighting",
        "group_2_1",
        "scene_1_2",
        "scene_transition",
    ]
    | None
):
    """Recognize only documented Hubitat lighting-app child types."""
    key = str(app_id)
    if key not in export.apps:
        return None
    replacement = export.app_replacements.get(key, {})
    if not isinstance(replacement, Mapping):
        return None
    identity = " ".join(
        str(replacement.get(name, ""))
        for name in (
            "appTypeName",
            "appTypeNamespace",
            "appName",
            "parentAppTypeName",
            "parentAppName",
        )
    ).casefold()
    if "scene transition" in identity:
        return "scene_transition"
    if "scene-1.2" in identity or "scene 1.2" in identity:
        return "scene_1_2"
    if "group-2.1" in identity or "group 2.1" in identity:
        return "group_2_1"
    if "motion lighting" in identity:
        return "motion_lighting"
    if "mode lighting" in identity:
        return "mode_lighting"
    if "room lights" in identity or "room lighting" in identity:
        return "room_lighting"
    return None


def normalize_room_lighting_export(
    payload: str | bytes | bytearray | Mapping[str, Any] | HubitatExport,
    *,
    app_id: str | None = None,
    device_entity_map: Mapping[str, str] | None = None,
    room_area_map: Mapping[str, str] | None = None,
    mode_entity: str | None = None,
) -> ImportResult:
    """Build a conservative Room Lighting config from a Hubitat export.

    ``device_entity_map`` is deliberately explicit.  Hubitat numeric IDs and
    labels are not stable Home Assistant entity IDs, so unresolved devices are
    omitted and reported rather than guessed.
    """
    export = (
        payload if isinstance(payload, HubitatExport) else parse_hubitat_export(payload)
    )
    source_app_id, app = _selected_app(export, app_id)
    settings = app.app_settings
    warnings: list[ImportWarning] = []
    mapped_settings: set[str] = set()
    mapped_state: set[str] = set()
    config = deepcopy(DEFAULT_CONFIG)
    config["import_metadata"] = {
        "source": "hubitat",
        "source_app_id": source_app_id,
        "source_kind": "room_lighting",
        "initially_paused": True,
        "device_entity_map": deepcopy(dict(device_entity_map or {})),
    }
    if mode_entity is not None:
        config["import_metadata"]["mode_entity"] = mode_entity

    day_group_keys = [
        str(key)
        for key in app.state
        if "daygroup" in str(key).casefold()
        or ("day" in str(key).casefold() and "period" in str(key).casefold())
    ]
    if day_group_keys:
        config["import_metadata"]["day_groups"] = {
            key: deepcopy(app.state[key]) for key in day_group_keys
        }
        mapped_state.update(day_group_keys)
        _warning(
            warnings,
            "day_groups_require_review",
            "state.dayGroups",
            "Day groups and period associations were retained as inactive metadata",
        )

    replacement = export.app_replacements.get(source_app_id, {})
    replacement_label = (
        replacement.get("appLabel") if isinstance(replacement, Mapping) else None
    )
    name_value = settings.get("origLabel")
    if name_value is not None:
        mapped_settings.add("origLabel")
    label = _plain_label(name_value.value if name_value else replacement_label)
    if label:
        config["name"] = label

    room_setting = settings.get("room")
    if room_setting is not None:
        mapped_settings.add("room")
        room_id = str(room_setting.value)
        config["import_metadata"]["source_room_id"] = room_id
        if room_area_map and room_id in room_area_map:
            config["area_id"] = room_area_map[room_id]
        else:
            _warning(
                warnings,
                "room_mapping_required",
                "appSettings.room",
                f"Hubitat room {room_id!r} needs a Home Assistant area mapping",
            )

    alexa_name = settings.get("alexaName")
    if alexa_name is not None:
        mapped_settings.add("alexaName")
    activator_name = _plain_label(alexa_name.value) if alexa_name else None
    if activator_name:
        config["behavior"]["create_activator"] = True
        config["behavior"]["activator_name"] = activator_name

    cap0 = _capture_rows(app.state.get("capDevs0"))
    cap_transition = _capture_rows(app.state.get("capDevsT"))
    if "capDevs0" in app.state:
        mapped_state.add("capDevs0")
        if not cap0 and app.state.get("capDevs0") not in ({}, [], None, ""):
            _warning(
                warnings,
                "unknown_capture_table",
                "state.capDevs0",
                "The Activation capture table shape is not recognized",
            )
    source_device_ids = _setting_list(settings, "roomDevsL")
    if "roomDevsL" in settings:
        mapped_settings.add("roomDevsL")
    source_device_ids.extend(cap0)
    source_device_ids.extend(cap_transition)
    source_device_ids = list(dict.fromkeys(source_device_ids))
    entities, resolved = _resolve_entities(
        source_device_ids,
        device_entity_map or {},
        warnings,
        "devices",
    )
    device_settings, default_targets = _capture_table_config(
        cap0, resolved, warnings, "state.capDevs0"
    )
    config["controlled_entities"] = entities
    config["device_settings"] = device_settings
    config["profiles"]["default"]["activation_targets"] = default_targets
    _apply_activator_type_inference(config, default_targets, warnings)

    off_lights = _setting_list(settings, "offLightsL")
    if "offLightsL" in settings:
        off_entities, _unused = _resolve_entities(
            off_lights, device_entity_map or {}, warnings, "appSettings.offLightsL"
        )
        config["behavior"]["all_off_entities"] = off_entities
        mapped_settings.add("offLightsL")

    prevent_motion_off = settings.get("preventMotionOff")
    if prevent_motion_off is not None:
        mapped_settings.add("preventMotionOff")
        value = _as_bool(prevent_motion_off.value)
        if value is None:
            _warning(
                warnings,
                "invalid_boolean",
                "appSettings.preventMotionOff",
                "The Motion Lighting override value is not a recognized boolean",
            )
        else:
            config["behavior"]["manual_level_override"] = value

    do_turn_off = settings.get("doTurnOff")
    if do_turn_off is not None:
        mapped_settings.add("doTurnOff")
        value = _as_bool(do_turn_off.value)
        if value is None:
            _warning(
                warnings,
                "invalid_boolean",
                "appSettings.doTurnOff",
                "The Turn Off enable value is not a recognized boolean",
            )
        else:
            config["turn_off"]["do_not_turn_off"] = not value

    on_means = [item.casefold() for item in _setting_list(settings, "onMeans")]
    if "onMeans" in settings:
        handled_on_means: set[str] = set()
        if any(
            "don't activate" in item or "do not activate" in item for item in on_means
        ):
            config["activation"]["do_not_activate"] = True
            handled_on_means.update(
                item
                for item in on_means
                if "don't activate" in item or "do not activate" in item
            )
        if cap_transition:
            handled_on_means.update(
                item for item in on_means if "create transition" in item
            )
        if len(handled_on_means) == len(set(on_means)):
            mapped_settings.add("onMeans")

    off_means = [item.casefold() for item in _setting_list(settings, "offMeans")]
    if "offMeans" in settings:
        handled_off_means = {
            item
            for item in off_means
            if "don't turn off" in item or "do not turn off" in item
        }
        if handled_off_means:
            config["turn_off"]["do_not_turn_off"] = True
        if len(handled_off_means) == len(set(off_means)):
            mapped_settings.add("offMeans")

    alter_turn_off = settings.get("alterTurnOff")
    if alter_turn_off is not None and isinstance(alter_turn_off.value, str):
        lowered = alter_turn_off.value.casefold()
        if "restore" in lowered:
            config["behavior"]["off_method"] = "restore"
            mapped_settings.add("alterTurnOff")
        elif "preset" in lowered:
            config["behavior"]["off_method"] = "preset"
            mapped_settings.add("alterTurnOff")

    mode_values = _setting_list(settings, "modes") or [
        str(item)
        for item in _as_list(app.state.get("modes"))
        if item is not None and item != ""
    ]
    if "modes" in settings:
        mapped_settings.add("modes")
    if "modes" in app.state:
        mapped_state.add("modes")
    mode_names = [str(item) for item in _as_list(app.state.get("modeNames"))]
    mode_ids = [str(item) for item in _as_list(app.state.get("modeIds"))]
    if "modeNames" in app.state:
        mapped_state.add("modeNames")
    if "modeIds" in app.state:
        mapped_state.add("modeIds")
    if mode_names and len(mode_names) == len(mode_ids):
        id_to_name = dict(zip(mode_ids, mode_names, strict=True))
        mode_values = [id_to_name.get(item, item) for item in mode_values]

    use_modes = _as_bool(settings["useModes"].value) if "useModes" in settings else None
    schedule = (
        str(settings["schedTypeL"].value).casefold() if "schedTypeL" in settings else ""
    )
    if "useModes" in settings:
        mapped_settings.add("useModes")
    uses_modes = use_modes is True or "mode" in schedule
    uses_periods = "period" in schedule or "time" in schedule
    if "schedTypeL" in settings and not uses_periods:
        mapped_settings.add("schedTypeL")

    if uses_modes:
        config["profile_strategy"] = "mode"
        config["mode_entity"] = mode_entity
        if mode_entity is None:
            _warning(
                warnings,
                "mode_entity_required",
                "mode_entity",
                "Per-mode settings need a Home Assistant select or input_select entity",
            )
        used_profiles = {"default"}
        for index, mode in enumerate(mode_values, start=1):
            profile_key = _slug(mode, used_profiles)
            table_candidates = []
            if index < len(mode_ids) + 1:
                table_candidates.append(f"capDevs{mode_ids[index - 1]}")
            table_candidates.append(f"capDevs{index}")
            table_name = next(
                (key for key in table_candidates if key in app.state), None
            )
            profile_targets: dict[str, dict[str, Any]] = {}
            if table_name is not None:
                mapped_state.add(table_name)
                _rows = _capture_rows(app.state[table_name])
                captured_settings, profile_targets = _capture_table_config(
                    _rows, resolved, warnings, f"state.{table_name}"
                )
                profile_settings = _profile_settings_from_capture(captured_settings)
            else:
                profile_settings = {}
                _warning(
                    warnings,
                    "missing_mode_capture",
                    f"mode_profiles.{mode}",
                    f"No unambiguous capture table was found for mode {mode!r}",
                )
            config["profiles"][profile_key] = {
                "name": mode,
                "activation_targets": profile_targets,
                "off_targets": {},
                "device_settings": profile_settings,
            }
            config["mode_profiles"][mode] = profile_key
    elif uses_periods:
        _warning(
            warnings,
            "period_schedule_requires_review",
            "appSettings.schedTypeL",
            "Hubitat time periods and day groups need explicit schedule review "
            "before enabling",
        )

    if "capDevsT" in app.state:
        mapped_state.add("capDevsT")
        if cap_transition:
            captured_settings, transition_source_targets = _capture_table_config(
                cap_transition, resolved, warnings, "state.capDevsT"
            )
            config["profiles"][PROFILE_TRANSITION_SOURCE] = {
                "name": "Hubitat transition source",
                "activation_targets": transition_source_targets,
                "off_targets": {},
                "device_settings": _profile_settings_from_capture(captured_settings),
            }
            config["scene_transition"].update(
                {
                    "enabled": False,
                    "from_profile": PROFILE_TRANSITION_SOURCE,
                    "to_profile": "active",
                }
            )
            _warning(
                warnings,
                "transition_requires_review",
                "state.capDevsT",
                "The captured source table T was imported for transition to the "
                "normal runtime Activation target; timing must be reviewed before "
                "enabling the transition",
            )
        elif app.state.get("capDevsT") not in ({}, [], None, ""):
            _warning(
                warnings,
                "unknown_capture_table",
                "state.capDevsT",
                "The transition capture table shape is not recognized",
            )

    config = normalize_config(config)
    unmapped_settings = {
        name: {
            "type": setting.type,
            "multiple": setting.multiple,
            "value": deepcopy(setting.value),
        }
        for name, setting in settings.items()
        if name not in mapped_settings
    }
    for name in unmapped_settings:
        code = "redacted_setting" if _SENSITIVE_KEY.search(name) else "unmapped_setting"
        _warning(
            warnings,
            code,
            f"appSettings.{name}",
            f"Hubitat setting {name!r} was retained but not mapped",
        )
    unmapped_state = {
        key: deepcopy(value)
        for key, value in app.state.items()
        if key not in mapped_state
    }
    for key in unmapped_state:
        _warning(
            warnings,
            "unmapped_state",
            f"state.{key}",
            f"Hubitat private state {key!r} was retained but not mapped",
        )
    unmapped = {
        "app_settings": unmapped_settings,
        "state": unmapped_state,
        "subscriptions": [deepcopy(item) for item in app.subscriptions],
        "app_extras": deepcopy(dict(app.extras)),
        "device_replacements": deepcopy(dict(export.device_replacements)),
        "app_replacements": deepcopy(dict(export.app_replacements)),
        "export_extras": deepcopy(dict(export.extras)),
    }
    return ImportResult(
        config=config,
        warnings=tuple(warnings),
        unmapped=unmapped,
        source_kind="room_lighting",
        source_app_id=source_app_id,
    )


_TARGET_FIELDS: Final = {
    "state",
    "brightness_pct",
    "color_temp_kelvin",
    "rgb_color",
    "hs_color",
    "xy_color",
    "effect",
    "percentage",
    "position",
    "tilt_position",
    "button_number",
}


def _safe_target(raw: Any, warnings: list[ImportWarning], path: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        _warning(
            warnings,
            "invalid_target",
            path,
            "A non-object target was replaced with a plain on target",
        )
        return {"state": "on"}
    target = {
        key: deepcopy(value) for key, value in raw.items() if key in _TARGET_FIELDS
    }
    unknown = sorted(str(key) for key in raw if key not in _TARGET_FIELDS)
    if unknown:
        _warning(
            warnings,
            "unmapped_target_fields",
            path,
            f"Unsupported target fields were omitted: {', '.join(unknown)}",
        )
    state = str(target.get("state", "on"))
    if state not in {
        "on",
        "off",
        "open",
        "closed",
        "position",
        "tilt",
        "press",
        "ignore",
    }:
        _warning(
            warnings,
            "invalid_target_state",
            path,
            f"Unsupported target state {state!r} was replaced with 'on'",
        )
        target["state"] = "on"
    else:
        target["state"] = state

    for key, minimum, maximum in (
        ("brightness_pct", 0.0, 100.0),
        ("percentage", 0.0, 100.0),
        ("position", 0.0, 100.0),
        ("tilt_position", 0.0, 100.0),
        ("color_temp_kelvin", 1.0, 100_000.0),
        ("button_number", 1.0, 10_000.0),
    ):
        if key not in target:
            continue
        number = _number(target[key])
        if number is None or not minimum <= number <= maximum:
            target.pop(key)
            _warning(
                warnings,
                "invalid_target_field",
                f"{path}.{key}",
                f"Invalid {key} was omitted",
            )
            continue
        if key in {
            "position",
            "tilt_position",
            "color_temp_kelvin",
            "button_number",
        }:
            target[key] = round(number)
        else:
            target[key] = number

    if "rgb_color" in target:
        rgb = _rgb(target["rgb_color"])
        if rgb is None:
            target.pop("rgb_color")
            _warning(
                warnings,
                "invalid_target_field",
                f"{path}.rgb_color",
                "Invalid rgb_color was omitted",
            )
        else:
            target["rgb_color"] = rgb
    for key, bounds in (
        ("hs_color", ((0.0, 360.0), (0.0, 100.0))),
        ("xy_color", ((0.0, 1.0), (0.0, 1.0))),
    ):
        if key not in target:
            continue
        value = target[key]
        parts = (
            list(value)
            if isinstance(value, Sequence)
            and not isinstance(value, (str, bytes, bytearray))
            else []
        )
        numbers = [_number(part) for part in parts]
        if (
            len(numbers) != 2
            or any(number is None for number in numbers)
            or any(
                not minimum <= float(number) <= maximum
                for number, (minimum, maximum) in zip(numbers, bounds, strict=True)
            )
        ):
            target.pop(key)
            _warning(
                warnings,
                "invalid_target_field",
                f"{path}.{key}",
                f"Invalid {key} was omitted",
            )
        else:
            target[key] = [float(number) for number in numbers]
    if "effect" in target and not isinstance(target["effect"], str):
        target.pop("effect")
        _warning(
            warnings,
            "invalid_target_field",
            f"{path}.effect",
            "Invalid effect was omitted",
        )
    if "rgb_color" in target and "color_temp_kelvin" in target:
        target.pop("color_temp_kelvin")
        _warning(
            warnings,
            "exclusive_color_fields",
            path,
            "RGB was retained and the mutually exclusive color-temperature field "
            "was omitted",
        )
    return target


def _legacy_base(
    name: str,
    source_devices: Sequence[str],
    device_entity_map: Mapping[str, str] | None,
    warnings: list[ImportWarning],
) -> tuple[dict[str, Any], dict[str, str]]:
    config = deepcopy(DEFAULT_CONFIG)
    config["name"] = name.strip() or "Imported lighting"
    entities, resolved = _resolve_entities(
        [str(item) for item in source_devices],
        device_entity_map or {},
        warnings,
        "controlled_devices",
    )
    config["controlled_entities"] = entities
    return config, resolved


def _legacy_entities(
    refs: Sequence[str],
    device_entity_map: Mapping[str, str] | None,
    warnings: list[ImportWarning],
    path: str,
) -> list[str]:
    return _resolve_entities(
        [str(item) for item in refs], device_entity_map or {}, warnings, path
    )[0]


def _unsupported_report(
    values: Mapping[str, Any], warnings: list[ImportWarning]
) -> dict[str, Any]:
    redacted = _redact_tree(values)
    for name in redacted:
        _warning(
            warnings,
            "unsupported_legacy_setting",
            f"unsupported_settings.{name}",
            f"Legacy setting {name!r} has no proven Room Lighting mapping",
        )
    return redacted


def _uncontrolled_legacy_settings(
    values: Mapping[str, Any],
    resolved: Mapping[str, str],
    warnings: list[ImportWarning],
    path: str,
) -> dict[str, Any]:
    """Retain per-device values whose source device is not controlled."""
    result: dict[str, Any] = {}
    for source_id, value in values.items():
        key = str(source_id)
        if key in resolved:
            continue
        result[key] = _redact_tree(value)
        _warning(
            warnings,
            "legacy_device_not_controlled",
            f"{path}.{key}",
            f"Legacy per-device setting references uncontrolled device {key!r}",
        )
    return result


def map_legacy_motion_lighting(
    source: LegacyMotionLightingInput,
    *,
    device_entity_map: Mapping[str, str] | None = None,
) -> ImportResult:
    """Map an explicit legacy Motion Lighting model into ``DEFAULT_CONFIG``."""
    warnings: list[ImportWarning] = []
    config, resolved = _legacy_base(
        source.name, source.controlled_devices, device_entity_map, warnings
    )
    config["import_metadata"] = {
        "source": "hubitat",
        "source_kind": "motion_lighting",
        "initially_paused": True,
    }
    activation = config["activation"]
    turn_off = config["turn_off"]
    behavior = config["behavior"]
    activation["motion_entities"] = _legacy_entities(
        source.motion_sensors, device_entity_map, warnings, "motion_sensors"
    )
    activation["contact_entities"] = _legacy_entities(
        source.activation_contact_sensors,
        device_entity_map,
        warnings,
        "activation_contact_sensors",
    )
    activation["illuminance_entities"] = _legacy_entities(
        source.illuminance_sensors,
        device_entity_map,
        warnings,
        "illuminance_sensors",
    )
    if source.illuminance_below is not None:
        activation["illuminance_below"] = float(source.illuminance_below)
    activation["switch_on_entities"] = _legacy_entities(
        source.activation_switches,
        device_entity_map,
        warnings,
        "activation_switches",
    )
    activation["do_not_activate"] = source.do_not_activate
    # Legacy Motion Lighting's inactivity delay starts only after the selected
    # motion set is inactive. Mapping it as ``any motion inactive`` bypasses
    # the configured delay and can turn a multi-sensor room off prematurely.
    turn_off["all_motion_entities"] = list(activation["motion_entities"])
    turn_off["motion_stay_seconds"] = max(0.0, float(source.inactivity_seconds))
    turn_off["all_contact_entities"] = _legacy_entities(
        source.contact_closed_turn_off_sensors,
        device_entity_map,
        warnings,
        "contact_closed_turn_off_sensors",
    )
    turn_off["contact_stay_seconds"] = max(0.0, float(source.contact_stay_seconds))
    turn_off["switch_off_entities"] = _legacy_entities(
        source.turn_off_switches,
        device_entity_map,
        warnings,
        "turn_off_switches",
    )
    turn_off["illuminance_entities"] = _legacy_entities(
        source.turn_off_illuminance_sensors,
        device_entity_map,
        warnings,
        "turn_off_illuminance_sensors",
    )
    if source.illuminance_above is not None:
        turn_off["illuminance_above"] = float(source.illuminance_above)
    turn_off["do_not_turn_off"] = source.do_not_turn_off
    behavior["activation_delay"] = max(0.0, float(source.activation_delay_seconds))
    behavior["off_delay"] = max(0.0, float(source.off_delay_seconds))
    behavior["activate_even_if_partial"] = source.activate_even_if_partial
    behavior["turn_off_even_if_partial"] = source.turn_off_even_if_partial
    behavior["manual_level_override"] = source.manual_level_override
    behavior["manual_level_physical_only"] = source.manual_level_physical_only
    behavior["manual_off_reset_on_profile_change"] = (
        source.manual_off_reset_on_mode_change
    )
    behavior["adjust_on_profile_change"] = source.adjust_on_mode_change
    config["activation_blockers"]["manual_off"] = source.manual_off_lockout
    config["off_blockers"]["motion_entities"] = _legacy_entities(
        source.additional_motion_off_blockers,
        device_entity_map,
        warnings,
        "additional_motion_off_blockers",
    )
    config["activation_blockers"]["mode_values"] = list(
        dict.fromkeys(source.activation_blocked_modes)
    )
    config["off_blockers"]["mode_values"] = list(
        dict.fromkeys(source.off_blocked_modes)
    )

    force_entities = _legacy_entities(
        source.force_devices, device_entity_map, warnings, "force_devices"
    )
    force = set(force_entities).intersection(config["controlled_entities"])
    uncontrolled_force = [
        entity_id
        for entity_id in force_entities
        if entity_id not in config["controlled_entities"]
    ]
    for entity_id in uncontrolled_force:
        _warning(
            warnings,
            "legacy_device_not_controlled",
            f"force_devices.{entity_id}",
            f"Force refers to uncontrolled entity {entity_id!r}",
        )
    for source_id, entity_id in resolved.items():
        raw_target = source.default_targets.get(source_id, {"state": "on"})
        target = _safe_target(raw_target, warnings, f"default_targets.{source_id}")
        config["device_settings"][entity_id] = {
            "activate": bool(source.activate_devices.get(source_id, True)),
            "turn_off": bool(source.turn_off_devices.get(source_id, True)),
            "force": entity_id in force,
            "control_as": "auto",
            "target": target,
        }
        config["profiles"]["default"]["activation_targets"][entity_id] = deepcopy(
            target
        )

    mode_names = list(
        dict.fromkeys(
            [
                *source.mode_values,
                *source.mode_targets,
                *source.mode_off_targets,
                *source.mode_activate_devices,
                *source.mode_turn_off_devices,
                *source.mode_force_devices,
                *source.mode_motion_stay_seconds,
                *source.mode_contact_stay_seconds,
            ]
        )
    )
    if mode_names or source.mode_entity is not None:
        config["profile_strategy"] = "mode"
        config["mode_entity"] = source.mode_entity
        if source.mode_entity is None:
            _warning(
                warnings,
                "mode_entity_required",
                "mode_entity",
                "Motion Lighting per-mode settings need a Home Assistant "
                "select or input_select entity",
            )

        used_profiles = {"default"}
        for raw_mode in mode_names:
            mode = str(raw_mode)
            profile_key = _slug(mode, used_profiles)
            raw_targets = source.mode_targets.get(mode, {})
            raw_off_targets = source.mode_off_targets.get(mode, {})
            mode_activates = source.mode_activate_devices.get(mode, {})
            mode_turns_off = source.mode_turn_off_devices.get(mode, {})
            mode_force = set(
                _legacy_entities(
                    source.mode_force_devices.get(mode, ()),
                    device_entity_map,
                    warnings,
                    f"mode_force_devices.{mode}",
                )
            )
            targets: dict[str, dict[str, Any]] = {}
            off_targets: dict[str, dict[str, Any]] = {}
            profile_settings: dict[str, dict[str, Any]] = {}
            for source_id, entity_id in resolved.items():
                if source_id in raw_targets:
                    targets[entity_id] = _safe_target(
                        raw_targets[source_id],
                        warnings,
                        f"mode_targets.{mode}.{source_id}",
                    )
                if source_id in raw_off_targets:
                    off_targets[entity_id] = _safe_target(
                        raw_off_targets[source_id],
                        warnings,
                        f"mode_off_targets.{mode}.{source_id}",
                    )
                profile_settings[entity_id] = {
                    "activate": bool(
                        mode_activates.get(source_id, source_id in raw_targets)
                    ),
                    "turn_off": bool(
                        mode_turns_off.get(
                            source_id,
                            source.turn_off_devices.get(source_id, True),
                        )
                    ),
                    "force": entity_id in mode_force or entity_id in force,
                    "control_as": config["device_settings"][entity_id].get(
                        "control_as", "auto"
                    ),
                }

            profile: dict[str, Any] = {
                "name": mode,
                "activation_targets": targets,
                "off_targets": off_targets,
                "device_settings": profile_settings,
            }
            if turn_off["all_motion_entities"]:
                per_mode_motion = bool(source.mode_motion_stay_seconds)
                profile["motion_stay_enabled"] = (
                    mode in source.mode_motion_stay_seconds if per_mode_motion else True
                )
                profile["motion_stay_seconds"] = max(
                    0.0,
                    float(
                        source.mode_motion_stay_seconds.get(
                            mode, source.inactivity_seconds
                        )
                    ),
                )
            if turn_off["all_contact_entities"]:
                per_mode_contact = bool(source.mode_contact_stay_seconds)
                profile["contact_stay_enabled"] = (
                    mode in source.mode_contact_stay_seconds
                    if per_mode_contact
                    else True
                )
                profile["contact_stay_seconds"] = max(
                    0.0,
                    float(
                        source.mode_contact_stay_seconds.get(
                            mode, source.contact_stay_seconds
                        )
                    ),
                )
            config["profiles"][profile_key] = profile
            config["mode_profiles"][mode] = profile_key

    _apply_activator_type_inference(
        config,
        _activator_inference_targets(
            *(
                profile.get("activation_targets", {})
                for profile in config["profiles"].values()
            )
        ),
        warnings,
    )
    config = normalize_config(config)
    unsupported = _unsupported_report(source.unsupported_settings, warnings)
    uncontrolled = {
        "default_targets": _uncontrolled_legacy_settings(
            source.default_targets, resolved, warnings, "default_targets"
        ),
        "activate_devices": _uncontrolled_legacy_settings(
            source.activate_devices, resolved, warnings, "activate_devices"
        ),
        "turn_off_devices": _uncontrolled_legacy_settings(
            source.turn_off_devices, resolved, warnings, "turn_off_devices"
        ),
        "force_entities": uncontrolled_force,
    }
    uncontrolled = {key: value for key, value in uncontrolled.items() if value}
    unmapped: dict[str, Any] = {"unsupported_settings": unsupported}
    if uncontrolled:
        unmapped["uncontrolled_device_settings"] = uncontrolled
    return ImportResult(
        config=config,
        warnings=tuple(warnings),
        unmapped=unmapped,
        source_kind="motion_lighting",
    )


def map_legacy_mode_lighting(
    source: LegacyModeLightingInput,
    *,
    device_entity_map: Mapping[str, str] | None = None,
) -> ImportResult:
    """Map an explicit legacy Mode Lighting model into ``DEFAULT_CONFIG``."""
    warnings: list[ImportWarning] = []
    config, resolved = _legacy_base(
        source.name, source.controlled_devices, device_entity_map, warnings
    )
    config["import_metadata"] = {
        "source": "hubitat",
        "source_kind": "mode_lighting",
        "initially_paused": True,
    }
    config["profile_strategy"] = "mode"
    config["mode_entity"] = source.mode_entity
    config["behavior"]["adjust_on_profile_change"] = source.adjust_on_mode_change
    if source.mode_entity is None:
        _warning(
            warnings,
            "mode_entity_required",
            "mode_entity",
            "Mode Lighting import needs a Home Assistant select or input_select entity",
        )
    if source.activator_name:
        config["behavior"]["create_activator"] = True
        config["behavior"]["activator_name"] = source.activator_name

    for source_id, entity_id in resolved.items():
        raw_target = source.default_targets.get(source_id, {"state": "on"})
        target = _safe_target(raw_target, warnings, f"default_targets.{source_id}")
        config["device_settings"][entity_id] = {
            "activate": True,
            "turn_off": True,
            "force": False,
            "control_as": "auto",
            "target": target,
        }
        config["profiles"]["default"]["activation_targets"][entity_id] = deepcopy(
            target
        )

    used_profiles = {"default"}
    mode_names = list(dict.fromkeys([*source.mode_targets, *source.mode_off_targets]))
    for mode in mode_names:
        raw_targets = source.mode_targets.get(mode, {})
        profile_key = _slug(str(mode), used_profiles)
        targets: dict[str, dict[str, Any]] = {}
        off_targets: dict[str, dict[str, Any]] = {}
        profile_settings: dict[str, dict[str, Any]] = {
            entity_id: {
                "activate": source_id in raw_targets,
                "turn_off": True,
                "force": False,
                "control_as": config["device_settings"][entity_id].get(
                    "control_as", "auto"
                ),
            }
            for source_id, entity_id in resolved.items()
        }
        for source_id, raw_target in raw_targets.items():
            entity_id = resolved.get(str(source_id))
            if entity_id is None:
                _warning(
                    warnings,
                    "mode_target_device_not_controlled",
                    f"mode_targets.{mode}.{source_id}",
                    f"Mode target references uncontrolled device {source_id!r}",
                )
                continue
            targets[entity_id] = _safe_target(
                raw_target, warnings, f"mode_targets.{mode}.{source_id}"
            )
        for source_id, raw_target in source.mode_off_targets.get(mode, {}).items():
            entity_id = resolved.get(str(source_id))
            if entity_id is None:
                _warning(
                    warnings,
                    "mode_target_device_not_controlled",
                    f"mode_off_targets.{mode}.{source_id}",
                    f"Mode off target references uncontrolled device {source_id!r}",
                )
                continue
            off_targets[entity_id] = _safe_target(
                raw_target, warnings, f"mode_off_targets.{mode}.{source_id}"
            )
        config["profiles"][profile_key] = {
            "name": str(mode),
            "activation_targets": targets,
            "off_targets": off_targets,
            "device_settings": profile_settings,
        }
        config["mode_profiles"][str(mode)] = profile_key

    _apply_activator_type_inference(
        config,
        _activator_inference_targets(
            *(
                profile.get("activation_targets", {})
                for profile in config["profiles"].values()
            )
        ),
        warnings,
    )

    config = normalize_config(config)
    unsupported = _unsupported_report(source.unsupported_settings, warnings)
    uncontrolled = _uncontrolled_legacy_settings(
        source.default_targets, resolved, warnings, "default_targets"
    )
    unmapped = {"unsupported_settings": unsupported}
    if uncontrolled:
        unmapped["uncontrolled_default_targets"] = uncontrolled
    return ImportResult(
        config=config,
        warnings=tuple(warnings),
        unmapped=unmapped,
        source_kind="mode_lighting",
    )


def _map_explicit_legacy_targets(
    config: dict[str, Any],
    resolved: Mapping[str, str],
    raw_targets: Mapping[str, Mapping[str, Any]],
    warnings: list[ImportWarning],
    path: str,
) -> dict[str, dict[str, Any]]:
    targets: dict[str, dict[str, Any]] = {}
    for source_id, entity_id in resolved.items():
        target = _safe_target(
            raw_targets.get(source_id, {"state": "on"}),
            warnings,
            f"{path}.{source_id}",
        )
        targets[entity_id] = target
        config["device_settings"][entity_id] = {
            "activate": True,
            "turn_off": True,
            "force": False,
            "control_as": "auto",
            "target": deepcopy(target),
        }
    return targets


def map_legacy_group_2_1(
    source: LegacyGroup21Input,
    *,
    device_entity_map: Mapping[str, str] | None = None,
) -> ImportResult:
    """Map an explicit Group-2.1 model with a paused activator group."""
    warnings: list[ImportWarning] = []
    config, resolved = _legacy_base(
        source.name, source.controlled_devices, device_entity_map, warnings
    )
    targets = _map_explicit_legacy_targets(
        config, resolved, source.default_targets, warnings, "default_targets"
    )
    config["profiles"]["default"]["activation_targets"] = targets
    config["behavior"]["create_activator"] = True
    config["behavior"]["activator_group_on"] = True
    config["behavior"]["activator_name"] = source.activator_name or source.name
    _apply_activator_type_inference(config, targets, warnings)
    config["import_metadata"] = {
        "source": "hubitat",
        "source_kind": "group_2_1",
        "initially_paused": True,
    }
    uncontrolled = _uncontrolled_legacy_settings(
        source.default_targets, resolved, warnings, "default_targets"
    )
    unsupported = _unsupported_report(source.unsupported_settings, warnings)
    unmapped: dict[str, Any] = {"unsupported_settings": unsupported}
    if uncontrolled:
        unmapped["uncontrolled_default_targets"] = uncontrolled
    return ImportResult(
        config=normalize_config(config),
        warnings=tuple(warnings),
        unmapped=unmapped,
        source_kind="group_2_1",
    )


def map_legacy_scene_1_2(
    source: LegacyScene12Input,
    *,
    device_entity_map: Mapping[str, str] | None = None,
) -> ImportResult:
    """Map an explicit Scene-1.2 captured scene with a paused activator."""
    warnings: list[ImportWarning] = []
    config, resolved = _legacy_base(
        source.name, source.controlled_devices, device_entity_map, warnings
    )
    targets = _map_explicit_legacy_targets(
        config, resolved, source.captured_targets, warnings, "captured_targets"
    )
    config["profiles"]["default"]["activation_targets"] = targets
    config["behavior"]["create_activator"] = True
    config["behavior"]["activator_name"] = source.activator_name or source.name
    _apply_activator_type_inference(config, targets, warnings)
    config["import_metadata"] = {
        "source": "hubitat",
        "source_kind": "scene_1_2",
        "initially_paused": True,
    }
    uncontrolled = _uncontrolled_legacy_settings(
        source.captured_targets, resolved, warnings, "captured_targets"
    )
    unsupported = _unsupported_report(source.unsupported_settings, warnings)
    unmapped: dict[str, Any] = {"unsupported_settings": unsupported}
    if uncontrolled:
        unmapped["uncontrolled_captured_targets"] = uncontrolled
    return ImportResult(
        config=normalize_config(config),
        warnings=tuple(warnings),
        unmapped=unmapped,
        source_kind="scene_1_2",
    )


def map_legacy_scene_transition(
    source: LegacySceneTransitionInput,
    *,
    device_entity_map: Mapping[str, str] | None = None,
) -> ImportResult:
    """Map source T toward the normal target, leaving execution disabled."""
    warnings: list[ImportWarning] = []
    config, resolved = _legacy_base(
        source.name, source.controlled_devices, device_entity_map, warnings
    )
    from_targets = _map_explicit_legacy_targets(
        config, resolved, source.from_targets, warnings, "from_targets"
    )
    to_targets = {
        resolved[source_id]: _safe_target(target, warnings, f"to_targets.{source_id}")
        for source_id, target in source.to_targets.items()
        if source_id in resolved
    }
    # Hubitat's transition source is the captured T table.  The destination is
    # the ordinary Activation table selected when the event executes.
    config["profiles"]["default"]["activation_targets"] = to_targets
    config["profiles"][PROFILE_TRANSITION_SOURCE] = {
        "name": "Hubitat transition source",
        "activation_targets": from_targets,
        "off_targets": {},
    }
    config["scene_transition"].update(
        {
            "enabled": False,
            "from_profile": PROFILE_TRANSITION_SOURCE,
            "to_profile": "active",
            "duration": max(0.0, float(source.duration or 0.0)),
            "interval": max(0.1, float(source.interval or 5.0)),
        }
    )
    if source.stop_device is not None:
        stop_entities, _unused = _resolve_entities(
            [source.stop_device],
            device_entity_map or {},
            warnings,
            "stop_device",
        )
        if stop_entities:
            config["scene_transition"]["stop_entity"] = stop_entities[0]
    config["behavior"]["create_activator"] = True
    config["behavior"]["activator_name"] = source.activator_name or source.name
    _apply_activator_type_inference(
        config,
        _activator_inference_targets(from_targets, to_targets),
        warnings,
    )
    config["import_metadata"] = {
        "source": "hubitat",
        "source_kind": "scene_transition",
        "initially_paused": True,
    }
    _warning(
        warnings,
        "legacy_transition_requires_review",
        "scene_transition",
        "Captured endpoints and timing were retained, but execution remains "
        "disabled pending live validation",
    )
    unsupported = _unsupported_report(source.unsupported_settings, warnings)
    return ImportResult(
        config=normalize_config(config),
        warnings=tuple(warnings),
        unmapped={"unsupported_settings": unsupported},
        source_kind="scene_transition",
    )


def _legacy_export_name(export: HubitatExport, app_id: str, app: HubitatAppData) -> str:
    for setting_name in ("name", "origLabel", "alexaName"):
        setting = app.app_settings.get(setting_name)
        label = _plain_label(setting.value) if setting is not None else None
        if label:
            return label
    replacement = export.app_replacements.get(app_id)
    if isinstance(replacement, Mapping):
        label = _plain_label(replacement.get("appLabel"))
        if label:
            return label
    return "Imported Hubitat lighting"


def _legacy_export_controlled_ids(
    app: HubitatAppData,
    source_kind: str,
) -> list[str]:
    """Return only source fields known to denote controlled scene/group devices."""
    ids: list[str] = []
    captured = _capture_rows(app.state.get("capturedDevs"))
    ids.extend(captured)
    if source_kind in {"scene_1_2", "scene_transition"}:
        ids.extend(_capture_rows(app.state.get("capDevs0")))
        ids.extend(_capture_rows(app.state.get("capDevsT")))
    if source_kind in {"group_2_1", "scene_1_2", "scene_transition"}:
        for name in ("dimmers", "bulbs", "lights", "switches", "devices"):
            setting = app.app_settings.get(name)
            if setting is not None:
                ids.extend(str(value) for value in _as_list(setting.value))
    return list(dict.fromkeys(item for item in ids if item and item != "None"))


def _legacy_setting_device_ids(app: HubitatAppData, name: str) -> list[str]:
    """Return source device IDs from value or Export/Import/Clone deviceList."""
    setting = app.app_settings.get(name)
    if setting is None:
        return []
    raw = setting.value
    if raw in (None, "", []):
        raw = setting.device_list
    if isinstance(raw, Mapping):
        values = raw.keys()
    else:
        values = _as_list(raw)
    return list(
        dict.fromkeys(
            text for value in values if (text := str(value).strip()) and text != "None"
        )
    )


def _legacy_setting_modes(app: HubitatAppData, name: str) -> list[str]:
    """Return a de-duplicated enum/mode list from a legacy setting."""
    setting = app.app_settings.get(name)
    if setting is None:
        return []
    return list(
        dict.fromkeys(
            text for value in _as_list(setting.value) if (text := str(value).strip())
        )
    )


def _legacy_setting_bool(app: HubitatAppData, name: str, default: bool = False) -> bool:
    setting = app.app_settings.get(name)
    if setting is None or setting.value in (None, ""):
        return default
    value = _as_bool(setting.value)
    return default if value is None else value


def _legacy_setting_number(
    app: HubitatAppData, name: str, default: float | None = None
) -> float | None:
    setting = app.app_settings.get(name)
    if setting is None or setting.value in (None, ""):
        return default
    try:
        value = float(setting.value)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def _normalize_motion_lighting_export(
    export: HubitatExport,
    app_id: str,
    *,
    device_entity_map: Mapping[str, str] | None,
    mode_entity: str | None,
) -> ImportResult:
    """Map the observed Motion Lighting 1.6.5 per-mode schema."""
    app = export.apps[app_id]
    ct_devices = _legacy_setting_device_ids(app, "ctM")
    dimmer_devices = _legacy_setting_device_ids(app, "dimM")
    switch_devices = _legacy_setting_device_ids(app, "switchM")
    color_devices = _legacy_setting_device_ids(app, "colorM")
    button_devices = _legacy_setting_device_ids(app, "pushM")
    additional_off = _legacy_setting_device_ids(app, "switchesOff")
    controlled = list(
        dict.fromkeys(
            [
                *ct_devices,
                *dimmer_devices,
                *switch_devices,
                *additional_off,
            ]
        )
    )

    ct_modes = _legacy_setting_modes(app, "ctModes")
    dimmer_modes = _legacy_setting_modes(app, "dimmerModes")
    switch_modes = _legacy_setting_modes(app, "switchModes")
    delay_modes = _legacy_setting_modes(app, "delayModes")
    mode_values = list(
        dict.fromkeys([*ct_modes, *dimmer_modes, *switch_modes, *delay_modes])
    )
    mode_targets: dict[str, dict[str, dict[str, Any]]] = {
        mode: {} for mode in mode_values
    }
    for mode in ct_modes:
        temperature = _legacy_setting_number(app, f"temp{mode}")
        level = _legacy_setting_number(app, f"temp{mode}_Level")
        if temperature is None:
            continue
        target: dict[str, Any] = {
            "state": "on",
            "color_temp_kelvin": temperature,
        }
        if level is not None:
            target["brightness_pct"] = level
        for source_id in ct_devices:
            mode_targets[mode][source_id] = deepcopy(target)
    for mode in dimmer_modes:
        level = _legacy_setting_number(app, f"level{mode}")
        if level is None:
            continue
        for source_id in dimmer_devices:
            mode_targets[mode][source_id] = {
                "state": "on",
                "brightness_pct": level,
            }
    for mode in switch_modes:
        for source_id in switch_devices:
            mode_targets[mode][source_id] = {"state": "on"}

    use_mode_delay = _legacy_setting_bool(app, "useModeDelay")
    standard_delay = max(
        0.0, (_legacy_setting_number(app, "offDelay", 1.0) or 0.0) * 60
    )
    mode_stays = (
        {
            mode: max(
                0.0,
                (
                    _legacy_setting_number(app, f"offDelay{mode}", standard_delay / 60)
                    or 0.0
                )
                * 60,
            )
            for mode in delay_modes
        }
        if use_mode_delay
        else {}
    )
    active_sources = set(
        source_id for targets in mode_targets.values() for source_id in targets
    )
    activate_devices = {
        source_id: source_id in active_sources for source_id in controlled
    }
    turn_off_devices = {source_id: True for source_id in controlled}
    off_only_mode = any(not mode_targets.get(mode) for mode in mode_stays)

    known_names = {
        "origLabel",
        "activeMotions",
        "ctM",
        "ctModes",
        "dimM",
        "dimmerModes",
        "switchM",
        "switchModes",
        "switchesOff",
        "useModes",
        "useModeDelay",
        "delayModes",
        "offDelay",
        "offModes",
        "luxDev",
        "luxLev",
        "luxDevOff",
        "luxLevOff",
        "inactiveMotions",
        "dontTurnOn",
        "clearOnMode",
        "modesAdjust",
        "overrideEnable",
        "overrideLevel",
        "overridePhysical",
        "switchesActivate",
        "switchesTurnOff",
        "contactsActivate",
        "contactsTurnOff",
        "doTurnOn",
        "doTurnOff",
        "alexaName",
        "logging",
    }
    for mode in mode_values:
        known_names.update(
            {
                f"temp{mode}",
                f"temp{mode}_Level",
                f"level{mode}",
                f"offDelay{mode}",
            }
        )
    unsupported: dict[str, Any] = {}
    for name, setting in app.app_settings.items():
        if name in known_names:
            continue
        value = setting.value
        if value in (None, "", [], {}):
            device_ids = _legacy_setting_device_ids(app, name)
            if not device_ids:
                continue
            value = device_ids
        unsupported[name] = value
    if color_devices:
        unsupported["colorM"] = color_devices
    if button_devices:
        unsupported["pushM"] = button_devices

    source = LegacyMotionLightingInput(
        name=_legacy_export_name(export, app_id, app),
        controlled_devices=tuple(controlled),
        motion_sensors=tuple(_legacy_setting_device_ids(app, "activeMotions")),
        inactivity_seconds=standard_delay,
        mode_entity=mode_entity,
        mode_values=tuple(mode_values),
        mode_targets=mode_targets,
        mode_motion_stay_seconds=mode_stays,
        adjust_on_mode_change=_legacy_setting_bool(app, "modesAdjust"),
        activation_contact_sensors=tuple(
            _legacy_setting_device_ids(app, "contactsActivate")
        ),
        contact_closed_turn_off_sensors=tuple(
            _legacy_setting_device_ids(app, "contactsTurnOff")
        ),
        illuminance_sensors=tuple(_legacy_setting_device_ids(app, "luxDev")),
        illuminance_below=_legacy_setting_number(app, "luxLev"),
        turn_off_illuminance_sensors=tuple(
            _legacy_setting_device_ids(app, "luxDevOff")
        ),
        illuminance_above=_legacy_setting_number(app, "luxLevOff"),
        additional_motion_off_blockers=tuple(
            _legacy_setting_device_ids(app, "inactiveMotions")
        ),
        activation_switches=tuple(_legacy_setting_device_ids(app, "switchesActivate")),
        turn_off_switches=tuple(_legacy_setting_device_ids(app, "switchesTurnOff")),
        turn_off_even_if_partial=off_only_mode,
        manual_level_override=(
            _legacy_setting_bool(app, "overrideEnable")
            and _legacy_setting_bool(app, "overrideLevel")
        ),
        manual_level_physical_only=_legacy_setting_bool(app, "overridePhysical"),
        manual_off_lockout=_legacy_setting_bool(app, "dontTurnOn"),
        manual_off_reset_on_mode_change=_legacy_setting_bool(app, "clearOnMode"),
        do_not_activate=not _legacy_setting_bool(app, "doTurnOn", True),
        do_not_turn_off=not _legacy_setting_bool(app, "doTurnOff", True),
        off_blocked_modes=tuple(_legacy_setting_modes(app, "offModes")),
        default_targets={source_id: {"state": "on"} for source_id in controlled},
        activate_devices=activate_devices,
        turn_off_devices=turn_off_devices,
        unsupported_settings=unsupported,
    )
    result = map_legacy_motion_lighting(source, device_entity_map=device_entity_map)
    result.source_app_id = app_id
    result.config["import_metadata"].update(
        {
            "source_app_id": app_id,
            "schema": "motion_lighting_1.6.5_observed",
            "device_entity_map": deepcopy(dict(device_entity_map or {})),
        }
    )
    return result


def _normalize_legacy_hubitat_export(
    export: HubitatExport,
    app_id: str,
    source_kind: Literal[
        "motion_lighting",
        "mode_lighting",
        "group_2_1",
        "scene_1_2",
        "scene_transition",
    ],
    *,
    device_entity_map: Mapping[str, str] | None,
    room_area_map: Mapping[str, str] | None,
    mode_entity: str | None,
) -> ImportResult:
    """Adapt an opaque legacy export into an intentionally inert candidate."""
    app = export.apps[app_id]
    warnings: list[ImportWarning] = []
    source_ids = _legacy_export_controlled_ids(app, source_kind)
    entities, resolved = _resolve_entities(
        source_ids, device_entity_map or {}, warnings, "legacy.devices"
    )
    config = deepcopy(DEFAULT_CONFIG)
    config["name"] = _legacy_export_name(export, app_id, app)
    config["controlled_entities"] = entities
    config["activation"]["do_not_activate"] = True
    config["turn_off"]["do_not_turn_off"] = True
    config["import_metadata"] = {
        "source": "hubitat",
        "source_app_id": app_id,
        "source_kind": source_kind,
        "initially_paused": True,
        "needs_mapping": True,
        "device_entity_map": deepcopy(dict(device_entity_map or {})),
    }
    if mode_entity is not None:
        config["mode_entity"] = mode_entity
        config["import_metadata"]["mode_entity"] = mode_entity

    room_setting = app.app_settings.get("room")
    if room_setting is not None:
        room_id = str(room_setting.value)
        config["import_metadata"]["source_room_id"] = room_id
        if room_area_map and room_id in room_area_map:
            config["area_id"] = room_area_map[room_id]

    captured = _capture_rows(app.state.get("capturedDevs"))
    if not captured:
        captured = _capture_rows(app.state.get("capDevs0"))
    device_settings, targets = _capture_table_config(
        captured, resolved, warnings, "legacy.capturedDevs"
    )
    for _source_id, entity_id in resolved.items():
        row = device_settings.setdefault(
            entity_id,
            {
                "activate": True,
                "turn_off": True,
                "force": False,
                "control_as": "auto",
                "target": {"state": "on"},
            },
        )
        targets.setdefault(entity_id, deepcopy(row["target"]))
    config["device_settings"] = device_settings
    config["profiles"]["default"]["activation_targets"] = targets

    if source_kind in {"group_2_1", "scene_1_2", "scene_transition"}:
        config["behavior"]["create_activator"] = True
        config["behavior"]["activator_name"] = config["name"]
    if source_kind == "group_2_1":
        config["behavior"]["activator_group_on"] = True

    day_group_keys = [
        str(key)
        for key in app.state
        if "daygroup" in str(key).casefold()
        or ("day" in str(key).casefold() and "period" in str(key).casefold())
    ]
    if day_group_keys:
        config["import_metadata"]["day_groups"] = {
            key: deepcopy(app.state[key]) for key in day_group_keys
        }
        _warning(
            warnings,
            "day_groups_require_review",
            "state.dayGroups",
            "Day groups and period associations were retained as inactive metadata",
        )

    if source_kind == "scene_transition":
        transition_rows = _capture_rows(app.state.get("capDevsT"))
        if transition_rows:
            captured_settings, transition_source_targets = _capture_table_config(
                transition_rows, resolved, warnings, "legacy.capDevsT"
            )
            config["profiles"][PROFILE_TRANSITION_SOURCE] = {
                "name": "Hubitat transition source",
                "activation_targets": transition_source_targets,
                "off_targets": {},
                "device_settings": _profile_settings_from_capture(captured_settings),
            }
            config["scene_transition"].update(
                {
                    "enabled": False,
                    "from_profile": PROFILE_TRANSITION_SOURCE,
                    "to_profile": "active",
                }
            )
        else:
            config["scene_transition"]["enabled"] = False

    _warning(
        warnings,
        "legacy_schema_requires_review",
        "appData",
        f"{source_kind} uses a private legacy schema; recognized data is provisional",
    )
    _warning(
        warnings,
        "legacy_behavior_disabled",
        "config",
        "Automatic Activation and Turn Off remain disabled until the legacy "
        "mapping is reviewed",
    )
    for name in app.app_settings:
        _warning(
            warnings,
            "unmapped_legacy_setting",
            f"appSettings.{name}",
            f"Legacy setting {name!r} was retained for review",
        )
    for name in app.state:
        _warning(
            warnings,
            "unmapped_legacy_state",
            f"state.{name}",
            f"Legacy private state {name!r} was retained for review",
        )

    config = normalize_config(config)
    return ImportResult(
        config=config,
        warnings=tuple(warnings),
        unmapped={
            "app_settings": {
                name: {
                    "type": setting.type,
                    "multiple": setting.multiple,
                    "value": deepcopy(setting.value),
                }
                for name, setting in app.app_settings.items()
            },
            "state": deepcopy(dict(app.state)),
            "subscriptions": [deepcopy(item) for item in app.subscriptions],
            "device_replacements": deepcopy(dict(export.device_replacements)),
            "app_replacements": deepcopy(dict(export.app_replacements)),
        },
        source_kind=source_kind,
        source_app_id=app_id,
    )


def normalize_hubitat_lighting_export(
    payload: str | bytes | bytearray | Mapping[str, Any] | HubitatExport,
    *,
    app_id: str | None = None,
    device_entity_map: Mapping[str, str] | None = None,
    room_area_map: Mapping[str, str] | None = None,
    mode_entity: str | None = None,
) -> ImportResult:
    """Dispatch one supported Room Lighting or legacy lighting child export."""
    export = (
        payload if isinstance(payload, HubitatExport) else parse_hubitat_export(payload)
    )
    selected_id, _app = _selected_app(export, app_id)
    source_kind = detect_hubitat_app_kind(export, selected_id)
    if source_kind is None:
        raise HubitatImportError(
            "unsupported_app",
            "The selected child app is not a supported Hubitat lighting app",
        )
    if source_kind == "room_lighting":
        return normalize_room_lighting_export(
            export,
            app_id=selected_id,
            device_entity_map=device_entity_map,
            room_area_map=room_area_map,
            mode_entity=mode_entity,
        )
    if source_kind == "motion_lighting":
        return _normalize_motion_lighting_export(
            export,
            selected_id,
            device_entity_map=device_entity_map,
            mode_entity=mode_entity,
        )
    return _normalize_legacy_hubitat_export(
        export,
        selected_id,
        source_kind,
        device_entity_map=device_entity_map,
        room_area_map=room_area_map,
        mode_entity=mode_entity,
    )

"""Catalog and private run-manifest loading/validation."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

SYSTEMS = ("home_assistant", "hubitat")
_INLINE_SECRET_KEYS = {
    "access_token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "password",
    "refresh_token",
    "secret",
    "token",
}
_OPERATORS = {
    "contains",
    "delta_lte_ms",
    "equals",
    "falsy",
    "length_equals",
    "not_contains",
    "not_equals",
    "numeric_within",
    "ordered_equals",
    "regex",
    "reviewed",
    "sequence_numeric_within",
    "subset",
    "truthy",
    "unordered_equals",
}
_UNARY_OPERATORS = {"falsy", "reviewed", "truthy"}
_VARIABLE = re.compile(r"\$\{([A-Za-z0-9_.-]+)\}")
_PAIRED_TIMING_PATH = re.compile(
    r"^/execution/stimulus_timing/[^/]+/(?:observed_skew_ms|within_limit)$"
)


class ManifestError(ValueError):
    """Raised for an unsafe or invalid run manifest."""


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        raise ManifestError(f"Cannot read JSON {path}: {err}") from err
    if not isinstance(value, dict):
        raise ManifestError(f"JSON document must be an object: {path}")
    return value


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_catalog(catalog: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if catalog.get("schema_version") != 1:
        raise ManifestError("Catalog schema_version must be 1")
    cases = catalog.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ManifestError("Catalog cases must be a non-empty list")
    by_id: dict[str, dict[str, Any]] = {}
    for case in cases:
        case_id = case.get("id") if isinstance(case, dict) else None
        if not isinstance(case_id, str) or not case_id:
            raise ManifestError("Every catalog case requires a string id")
        if case_id in by_id:
            raise ManifestError(f"Duplicate catalog case id: {case_id}")
        criteria = case.get("comparison_criteria")
        if not isinstance(criteria, list) or not criteria:
            raise ManifestError(f"{case_id} has no comparison criteria")
        literal_criteria = case.get("literal_invariant_criteria", [])
        if not isinstance(literal_criteria, list) or any(
            isinstance(index, bool)
            or not isinstance(index, int)
            or not 0 <= index < len(criteria)
            for index in literal_criteria
        ):
            raise ManifestError(
                f"{case_id} literal_invariant_criteria must contain valid "
                "criterion indexes"
            )
        if len(set(literal_criteria)) != len(literal_criteria):
            raise ManifestError(
                f"{case_id} literal_invariant_criteria contains duplicates"
            )
        by_id[case_id] = case
    return by_id


def _scan_inline_secrets(value: Any, path: str = "manifest") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            key_lower = str(key).lower().replace("-", "_")
            item_path = f"{path}.{key}"
            secret_key = key_lower in _INLINE_SECRET_KEYS or any(
                fragment in key_lower
                for fragment in (
                    "access_token",
                    "api_key",
                    "auth_token",
                    "authorization",
                    "cookie",
                    "credential",
                    "password",
                    "refresh_token",
                    "secret",
                )
            )
            if not key_lower.endswith("_file") and secret_key:
                raise ManifestError(
                    f"Inline credential field is forbidden at {item_path}; "
                    "use a *_file path"
                )
            _scan_inline_secrets(item, item_path)
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _scan_inline_secrets(item, f"{path}[{index}]")
        return
    if isinstance(value, str) and value.startswith(
        ("http://", "https://", "ws://", "wss://")
    ):
        parts = urlsplit(value)
        if parts.username or parts.password:
            raise ManifestError(f"URL userinfo is forbidden at {path}")
        for key, _item in parse_qsl(parts.query, keep_blank_values=True):
            if key.lower().replace("-", "_") in _INLINE_SECRET_KEYS:
                raise ManifestError(
                    f"Credential-bearing URL query is forbidden at {path}"
                )


def _validate_steps(case_id: str, phase: str, steps: Any) -> None:
    if not isinstance(steps, list):
        raise ManifestError(f"{case_id} {phase} must be a list")
    seen: set[str] = set()
    for step in steps:
        if not isinstance(step, dict):
            raise ManifestError(f"{case_id} {phase} steps must be objects")
        step_id = step.get("id")
        operation = step.get("op")
        if not isinstance(step_id, str) or not step_id:
            raise ManifestError(f"{case_id} {phase} step is missing id")
        if step_id in seen:
            raise ManifestError(f"{case_id} {phase} duplicates step id {step_id}")
        seen.add(step_id)
        if not isinstance(operation, str) or not operation:
            raise ManifestError(f"{case_id} {phase}.{step_id} is missing op")
        if operation == "wait":
            _nonnegative_number(
                step.get("milliseconds", 0),
                f"{case_id} {phase}.{step_id}.milliseconds",
            )
        if "timeout_s" in step:
            timeout = step["timeout_s"]
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or timeout <= 0
            ):
                raise ManifestError(
                    f"{case_id} {phase}.{step_id}.timeout_s must be positive"
                )


def _nonnegative_number(value: Any, path: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ManifestError(f"{path} must be a non-negative number")


def operand_systems(operand: Any) -> set[str]:
    """Return systems selected unambiguously by one evidence operand."""
    if not isinstance(operand, dict):
        return set()
    path = str(operand.get("path", ""))
    selected: set[str] = set()
    for system in SYSTEMS:
        if path == f"/systems/{system}" or path.startswith(f"/systems/{system}/"):
            selected.add(system)
        if path.endswith(f"/first_action_relative_ms/{system}"):
            selected.add(system)
    where = operand.get("where")
    if (path == "/records" or path.startswith("/records/")) and isinstance(where, dict):
        system = where.get("system")
        if system in SYSTEMS:
            selected.add(str(system))
    return selected


def assertion_is_paired_comparison(assertion: dict[str, Any]) -> bool:
    """Return whether one assertion itself compares retained paired evidence."""
    operator = assertion.get("operator")
    if operator == "reviewed":
        return False
    left = assertion.get("left")
    right = assertion.get("right")

    # The harness derives these fields directly from both systems' first
    # meaningful action timestamps.  An assertion on one of these derived
    # fields is the only non-binary exception to the opposite-system rule.
    def is_paired_timing(operand: Any) -> bool:
        return isinstance(operand, dict) and bool(
            _PAIRED_TIMING_PATH.fullmatch(str(operand.get("path", "")))
        )

    if operator in _UNARY_OPERATORS:
        return is_paired_timing(left)
    if is_paired_timing(left) or is_paired_timing(right):
        return True
    left_systems = operand_systems(left)
    right_systems = operand_systems(right)
    return (left_systems, right_systems) in (
        ({"home_assistant"}, {"hubitat"}),
        ({"hubitat"}, {"home_assistant"}),
    )


def _validate_assertions(
    case_id: str,
    mapping: dict[str, Any],
    criterion_count: int,
    literal_criteria: set[int],
) -> None:
    assertions = mapping.get("assertions", [])
    if not isinstance(assertions, list):
        raise ManifestError(f"{case_id} assertions must be a list")
    seen: set[str] = set()
    paired_criteria: set[int] = set()
    literal_criteria_by_system: dict[str, set[int]] = {
        system: set() for system in SYSTEMS
    }
    for assertion in assertions:
        if not isinstance(assertion, dict):
            raise ManifestError(f"{case_id} assertions must be objects")
        assertion_id = assertion.get("id")
        if not isinstance(assertion_id, str) or not assertion_id:
            raise ManifestError(f"{case_id} assertion is missing id")
        if assertion_id in seen:
            raise ManifestError(f"{case_id} duplicates assertion id {assertion_id}")
        seen.add(assertion_id)
        criterion = assertion.get("criterion")
        if (
            isinstance(criterion, bool)
            or not isinstance(criterion, int)
            or not 0 <= criterion < criterion_count
        ):
            raise ManifestError(
                f"{case_id}.{assertion_id} criterion index is out of range"
            )
        operator = assertion.get("operator")
        if operator not in _OPERATORS:
            raise ManifestError(f"{case_id}.{assertion_id} has unknown operator")
        if "left" not in assertion:
            raise ManifestError(f"{case_id}.{assertion_id} is missing left operand")
        left = assertion.get("left")
        evidence_path = left.get("path") if isinstance(left, dict) else None
        live_evidence_path = isinstance(evidence_path, str) and (
            evidence_path == "/records"
            or evidence_path.startswith(("/records/", "/systems/"))
            or evidence_path == "/execution/stimulus_timing"
            or evidence_path.startswith("/execution/stimulus_timing/")
        )
        if not live_evidence_path:
            raise ManifestError(
                f"{case_id}.{assertion_id} left operand must reference live evidence"
            )
        if operator not in _UNARY_OPERATORS and "right" not in assertion:
            raise ManifestError(f"{case_id}.{assertion_id} is missing right operand")
        if assertion_is_paired_comparison(assertion):
            paired_criteria.add(criterion)
        if operator != "reviewed":
            left_systems = operand_systems(left)
            right = assertion.get("right")
            right_is_literal = isinstance(right, dict) and "value" in right
            for system in SYSTEMS:
                unary_literal = operator in {"falsy", "truthy"} and left_systems == {
                    system
                }
                binary_literal = (
                    operator not in _UNARY_OPERATORS
                    and left_systems == {system}
                    and right_is_literal
                )
                if unary_literal or binary_literal:
                    literal_criteria_by_system[system].add(criterion)

    if mapping.get("enabled", True):
        missing_paired = sorted(set(range(criterion_count)) - paired_criteria)
        if missing_paired:
            joined = ", ".join(str(index) for index in missing_paired)
            raise ManifestError(
                f"{case_id} enabled mapping criteria require a paired "
                f"cross-system comparison: {joined}"
            )
        missing_literal: list[str] = []
        for criterion in sorted(literal_criteria):
            missing_systems = [
                system
                for system in SYSTEMS
                if criterion not in literal_criteria_by_system[system]
            ]
            if missing_systems:
                missing_literal.append(f"{criterion}({','.join(missing_systems)})")
        if missing_literal:
            raise ManifestError(
                f"{case_id} literal invariant criteria require retained "
                "per-system assertions in addition to their paired comparison: "
                + ", ".join(missing_literal)
            )


def validate_manifest(
    manifest: dict[str, Any],
    catalog_by_id: dict[str, dict[str, Any]],
    *,
    catalog_sha256: str,
) -> None:
    if manifest.get("schema_version") != 1:
        raise ManifestError("Run manifest schema_version must be 1")
    if manifest.get("catalog_sha256") != catalog_sha256:
        raise ManifestError(
            "Run manifest catalog_sha256 does not match the exact catalog bytes"
        )
    _scan_inline_secrets(manifest)
    for field in (
        "capture_lead_ms",
        "capture_tail_ms",
        "max_stimulus_skew_ms",
    ):
        if field in manifest:
            _nonnegative_number(manifest[field], f"manifest.{field}")
    systems = manifest.get("systems")
    if not isinstance(systems, dict):
        raise ManifestError("Run manifest systems must be an object")
    for system in SYSTEMS:
        config = systems.get(system)
        if not isinstance(config, dict):
            raise ManifestError(f"Run manifest is missing systems.{system}")
        if config.get("adapter") != system:
            raise ManifestError(f"systems.{system}.adapter must be {system}")
        base_url = config.get("base_url")
        base_parts = urlsplit(base_url) if isinstance(base_url, str) else None
        if (
            base_parts is None
            or base_parts.scheme not in {"http", "https"}
            or not base_parts.netloc
        ):
            raise ManifestError(f"systems.{system}.base_url is required")
        token_file = config.get("token_file")
        if token_file is not None and not isinstance(token_file, str):
            raise ManifestError(f"systems.{system}.token_file must be a path string")
        if system == "home_assistant" and not token_file:
            raise ManifestError("Home Assistant requires token_file")
        if "websocket_timeout_s" in config:
            timeout = config["websocket_timeout_s"]
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or timeout <= 0
            ):
                raise ManifestError(
                    f"systems.{system}.websocket_timeout_s must be positive"
                )
        websocket_url = config.get("websocket_url")
        websocket_parts = (
            urlsplit(websocket_url) if isinstance(websocket_url, str) else None
        )
        if websocket_url is not None and (
            websocket_parts is None
            or websocket_parts.scheme not in {"ws", "wss"}
            or not websocket_parts.netloc
        ):
            raise ManifestError(f"systems.{system}.websocket_url must use ws or wss")
        if (
            system == "home_assistant"
            and websocket_url is not None
            and websocket_parts is not None
            and websocket_parts.netloc != base_parts.netloc
        ):
            raise ManifestError(
                "Home Assistant websocket_url must use the base_url host"
            )
    for object_field in ("bindings", "aliases"):
        if not isinstance(manifest.get(object_field, {}), dict):
            raise ManifestError(f"Run manifest {object_field} must be an object")
    cases = manifest.get("cases", {})
    if not isinstance(cases, dict):
        raise ManifestError("Run manifest cases must be an object")
    unknown = sorted(set(cases) - set(catalog_by_id))
    if unknown:
        raise ManifestError(
            f"Run manifest contains unknown cases: {', '.join(unknown)}"
        )
    for case_id, mapping in cases.items():
        if not isinstance(mapping, dict):
            raise ManifestError(f"{case_id} mapping must be an object")
        if not isinstance(mapping.get("enabled", True), bool):
            raise ManifestError(f"{case_id}.enabled must be true or false")
        for object_field in ("setup", "observations", "cleanup", "bindings"):
            if not isinstance(mapping.get(object_field, {}), dict):
                raise ManifestError(f"{case_id}.{object_field} must be an object")
        for system in SYSTEMS:
            _validate_steps(
                case_id,
                f"setup.{system}",
                mapping.get("setup", {}).get(system, []),
            )
            _validate_steps(
                case_id,
                f"observations.{system}",
                mapping.get("observations", {}).get(system, []),
            )
            _validate_steps(
                case_id,
                f"cleanup.{system}",
                mapping.get("cleanup", {}).get(system, []),
            )
        stimuli = mapping.get("stimuli", [])
        if not isinstance(stimuli, list):
            raise ManifestError(f"{case_id} stimuli must be a list")
        seen_stimuli: set[str] = set()
        for stimulus in stimuli:
            if not isinstance(stimulus, dict) or not isinstance(
                stimulus.get("id"), str
            ):
                raise ManifestError(f"{case_id} stimulus is missing id")
            stimulus_id = stimulus["id"]
            if not stimulus_id:
                raise ManifestError(f"{case_id} stimulus id cannot be empty")
            if stimulus_id in seen_stimuli:
                raise ManifestError(f"{case_id} duplicates stimulus {stimulus_id}")
            seen_stimuli.add(stimulus_id)
            if not isinstance(stimulus.get("actions", {}), dict):
                raise ManifestError(
                    f"{case_id} stimuli.{stimulus_id}.actions must be an object"
                )
            if not isinstance(stimulus.get("synchronized", True), bool):
                raise ManifestError(
                    f"{case_id} stimuli.{stimulus_id}.synchronized must be boolean"
                )
            for field in ("settle_ms", "max_skew_ms"):
                if field in stimulus:
                    _nonnegative_number(
                        stimulus[field],
                        f"{case_id} stimuli.{stimulus_id}.{field}",
                    )
            for system in SYSTEMS:
                _validate_steps(
                    case_id,
                    f"stimuli.{stimulus_id}.{system}",
                    stimulus.get("actions", {}).get(system, []),
                )
        catalog_case = catalog_by_id[case_id]
        _validate_assertions(
            case_id,
            mapping,
            len(catalog_case["comparison_criteria"]),
            set(catalog_case.get("literal_invariant_criteria", [])),
        )


def _lookup_binding(bindings: dict[str, Any], name: str) -> Any:
    value: Any = bindings
    for token in name.split("."):
        if not isinstance(value, dict) or token not in value:
            raise ManifestError(f"Unknown manifest binding: {name}")
        value = value[token]
    return value


def expand_bindings(
    value: Any,
    bindings: dict[str, Any],
    _resolving: frozenset[str] | None = None,
) -> Any:
    """Expand non-secret entity/device bindings in a case mapping."""
    if _resolving is None:
        _resolving = frozenset()
    if isinstance(value, dict):
        return {
            key: expand_bindings(item, bindings, _resolving)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [expand_bindings(item, bindings, _resolving) for item in value]
    if not isinstance(value, str):
        return value
    exact = _VARIABLE.fullmatch(value)
    if exact:
        name = exact.group(1)
        if name in _resolving:
            raise ManifestError(f"Cyclic manifest binding: {name}")
        return expand_bindings(
            _lookup_binding(bindings, name), bindings, _resolving | {name}
        )

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in _resolving:
            raise ManifestError(f"Cyclic manifest binding: {name}")
        resolved = expand_bindings(
            _lookup_binding(bindings, name), bindings, _resolving | {name}
        )
        if isinstance(resolved, (dict, list)):
            raise ManifestError(
                f"Object binding {name} must occupy the complete string value"
            )
        return str(resolved)

    return _VARIABLE.sub(replace, value)

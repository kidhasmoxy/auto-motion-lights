"""Declarative comparison engine for catalog criteria."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from typing import Any

from .schema import SYSTEMS


class AssertionEvaluationError(ValueError):
    """Raised when an assertion cannot be evaluated against retained evidence."""


def _pointer(document: Any, pointer: str) -> Any:
    if pointer == "":
        return document
    if not pointer.startswith("/"):
        raise AssertionEvaluationError(
            f"Evidence path must be a JSON Pointer: {pointer}"
        )
    value = document
    for raw in pointer[1:].split("/"):
        token = raw.replace("~1", "/").replace("~0", "~")
        try:
            if isinstance(value, list):
                value = value[int(token)]
            else:
                value = value[token]
        except (KeyError, IndexError, TypeError, ValueError) as err:
            raise AssertionEvaluationError(
                f"Evidence path does not exist: {pointer}"
            ) from err
    return value


def _relative_path(document: Any, path: str) -> Any:
    value = document
    if not path:
        return value
    for token in path.split("."):
        if isinstance(value, list):
            value = value[int(token)]
        elif isinstance(value, dict) and token in value:
            value = value[token]
        else:
            raise AssertionEvaluationError(f"Selection path does not exist: {path}")
    return value


def _canonicalize(value: Any, aliases: dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {
            str(_canonicalize(key, aliases)): _canonicalize(item, aliases)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_canonicalize(item, aliases) for item in value]
    if isinstance(value, str):
        return aliases.get(value, value)
    return value


def resolve_operand(spec: Any, context: dict[str, Any], aliases: dict[str, str]) -> Any:
    """Resolve a literal or an evidence selection operand."""
    if not isinstance(spec, dict):
        return spec
    if "value" in spec:
        value = spec["value"]
    elif "path" in spec:
        value = _pointer(context, str(spec["path"]))
    else:
        raise AssertionEvaluationError("Operand requires value or path")

    where = spec.get("where")
    if where is not None:
        if not isinstance(value, list):
            raise AssertionEvaluationError("where can only filter a list")

        def matches(item: Any) -> bool:
            try:
                return all(
                    _relative_path(item, key) == expected
                    for key, expected in where.items()
                )
            except AssertionEvaluationError:
                return False

        value = [item for item in value if matches(item)]
    if "pluck" in spec:
        if not isinstance(value, list):
            raise AssertionEvaluationError("pluck can only transform a list")
        value = [_relative_path(item, str(spec["pluck"])) for item in value]

    transforms = spec.get("transforms", [])
    for transform in transforms:
        if transform == "canonicalize":
            value = _canonicalize(value, aliases)
        elif transform == "lower":
            if isinstance(value, list):
                value = [str(item).lower() for item in value]
            else:
                value = str(value).lower()
        elif transform == "number":
            if isinstance(value, list):
                value = [float(item) for item in value]
            else:
                value = float(value)
        elif transform == "sort":
            if not isinstance(value, list):
                raise AssertionEvaluationError("sort requires a list")
            value = sorted(value, key=lambda item: json.dumps(item, sort_keys=True))
        elif transform == "unique":
            if not isinstance(value, list):
                raise AssertionEvaluationError("unique requires a list")
            seen: set[str] = set()
            unique: list[Any] = []
            for item in value:
                marker = json.dumps(item, sort_keys=True)
                if marker not in seen:
                    seen.add(marker)
                    unique.append(item)
            value = unique
        else:
            raise AssertionEvaluationError(f"Unknown operand transform: {transform}")
    return value


def _unordered(value: Any) -> Counter[str]:
    if not isinstance(value, list):
        raise AssertionEvaluationError("unordered_equals requires list operands")
    return Counter(json.dumps(item, sort_keys=True) for item in value)


def _subset(left: Any, right: Any) -> bool:
    if isinstance(left, dict) and isinstance(right, dict):
        return all(key in right and right[key] == value for key, value in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return not (_unordered(left) - _unordered(right))
    raise AssertionEvaluationError("subset requires two dictionaries or two lists")


def _evidence_is_empty(value: Any) -> bool:
    """Return whether a dereferenced review artifact contains no evidence."""
    return (
        value is None
        or value == ""
        or (isinstance(value, dict | list | tuple | set) and len(value) == 0)
    )


def _systems_in_evidence(pointer: str, value: Any) -> set[str]:
    """Identify system provenance in one dereferenced evidence artifact."""
    for system in SYSTEMS:
        if pointer == f"/systems/{system}" or pointer.startswith(f"/systems/{system}/"):
            return {system}
    if pointer == "/execution/stimulus_timing" or pointer.startswith(
        "/execution/stimulus_timing/"
    ):
        return set(SYSTEMS)
    if pointer != "/records" and not pointer.startswith("/records/"):
        return set()

    systems: set[str] = set()

    def collect(item: Any) -> None:
        if isinstance(item, dict):
            if item.get("system") in SYSTEMS:
                systems.add(str(item["system"]))
            for child in item.values():
                collect(child)
        elif isinstance(item, list):
            for child in item:
                collect(child)

    collect(value)
    return systems


def _evaluate_review(left: Any, context: dict[str, Any]) -> bool:
    """Validate a human review and every retained evidence reference."""
    if not isinstance(left, dict):
        raise AssertionEvaluationError("reviewed requires a review mapping")
    evidence_refs = left.get("evidence_refs")
    if not isinstance(evidence_refs, list) or not evidence_refs:
        raise AssertionEvaluationError(
            "reviewed evidence_refs must be a non-empty JSON Pointer list"
        )
    referenced_systems: set[str] = set()
    for evidence_ref in evidence_refs:
        if not isinstance(evidence_ref, str) or not evidence_ref:
            raise AssertionEvaluationError(
                "reviewed evidence_refs must contain JSON Pointer strings"
            )
        evidence = _pointer(context, evidence_ref)
        if _evidence_is_empty(evidence):
            raise AssertionEvaluationError(
                f"reviewed evidence reference is empty: {evidence_ref}"
            )
        referenced_systems.update(_systems_in_evidence(evidence_ref, evidence))
    if referenced_systems != set(SYSTEMS):
        raise AssertionEvaluationError(
            "reviewed evidence_refs must reference retained evidence from both systems"
        )
    return (
        left.get("reviewed") is True
        and left.get("pass") is True
        and bool(left.get("reviewer"))
        and bool(left.get("reviewed_at"))
    )


def _evaluate_operator(
    operator: str,
    left: Any,
    right: Any,
    assertion: dict[str, Any],
    context: dict[str, Any],
) -> tuple[bool, str]:
    if operator in {"equals", "ordered_equals"}:
        passed = left == right
    elif operator == "not_equals":
        passed = left != right
    elif operator == "unordered_equals":
        passed = _unordered(left) == _unordered(right)
    elif operator == "contains":
        passed = right in left
    elif operator == "not_contains":
        passed = right not in left
    elif operator == "subset":
        passed = _subset(left, right)
    elif operator == "length_equals":
        passed = len(left) == int(right)
    elif operator == "truthy":
        passed = bool(left)
    elif operator == "falsy":
        passed = not left
    elif operator == "regex":
        passed = re.search(str(right), str(left)) is not None
    elif operator == "numeric_within":
        tolerance = float(assertion.get("tolerance", 0))
        passed = math.isclose(float(left), float(right), rel_tol=0, abs_tol=tolerance)
    elif operator == "delta_lte_ms":
        passed = abs(float(left) - float(right)) <= float(assertion["max_delta_ms"])
    elif operator == "sequence_numeric_within":
        if len(left) != len(right):
            passed = False
        else:
            tolerance = float(assertion.get("tolerance", 0))
            passed = all(
                math.isclose(float(a), float(b), rel_tol=0, abs_tol=tolerance)
                for a, b in zip(left, right, strict=True)
            )
    elif operator == "reviewed":
        passed = _evaluate_review(left, context)
    else:
        raise AssertionEvaluationError(f"Unknown assertion operator: {operator}")
    return passed, f"{operator}: {'pass' if passed else 'fail'}"


def evaluate_assertion(
    assertion: dict[str, Any],
    context: dict[str, Any],
    aliases: dict[str, str],
) -> dict[str, Any]:
    """Evaluate one assertion while retaining resolved, redacted operands."""
    result: dict[str, Any] = {
        "id": assertion["id"],
        "criterion": assertion["criterion"],
        "operator": assertion["operator"],
    }
    try:
        left = resolve_operand(assertion["left"], context, aliases)
        right = None
        if "right" in assertion:
            right = resolve_operand(assertion["right"], context, aliases)
        passed, detail = _evaluate_operator(
            str(assertion["operator"]), left, right, assertion, context
        )
        result.update(
            {"evaluated": True, "passed": passed, "detail": detail, "left": left}
        )
        if "right" in assertion:
            result["right"] = right
    except (AssertionEvaluationError, TypeError, ValueError) as err:
        result.update(
            {
                "evaluated": False,
                "passed": False,
                "detail": f"evaluation error: {type(err).__name__}: {err}",
            }
        )
    return result


def compare_criteria(
    catalog_case: dict[str, Any],
    case_mapping: dict[str, Any],
    context: dict[str, Any],
    aliases: dict[str, str],
) -> dict[str, Any]:
    """Map all machine assertions back to every declared catalog criterion."""
    assertions = [
        evaluate_assertion(item, context, aliases)
        for item in case_mapping.get("assertions", [])
    ]
    criteria: list[dict[str, Any]] = []
    for index, text in enumerate(catalog_case["comparison_criteria"]):
        linked = [item for item in assertions if item["criterion"] == index]
        criteria.append(
            {
                "index": index,
                "text": text,
                "covered": bool(linked),
                "passed": bool(linked) and all(item["passed"] for item in linked),
                "assertions": linked,
            }
        )
    return {
        "criteria": criteria,
        "all_assertions_evaluated": all(
            item.get("evaluated") is True for item in assertions
        ),
        "all_criteria_covered": all(item["covered"] for item in criteria),
        "all_criteria_passed": all(item["passed"] for item in criteria),
    }

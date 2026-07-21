"""Structural release-gate tests for the live golden-master catalog."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

CATALOG_PATH = Path(__file__).parent / "golden_master" / "cases.json"
FEATURE_INVENTORY_PATH = (
    Path(__file__).parent / "golden_master" / "feature_inventory.json"
)
MATRIX_PATH = Path(__file__).parents[1] / "docs" / "PARITY_MATRIX.md"

CASE_ID_PATTERN = re.compile(r"^GM-(?:P[012]-\d{2}|LIVE-\d{2})$")
FEATURE_ID_PATTERN = re.compile(r"^HUB-RL-[A-Z]+-\d{3}$")
SOURCE_ID_PATTERN = re.compile(r"^HUBITAT-[A-Z0-9.-]+$")

REQUIRED_SOURCE_FIELDS = {
    "source_id",
    "publisher",
    "source_type",
    "authoritative",
    "title",
    "locator",
    "version_scope",
}
REQUIRED_FEATURE_FIELDS = {
    "feature_id",
    "category",
    "title",
    "source_refs",
    "case_ids",
}
AUTHORITATIVE_SOURCE_TYPES = {
    "official_documentation",
    "official_feature_page",
    "official_staff_post",
    "pinned_live_inspection",
}

REQUIRED_CASE_FIELDS = {
    "id",
    "covers",
    "title",
    "priority",
    "setup",
    "hubitat_action",
    "ha_action",
    "observations",
    "comparison_criteria",
    "live_evidence",
}
REQUIRED_SETUP_FIELDS = {"shared", "hubitat", "home_assistant"}
REQUIRED_EVIDENCE_FIELDS = {
    "status",
    "hubitat_bundle",
    "home_assistant_bundle",
    "comparison_report",
    "run_metadata",
    "reason",
}


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON keys instead of silently accepting the last value."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _load_json(path: Path) -> dict[str, Any]:
    """Load JSON using only the Python standard library."""
    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
    )


def _load_catalog() -> dict[str, Any]:
    """Load the paired experiment catalog."""
    return _load_json(CATALOG_PATH)


def _load_feature_inventory() -> dict[str, Any]:
    """Load the source-aware feature inventory."""
    return _load_json(FEATURE_INVENTORY_PATH)


def _inventory_case_ids(inventory: dict[str, Any] | None = None) -> set[str]:
    """Compute the expected catalog case IDs from feature mappings."""
    loaded = inventory if inventory is not None else _load_feature_inventory()
    return {
        case_id for feature in loaded["features"] for case_id in feature["case_ids"]
    }


def _assert_nonempty_string_list(value: Any, path: str, minimum: int = 1) -> None:
    """Assert that a field is a concrete list of non-empty instructions."""
    assert isinstance(value, list), f"{path} must be a list"
    assert len(value) >= minimum, f"{path} must contain at least {minimum} item(s)"
    assert all(isinstance(item, str) and item.strip() for item in value), (
        f"{path} items must be non-empty strings"
    )


def test_feature_inventory_has_unique_ids_authoritative_sources_and_case_mappings() -> (
    None
):
    """Every inventoried source feature must have authoritative provenance and cases."""
    inventory = _load_feature_inventory()

    assert inventory["schema_version"] == 1
    assert inventory["inventory_status"] == "coverage-only-unproven"
    assert (
        isinstance(inventory["description"], str) and inventory["description"].strip()
    )

    sources = inventory["sources"]
    assert isinstance(sources, list) and sources
    source_ids = [source.get("source_id") for source in sources]
    duplicate_source_ids = sorted(
        source_id for source_id, count in Counter(source_ids).items() if count > 1
    )
    assert not duplicate_source_ids, (
        f"duplicate authoritative source IDs: {duplicate_source_ids}"
    )

    for source in sources:
        source_id = source.get("source_id", "<missing>")
        assert set(source) == REQUIRED_SOURCE_FIELDS, (
            f"{source_id} source metadata must contain exactly "
            f"{sorted(REQUIRED_SOURCE_FIELDS)}"
        )
        assert isinstance(source_id, str) and SOURCE_ID_PATTERN.fullmatch(source_id)
        assert source["source_type"] in AUTHORITATIVE_SOURCE_TYPES
        assert source["authoritative"] is True
        for field in ("publisher", "title", "locator", "version_scope"):
            assert isinstance(source[field], str) and source[field].strip(), (
                f"{source_id}.{field} must be a non-empty string"
            )

    features = inventory["features"]
    assert isinstance(features, list) and features
    feature_ids = [feature.get("feature_id") for feature in features]
    duplicate_feature_ids = sorted(
        feature_id for feature_id, count in Counter(feature_ids).items() if count > 1
    )
    assert not duplicate_feature_ids, f"duplicate feature IDs: {duplicate_feature_ids}"

    known_source_ids = set(source_ids)
    referenced_source_ids: set[str] = set()
    for feature in features:
        feature_id = feature.get("feature_id", "<missing>")
        assert set(feature) == REQUIRED_FEATURE_FIELDS, (
            f"{feature_id} must contain exactly {sorted(REQUIRED_FEATURE_FIELDS)}"
        )
        assert isinstance(feature_id, str) and FEATURE_ID_PATTERN.fullmatch(feature_id)
        assert isinstance(feature["category"], str) and feature["category"].strip()
        assert isinstance(feature["title"], str) and feature["title"].strip()
        _assert_nonempty_string_list(
            feature["source_refs"], f"{feature_id}.source_refs"
        )
        _assert_nonempty_string_list(feature["case_ids"], f"{feature_id}.case_ids")
        assert len(feature["source_refs"]) == len(set(feature["source_refs"])), (
            f"{feature_id}.source_refs must not contain duplicates"
        )
        assert len(feature["case_ids"]) == len(set(feature["case_ids"])), (
            f"{feature_id}.case_ids must not contain duplicates"
        )
        unknown_sources = sorted(set(feature["source_refs"]) - known_source_ids)
        assert not unknown_sources, (
            f"{feature_id} references unknown sources: {unknown_sources}"
        )
        assert all(
            CASE_ID_PATTERN.fullmatch(case_id) for case_id in feature["case_ids"]
        )
        referenced_source_ids.update(feature["source_refs"])

    unused_sources = sorted(known_source_ids - referenced_source_ids)
    assert not unused_sources, f"unreferenced authoritative sources: {unused_sources}"


def test_catalog_has_expected_schema_and_unique_case_ids() -> None:
    """The catalog must be versioned, unproven, and free of duplicate case IDs."""
    catalog = _load_catalog()

    assert catalog["schema_version"] == 1
    assert catalog["catalog_status"] == "unproven"
    _assert_nonempty_string_list(
        catalog["normalization_rules"], "normalization_rules", minimum=3
    )

    cases = catalog["cases"]
    assert isinstance(cases, list) and cases
    ids = [case["id"] for case in cases]
    duplicates = sorted(case_id for case_id, count in Counter(ids).items() if count > 1)
    assert not duplicates, f"duplicate golden-master case IDs: {duplicates}"
    assert all(CASE_ID_PATTERN.fullmatch(case_id) for case_id in ids)


def test_catalog_covers_every_matrix_row_and_current_live_feature() -> None:
    """Every release-gate row and identified current feature needs a runnable case."""
    catalog = _load_catalog()
    cases = catalog["cases"]
    expected_case_ids = _inventory_case_ids()
    catalog_case_ids = {case["id"] for case in cases}
    covered = Counter(
        coverage_id for case in cases for coverage_id in case.get("covers", [])
    )

    missing_cases = sorted(expected_case_ids - catalog_case_ids)
    unknown_cases = sorted(catalog_case_ids - expected_case_ids)
    assert not missing_cases, (
        f"inventory-mapped cases missing from catalog: {missing_cases}"
    )
    assert not unknown_cases, (
        f"catalog cases missing inventory mappings: {unknown_cases}"
    )

    missing = sorted(expected_case_ids - set(covered))
    unknown = sorted(set(covered) - expected_case_ids)
    assert not missing, f"missing golden-master coverage: {missing}"
    assert not unknown, f"unknown golden-master coverage IDs: {unknown}"
    assert len(cases) == len(expected_case_ids)
    assert all(covered[coverage_id] == 1 for coverage_id in expected_case_ids), (
        "every inventory-mapped case ID must be covered exactly once"
    )


def test_parity_matrix_lists_every_catalog_case_exactly_once() -> None:
    """The human release gate cannot drift from the executable case catalog."""
    matrix = MATRIX_PATH.read_text(encoding="utf-8")
    expected_case_ids = _inventory_case_ids()
    missing = sorted(case_id for case_id in expected_case_ids if case_id not in matrix)
    duplicates = sorted(
        case_id for case_id in expected_case_ids if matrix.count(case_id) != 1
    )
    assert not missing, f"parity matrix is missing case IDs: {missing}"
    assert not duplicates, f"parity matrix case IDs are not one-to-one: {duplicates}"


def test_every_case_is_concrete_and_comparable() -> None:
    """Each experiment needs setup, paired actions, observations, and pass rules."""
    expected_case_ids = _inventory_case_ids()
    for case in _load_catalog()["cases"]:
        case_id = case.get("id", "<missing>")
        missing_fields = REQUIRED_CASE_FIELDS - set(case)
        assert not missing_fields, f"{case_id} missing fields: {sorted(missing_fields)}"

        assert isinstance(case["title"], str) and case["title"].strip()
        expected_priority = "LIVE" if "-LIVE-" in case_id else case_id[3:5]
        assert case["priority"] == expected_priority

        _assert_nonempty_string_list(case["covers"], f"{case_id}.covers")
        assert set(case["covers"]) <= expected_case_ids

        setup = case["setup"]
        assert isinstance(setup, dict), f"{case_id}.setup must be an object"
        assert set(setup) == REQUIRED_SETUP_FIELDS, (
            f"{case_id}.setup must contain exactly {sorted(REQUIRED_SETUP_FIELDS)}"
        )
        for field in sorted(REQUIRED_SETUP_FIELDS):
            _assert_nonempty_string_list(setup[field], f"{case_id}.setup.{field}")

        _assert_nonempty_string_list(
            case["hubitat_action"], f"{case_id}.hubitat_action"
        )
        _assert_nonempty_string_list(case["ha_action"], f"{case_id}.ha_action")
        _assert_nonempty_string_list(
            case["observations"], f"{case_id}.observations", minimum=2
        )
        _assert_nonempty_string_list(
            case["comparison_criteria"], f"{case_id}.comparison_criteria"
        )
        assert all(
            criterion.startswith("PASS iff ")
            for criterion in case["comparison_criteria"]
        ), f"{case_id} criteria must state an exact PASS iff rule"

        literal_criteria = case.get("literal_invariant_criteria", [])
        assert isinstance(literal_criteria, list), (
            f"{case_id}.literal_invariant_criteria must be a list"
        )
        assert all(
            isinstance(index, int)
            and not isinstance(index, bool)
            and 0 <= index < len(case["comparison_criteria"])
            for index in literal_criteria
        ), f"{case_id} literal-invariant criterion indexes must be in range"
        assert len(literal_criteria) == len(set(literal_criteria)), (
            f"{case_id} literal-invariant criterion indexes must be unique"
        )


def test_every_case_uses_atomic_proof_obligations() -> None:
    """Broad feature rows must be decomposed into independently assertable facets."""
    cases = _load_catalog()["cases"]
    criterion_counts = {case["id"]: len(case["comparison_criteria"]) for case in cases}
    case_count = len(cases)
    criterion_count = sum(criterion_counts.values())

    assert all(3 <= count <= 8 for count in criterion_counts.values())
    assert case_count > 0
    assert criterion_count >= case_count * 3


def test_live_evidence_placeholders_remain_explicitly_unproven() -> None:
    """A catalog entry cannot imply live parity before evidence is attached."""
    artifact_fields = {
        "hubitat_bundle",
        "home_assistant_bundle",
        "comparison_report",
        "run_metadata",
    }

    for case in _load_catalog()["cases"]:
        case_id = case["id"]
        evidence = case["live_evidence"]
        assert isinstance(evidence, dict), f"{case_id}.live_evidence must be an object"
        assert set(evidence) == REQUIRED_EVIDENCE_FIELDS
        assert evidence["status"] == "unproven", (
            f"{case_id} must remain unproven until the evidence schema and review gate "
            "are deliberately updated"
        )
        assert all(evidence[field] is None for field in artifact_fields), (
            f"{case_id} has an artifact attached in the placeholder schema"
        )
        assert isinstance(evidence["reason"], str)
        assert evidence["reason"].startswith("UNPROVEN: ")

"""User-facing copy contracts for Room Lighting behavior semantics."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

COMPONENT = Path(__file__).parents[1] / "custom_components" / "room_lighting"


def _strings() -> dict[str, object]:
    return json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))


def test_english_translation_is_byte_identical_to_source_strings() -> None:
    """The checked-in English translation must not drift from strings.json."""
    source = (COMPONENT / "strings.json").read_bytes()
    english = (COMPONENT / "translations" / "en.json").read_bytes()

    assert source == english
    json.loads(source)


@pytest.mark.parametrize("flow", ["config", "options"])
def test_behavior_copy_describes_runtime_scope(flow: str) -> None:
    """Labels and help text distinguish the similarly named behavior options."""
    behavior = _strings()[flow]["step"]["behavior"]
    labels = behavior["data"]
    descriptions = behavior["data_description"]

    assert labels["grace_seconds"] == "Preset Turn Off grace period"
    assert labels["off_transition_seconds"] == ("Preset Turn Off transition duration")
    assert "preset Turn Off table" in descriptions["off_transition_seconds"]
    assert "final hard off" in descriptions["grace_seconds"]

    assert labels["manual_level_override"] == (
        "Manual level changes block motion-based Turn Off"
    )
    assert (
        "prevents only motion-based Turn Off" in descriptions["manual_level_override"]
    )
    assert (
        "other configured Turn Off means remain available"
        in descriptions["manual_level_override"]
    )

    assert labels["adjust_on_profile_change"] == (
        "Apply profile targets while logically Activated"
    )
    assert (
        "only when the room is logically Activated"
        in descriptions["adjust_on_profile_change"]
    )
    assert (
        "while logically off does not activate"
        in descriptions["adjust_on_profile_change"]
    )

    assert "logical Activation is partial" in labels["activate_even_if_partial"]
    assert "logically Activated" in descriptions["activate_even_if_partial"]
    assert "logically off" in labels["turn_off_even_if_partial"]
    assert "vacancy cleanup" in descriptions["turn_off_even_if_partial"]

    assert labels["all_off_entities"] == (
        "Entities that reconcile the room to logically off"
    )
    assert "logical Activated state" in descriptions["all_off_entities"]
    assert "not Turn Off command targeting" in descriptions["all_off_entities"]


@pytest.mark.parametrize("flow", ["config", "options"])
def test_means_and_advanced_copy_describes_edges_and_independent_latches(
    flow: str,
) -> None:
    """Presence, blocker, and trigger copy mirrors their operation boundaries."""
    steps = _strings()[flow]["step"]
    departure = steps["turn_off"]["data_description"]["departure_entities"]
    assert "changes from present to absent" in departure
    assert "only when every selected" in departure

    activation = steps["activation"]
    turn_off = steps["turn_off"]
    assert activation["data"]["do_not_activate"] == "Don't Activate"
    assert turn_off["data"]["do_not_turn_off"] == "Don't Turn Off"
    for description, test_action in (
        (activation["data_description"]["do_not_activate"], "Test Activate"),
        (turn_off["data_description"]["do_not_turn_off"], "Test Turn Off"),
    ):
        assert "automatic" in description
        assert test_action in description
        assert "Activator" not in description

    advanced = steps["advanced"]
    assert advanced["data"]["activation_conditions"] == (
        "Activation blockers (any true condition blocks)"
    )
    assert advanced["data"]["off_conditions"] == (
        "Turn Off blockers (any true condition blocks)"
    )
    assert (
        "If any condition evaluates true"
        in advanced["data_description"]["activation_conditions"]
    )
    assert (
        "If any condition evaluates true"
        in advanced["data_description"]["off_conditions"]
    )

    trigger_labels = {
        key: advanced["data"][key]
        for key in (
            "disable_activation_triggers",
            "enable_activation_triggers",
            "disable_off_triggers",
            "enable_off_triggers",
        )
    }
    assert trigger_labels == {
        "disable_activation_triggers": "Triggers that disable Activation operations",
        "enable_activation_triggers": ("Triggers that re-enable Activation operations"),
        "disable_off_triggers": "Triggers that disable Turn Off operations",
        "enable_off_triggers": "Triggers that re-enable Turn Off operations",
    }
    assert all(
        "only the" in advanced["data_description"][key] for key in trigger_labels
    )


def test_service_yaml_repeats_the_canonical_operation_descriptions() -> None:
    """Service registry copy and translated service copy stay aligned."""
    translated_services = _strings()["services"]
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text(encoding="utf-8"))

    for service in (
        "activate",
        "turn_off",
        "test_activate",
        "test_turn_off",
        "enable",
        "disable",
    ):
        assert (
            services[service]["description"]
            == translated_services[service]["description"]
        )

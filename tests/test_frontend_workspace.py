"""Static contracts for the complete Room Lighting sidebar workspace."""

from pathlib import Path

_PANEL = (
    Path(__file__).parents[1]
    / "custom_components"
    / "room_lighting"
    / "frontend"
    / "room-lighting-panel.js"
)


def test_sidebar_contains_every_required_progressive_section() -> None:
    source = _PANEL.read_text(encoding="utf-8")

    for label in (
        "Overview",
        "Devices and modes",
        "Activation",
        "Turn off",
        "Conditions and overrides",
        "Profiles, periods, capture",
        "Transitions",
        "Activator and indicator",
        "Diagnostics and maintenance",
    ):
        assert label in source

    assert "Open integration settings" not in source
    assert source.count("  renderStatus() {") == 1
    assert "Unsaved changes" in source
    assert "data-clear-paths" in source
    assert "Expert JSON" in source


def test_sidebar_choices_match_runtime_contracts() -> None:
    source = _PANEL.read_text(encoding="utf-8")

    assert '["first", "last"]' in source
    assert '["seconds", "minutes"]' in source
    assert '["last", "activation", "motion", "contact"]' not in source
    assert '["seconds", "minutes", "hours"]' not in source
    assert "Newly added devices start with Act, Off, and Force disabled" in source
    assert "radio-level Zigbee Group Messaging proof" in source
    suggest_area = source.split("async suggestArea()", 1)[1].split(
        "addAreaSuggestions()", 1
    )[0]
    assert 'this.error = "";\n    this.notice = "";' in suggest_area

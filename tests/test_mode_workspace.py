"""Contracts for arbitrary Hubitat-style mode tables and the panel backend."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant

from custom_components.room_lighting.const import PROFILE_MODE_INACTIVE
from custom_components.room_lighting.hubitat_import import (
    LegacyMotionLightingInput,
    map_legacy_motion_lighting,
)
from custom_components.room_lighting.model import normalize_config
from custom_components.room_lighting.panel import (
    apply_entity_scope,
    apply_mode_table,
    build_editor_payload,
    config_revision,
)

from .conftest import ServiceRecorder


def _room_config() -> dict[str, Any]:
    return normalize_config(
        {
            "name": "Living Room",
            "controlled_entities": ["light.lamp", "switch.sconces"],
            "device_settings": {
                "light.lamp": {
                    "activate": True,
                    "turn_off": True,
                    "force": False,
                    "control_as": "color_temp",
                    "target": {
                        "state": "on",
                        "brightness_pct": 100,
                        "color_temp_kelvin": 3500,
                    },
                },
                "switch.sconces": {
                    "activate": True,
                    "turn_off": True,
                    "force": False,
                    "control_as": "switch",
                    "target": {"state": "on"},
                },
            },
            "profile_strategy": "mode",
            "mode_entity": "input_select.home_mode",
            "mode_profiles": {"Day": "day"},
            "profiles": {
                "day": {
                    "name": "Day",
                    "activation_targets": {
                        "light.lamp": {
                            "state": "on",
                            "brightness_pct": 100,
                            "color_temp_kelvin": 3500,
                        },
                        "switch.sconces": {"state": "on"},
                    },
                    "off_targets": {},
                    "device_settings": {
                        "light.lamp": {"activate": True, "turn_off": True},
                        "switch.sconces": {"activate": True, "turn_off": True},
                    },
                    "motion_stay_enabled": True,
                    "motion_stay_seconds": 900,
                }
            },
        }
    )


def _entry(config: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        entry_id="living-room",
        title="Living Room",
        data={},
        options=config,
        runtime_data=None,
    )


def test_editor_discovers_variable_modes_and_marks_unmapped_inactive(
    hass: HomeAssistant,
) -> None:
    config = _room_config()
    hass.states.async_set(
        "input_select.home_mode",
        "Away",
        {"options": ["Away", "Day", "Evening", "Night"]},
    )
    hass.states.async_set("light.lamp", "off", {"friendly_name": "Lamp"})
    hass.states.async_set("switch.sconces", "off", {"friendly_name": "Sconces"})

    payload = build_editor_payload(hass, _entry(config))

    assert [row["mode"] for row in payload["modes"]] == [
        "Away",
        "Day",
        "Evening",
        "Night",
    ]
    assert payload["modes"][0]["current"] is True
    assert payload["modes"][0]["configured"] is False
    assert all(
        not device["activate"] for device in payload["modes"][0]["devices"].values()
    )
    assert payload["modes"][1]["motion_stay_seconds"] == 900


def test_mode_workspace_round_trip_preserves_independent_participation(
    hass: HomeAssistant,
) -> None:
    config = _room_config()
    hass.states.async_set(
        "input_select.home_mode",
        "Day",
        {"options": ["Away", "Day", "Evening", "Night"]},
    )
    payload = build_editor_payload(hass, _entry(config))
    rows = deepcopy(payload["modes"])
    night = next(row for row in rows if row["mode"] == "Night")
    night["configured"] = True
    night["motion_stay_enabled"] = True
    night["motion_stay_seconds"] = 60
    night["devices"]["light.lamp"].update(
        {
            "activate": True,
            "turn_off": True,
            "target": {
                "state": "on",
                "brightness_pct": 1,
                "color_temp_kelvin": 2000,
            },
        }
    )
    night["devices"]["switch.sconces"].update({"activate": False, "turn_off": True})

    updated = apply_mode_table(
        config,
        name="Living Room",
        profile_strategy="mode",
        mode_entity="input_select.home_mode",
        rows=rows,
    )

    night_profile = updated["profiles"][updated["mode_profiles"]["Night"]]
    assert night_profile["device_settings"]["light.lamp"]["activate"] is True
    assert night_profile["device_settings"]["switch.sconces"]["activate"] is False
    assert night_profile["activation_targets"]["light.lamp"] == {
        "state": "on",
        "brightness_pct": 1,
        "color_temp_kelvin": 2000,
    }
    assert night_profile["motion_stay_seconds"] == 60
    assert "Away" not in updated["mode_profiles"]
    assert config_revision(updated) != config_revision(config)


def test_mode_workspace_rejects_unsafe_targets() -> None:
    config = _room_config()
    row = {
        "mode": "Night",
        "configured": True,
        "motion_stay_enabled": True,
        "motion_stay_seconds": 60,
        "contact_stay_enabled": False,
        "contact_stay_seconds": 60,
        "devices": {
            "light.lamp": {
                "activate": True,
                "turn_off": True,
                "force": False,
                "control_as": "rgb",
                "target": {"state": "on", "rgb_color": [999, 0, 0]},
                "off_target": {"state": "off"},
            },
            "switch.sconces": {
                "activate": False,
                "turn_off": True,
                "force": False,
                "control_as": "switch",
                "target": {"state": "on"},
                "off_target": {"state": "off"},
            },
        },
    }

    with pytest.raises(vol.Invalid, match="rgb_color"):
        apply_mode_table(
            config,
            name="Living Room",
            profile_strategy="mode",
            mode_entity="input_select.home_mode",
            rows=[row],
        )


def test_entity_scope_adds_devices_inactive_and_removes_stale_profile_rows() -> None:
    config = _room_config()

    updated = apply_entity_scope(config, ["light.lamp", "fan.ceiling"])

    assert updated["controlled_entities"] == ["light.lamp", "fan.ceiling"]
    assert updated["device_settings"]["fan.ceiling"] == {
        "activate": False,
        "turn_off": False,
        "force": False,
        "control_as": "auto",
        "target": {"state": "on"},
        "off_target": {"state": "off"},
    }
    day = updated["profiles"]["day"]
    assert "switch.sconces" not in day["activation_targets"]
    assert "switch.sconces" not in day["device_settings"]
    assert day["device_settings"].get("fan.ceiling") is None


def test_entity_scope_rejects_non_control_domains() -> None:
    with pytest.raises(vol.Invalid, match="Unsupported controlled entity"):
        apply_entity_scope(_room_config(), ["sensor.temperature"])


def test_editor_lists_supported_scope_candidates(hass: HomeAssistant) -> None:
    hass.states.async_set("light.floor_lamp", "off", {"friendly_name": "Floor lamp"})
    hass.states.async_set("input_boolean.movie_lights", "off")
    hass.states.async_set("sensor.temperature", "72")

    payload = build_editor_payload(hass, _entry(_room_config()))
    candidates = {
        item["entity_id"]: item for item in payload["controlled_entity_options"]
    }

    assert "light.floor_lamp" in candidates
    assert "input_boolean.movie_lights" in candidates
    assert "sensor.temperature" not in candidates
    assert candidates["switch.sconces"]["selected"] is True
    assert candidates["switch.sconces"]["available"] is False


@pytest.mark.asyncio
async def test_unmapped_home_mode_cannot_activate_even_when_forced(
    hass: HomeAssistant,
    make_controller: Any,
    service_recorder: ServiceRecorder,
) -> None:
    controller = make_controller(_room_config())
    hass.states.async_set(
        "input_select.home_mode",
        "Away",
        {"options": ["Away", "Day", "Evening", "Night"]},
    )
    hass.states.async_set("light.lamp", "off")
    hass.states.async_set("switch.sconces", "off")
    service_recorder.register(hass, "light", "turn_on")
    service_recorder.register(hass, "switch", "turn_on")

    assert await controller.async_activate(reason="motion", force=True) is False
    assert service_recorder.calls == []
    assert controller.flags.activated is False
    assert controller.active_profile == PROFILE_MODE_INACTIVE
    assert "no configured" in (controller.flags.last_reason or "").casefold()


def test_live_motion_lighting_shape_maps_every_home_mode_fail_closed() -> None:
    """Living Room census: two targets, three delays, and inactive Away."""
    result = map_legacy_motion_lighting(
        LegacyMotionLightingInput(
            name="Living Room",
            controlled_devices=("lamp", "sconces", "other_off"),
            motion_sensors=("motion_a", "motion_b"),
            mode_entity="input_select.home_mode",
            mode_values=("Away", "Day", "Evening", "Night"),
            mode_targets={
                "Day": {
                    "lamp": {
                        "state": "on",
                        "brightness_pct": 100,
                        "color_temp_kelvin": 3500,
                    },
                    "sconces": {"state": "on"},
                },
                "Evening": {
                    "lamp": {
                        "state": "on",
                        "brightness_pct": 100,
                        "color_temp_kelvin": 3000,
                    },
                    "sconces": {"state": "on"},
                },
                "Night": {
                    "lamp": {
                        "state": "on",
                        "brightness_pct": 1,
                        "color_temp_kelvin": 2000,
                    }
                },
            },
            mode_motion_stay_seconds={
                "Day": 900,
                "Evening": 900,
                "Night": 60,
            },
            turn_off_devices={"other_off": True},
            turn_off_illuminance_sensors=("off_lux",),
            illuminance_above=50,
            additional_motion_off_blockers=("presence",),
            illuminance_sensors=("on_lux",),
            illuminance_below=14,
            manual_off_lockout=True,
            manual_level_override=True,
        ),
        device_entity_map={
            "lamp": "light.lamp",
            "sconces": "switch.sconces",
            "other_off": "switch.other_off",
            "motion_a": "binary_sensor.motion_a",
            "motion_b": "binary_sensor.motion_b",
            "off_lux": "sensor.off_lux",
            "on_lux": "sensor.on_lux",
            "presence": "binary_sensor.presence",
        },
    )
    config = result.config
    away = config["profiles"][config["mode_profiles"]["Away"]]
    night = config["profiles"][config["mode_profiles"]["Night"]]

    assert config["turn_off"]["any_motion_entities"] == []
    assert config["turn_off"]["all_motion_entities"] == [
        "binary_sensor.motion_a",
        "binary_sensor.motion_b",
    ]
    assert away["motion_stay_enabled"] is False
    assert all(not row["activate"] for row in away["device_settings"].values())
    assert night["motion_stay_seconds"] == 60
    assert night["device_settings"]["switch.sconces"]["activate"] is False
    assert config["turn_off"]["illuminance_above"] == 50
    assert config["off_blockers"]["motion_entities"] == ["binary_sensor.presence"]
    assert config["activation_blockers"]["manual_off"] is True
    assert PROFILE_MODE_INACTIVE not in config["profiles"]
    assert result.warnings == ()

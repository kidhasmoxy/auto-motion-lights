"""Configuration and activator-state regression tests."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.components.cover import CoverEntityFeature
from homeassistant.components.light import ColorMode, LightEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import selector

from custom_components.room_lighting import const
from custom_components.room_lighting.config_flow import (
    RoomLightingConfigFlow,
    RoomLightingOptionsFlow,
    _activation_schema,
    _behavior_schema,
    _blocker_schema,
)
from custom_components.room_lighting.controller import RoomLightingController
from custom_components.room_lighting.light import RoomActivatorLight
from custom_components.room_lighting.model import RuntimeFlags, normalize_config

from .conftest import ServiceRecorder


def _schema_fields(schema: Any) -> dict[str, Any]:
    """Index a Voluptuous form schema by its user-facing field key."""
    return {
        str(getattr(marker, "schema", marker)): field_selector
        for marker, field_selector in schema.schema.items()
    }


def _select_values(field_selector: selector.SelectSelector) -> list[str]:
    """Return scalar values from a SelectSelector's option configuration."""
    return [
        option["value"] if isinstance(option, dict) else option
        for option in field_selector.config["options"]
    ]


def test_behavior_schema_accepts_confirmed_group_member_lights() -> None:
    """The GUI can declare membership when a group exposes no entity IDs."""
    validated = _behavior_schema({})(
        {
            const.CONF_ZIGBEE_GROUP_ENTITY: "light.room_group",
            const.CONF_ZIGBEE_GROUP_MEMBERS: ["light.one", "light.two"],
            const.CONF_MANUAL_LEVEL_PHYSICAL_ONLY: True,
        }
    )

    assert validated[const.CONF_ZIGBEE_GROUP_ENTITY] == "light.room_group"
    assert validated[const.CONF_ZIGBEE_GROUP_MEMBERS] == [
        "light.one",
        "light.two",
    ]
    assert validated[const.CONF_MANUAL_LEVEL_PHYSICAL_ONLY] is True


def test_guided_schemas_expose_only_pinned_room_lighting_controls() -> None:
    """Duplicate and unpinned controls stay out of newly rendered forms."""
    activation_fields = _schema_fields(_activation_schema({}))
    activation_blocker_fields = _schema_fields(_blocker_schema({}, turning_off=False))
    off_blocker_fields = _schema_fields(_blocker_schema({}, turning_off=True))
    behavior_fields = _schema_fields(_behavior_schema({}))

    assert const.CONF_CONTACT_CLOSE_ENTITIES not in activation_fields
    assert isinstance(
        activation_fields[const.CONF_TOGGLE_TRIGGERS], selector.TriggerSelector
    )
    assert const.CONF_MANUAL_OFF in activation_blocker_fields
    assert const.CONF_PREEXISTING_ON not in off_blocker_fields
    assert const.CONF_STAYS_PENDING in off_blocker_fields
    assert {
        const.CONF_FORCE_ALL,
        const.CONF_MANUAL_OFF_LOCKOUT,
        const.CONF_BLOCK_WHILE_STAYS_PENDING,
        const.CONF_TRANSITION_MODE,
    }.isdisjoint(behavior_fields)
    assert const.CONF_PRESERVE_PREEXISTING_ON in behavior_fields
    assert const.CONF_USE_TRANSITION_FOR_ACTIVATION in behavior_fields
    assert const.CONF_TRANSITION_SECONDS in behavior_fields
    assert const.CONF_OFF_TRANSITION_SECONDS in behavior_fields
    assert behavior_fields[const.CONF_ALL_OFF_ENTITIES].config["filter"][0][
        "domain"
    ] == ["switch", "input_boolean", "light"]


@pytest.mark.asyncio
async def test_toggle_trigger_schema_and_options_clear_round_trip(
    hass: HomeAssistant,
) -> None:
    """Button-event toggles use native trigger values and can be cleared."""
    trigger = {
        "trigger": "state",
        "entity_id": "input_button.toggle_room",
    }
    validated = _activation_schema({})({const.CONF_TOGGLE_TRIGGERS: [trigger]})
    assert validated[const.CONF_TOGGLE_TRIGGERS] == [
        {
            "platform": "state",
            "entity_id": "input_button.toggle_room",
        }
    ]

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            const.CONF_ACTIVATION: {
                const.CONF_TOGGLE_TRIGGERS: validated[const.CONF_TOGGLE_TRIGGERS]
            }
        }
    )
    saved = await flow.async_step_activation({const.CONF_TOGGLE_TRIGGERS: []})

    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert flow._config[const.CONF_ACTIVATION][const.CONF_TOGGLE_TRIGGERS] == []


@pytest.mark.asyncio
async def test_hidden_legacy_controls_survive_options_edits(
    hass: HomeAssistant,
) -> None:
    """Schema cleanup is non-destructive for entries saved by older builds."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            const.CONF_NAME: "Legacy room",
            const.CONF_ACTIVATION: {
                const.CONF_CONTACT_CLOSE_ENTITIES: ["binary_sensor.patio"],
            },
            const.CONF_OFF_BLOCKERS: {
                const.CONF_PREEXISTING_ON: True,
                const.CONF_STAYS_PENDING: True,
            },
            const.CONF_BEHAVIOR: {
                const.CONF_FORCE_ALL: True,
                const.CONF_MANUAL_OFF_LOCKOUT: True,
                const.CONF_BLOCK_WHILE_STAYS_PENDING: True,
                const.CONF_TRANSITION_MODE: const.TRANSITION_STEPPED,
            },
        }
    )

    await flow.async_step_activation({const.CONF_MOTION_ENTITIES: []})
    await flow.async_step_off_blockers({const.CONF_STAYS_PENDING: False})
    await flow.async_step_behavior({const.CONF_PRESERVE_PREEXISTING_ON: True})

    assert flow._config[const.CONF_ACTIVATION][const.CONF_CONTACT_CLOSE_ENTITIES] == [
        "binary_sensor.patio"
    ]
    assert flow._config[const.CONF_OFF_BLOCKERS][const.CONF_PREEXISTING_ON] is True
    behavior = flow._config[const.CONF_BEHAVIOR]
    assert behavior[const.CONF_FORCE_ALL] is True
    assert behavior[const.CONF_MANUAL_OFF_LOCKOUT] is True
    assert behavior[const.CONF_BLOCK_WHILE_STAYS_PENDING] is True
    assert behavior[const.CONF_TRANSITION_MODE] == const.TRANSITION_STEPPED


@pytest.mark.asyncio
async def test_initial_blocker_steps_reject_incomplete_dependencies(
    hass: HomeAssistant,
) -> None:
    """The creation wizard cannot save inert or ambiguous blocker rows."""
    flow = RoomLightingConfigFlow()
    flow.hass = hass

    activation = await flow.async_step_activation_blockers(
        {
            const.CONF_ILLUMINANCE_ENTITIES: ["sensor.lux"],
            const.CONF_TIME_START: "22:00:00",
            const.CONF_MODE_VALUES: ["Night"],
        }
    )
    assert activation["type"] is FlowResultType.FORM
    assert activation["errors"] == {
        const.CONF_ILLUMINANCE_ABOVE: "illuminance_threshold_required",
        const.CONF_TIME_END: "time_range_pair_required",
        const.CONF_MODE_VALUES: "blocker_mode_entity_required",
    }

    flow._config[const.CONF_MODE_ENTITY] = "input_select.house_mode"
    valid_activation = await flow.async_step_activation_blockers(
        {
            const.CONF_ILLUMINANCE_ENTITIES: ["sensor.lux"],
            const.CONF_ILLUMINANCE_ABOVE_ENTITY: "input_number.max_lux",
            const.CONF_TIME_START: "22:00:00",
            const.CONF_TIME_END: "06:00:00",
            const.CONF_MODE_VALUES: ["Night"],
        }
    )
    assert valid_activation["type"] is FlowResultType.FORM
    assert valid_activation["step_id"] == "turn_off"

    invalid_off = await flow.async_step_off_blockers(
        {
            const.CONF_ILLUMINANCE_ENTITIES: ["sensor.lux"],
            const.CONF_TIME_END: "07:00:00",
        }
    )
    assert invalid_off["errors"] == {
        const.CONF_ILLUMINANCE_BELOW: "illuminance_threshold_required",
        const.CONF_TIME_START: "time_range_pair_required",
    }


@pytest.mark.asyncio
async def test_options_blocker_steps_apply_the_same_validation(
    hass: HomeAssistant,
) -> None:
    """Editing an existing room enforces the creation-wizard invariants."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config({"name": "Existing room"})

    invalid = await flow.async_step_off_blockers(
        {
            const.CONF_ILLUMINANCE_ENTITIES: ["sensor.lux"],
            const.CONF_MODE_VALUES: ["Away"],
        }
    )
    assert invalid["type"] is FlowResultType.FORM
    assert invalid["errors"] == {
        const.CONF_ILLUMINANCE_BELOW: "illuminance_threshold_required",
        const.CONF_MODE_VALUES: "blocker_mode_entity_required",
    }

    flow._config[const.CONF_MODE_ENTITY] = "select.house_mode"
    valid = await flow.async_step_off_blockers(
        {
            const.CONF_ILLUMINANCE_ENTITIES: ["sensor.lux"],
            const.CONF_ILLUMINANCE_BELOW: 0,
            const.CONF_MODE_VALUES: ["Away"],
        }
    )
    assert valid["type"] is FlowResultType.CREATE_ENTRY
    saved = flow._config[const.CONF_OFF_BLOCKERS]
    assert saved[const.CONF_ILLUMINANCE_BELOW] == 0
    assert saved[const.CONF_MODE_VALUES] == ["Away"]


@pytest.mark.asyncio
async def test_guided_mode_means_require_a_mode_entity(
    hass: HomeAssistant,
) -> None:
    """Activation and Turn Off mode values cannot be saved without a source."""
    creation = RoomLightingConfigFlow()
    creation.hass = hass

    invalid_activation = await creation.async_step_activation(
        {const.CONF_MODE_VALUES: ["Night"]}
    )
    assert invalid_activation["errors"] == {
        const.CONF_MODE_VALUES: "means_mode_entity_required"
    }
    invalid_turn_off = await creation.async_step_turn_off(
        {const.CONF_MODE_VALUES: ["Away"]}
    )
    assert invalid_turn_off["errors"] == {
        const.CONF_MODE_VALUES: "means_mode_entity_required"
    }

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    options = TestOptionsFlow()
    options.hass = hass
    options._config = normalize_config({"name": "Existing room"})
    invalid_options_activation = await options.async_step_activation(
        {const.CONF_MODE_VALUES: ["Evening"]}
    )
    invalid_options_off = await options.async_step_turn_off(
        {const.CONF_MODE_VALUES: ["Sleep"]}
    )
    assert invalid_options_activation["errors"] == {
        const.CONF_MODE_VALUES: "means_mode_entity_required"
    }
    assert invalid_options_off["errors"] == {
        const.CONF_MODE_VALUES: "means_mode_entity_required"
    }

    options._config[const.CONF_MODE_ENTITY] = "select.house_mode"
    saved = await options.async_step_activation({const.CONF_MODE_VALUES: ["Evening"]})
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert options._config[const.CONF_ACTIVATION][const.CONF_MODE_VALUES] == ["Evening"]


@pytest.mark.asyncio
async def test_mode_value_forms_use_selected_entity_options_with_safe_fallback(
    hass: HomeAssistant,
) -> None:
    """Means and blocker mode lists use real choices and retain imported values."""
    hass.states.async_set(
        "input_select.house_mode",
        "Day",
        {"options": ["Day", "Night"]},
    )
    flow = RoomLightingConfigFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            const.CONF_MODE_ENTITY: "input_select.house_mode",
            const.CONF_ACTIVATION: {const.CONF_MODE_VALUES: ["Vacation"]},
            const.CONF_TURN_OFF: {const.CONF_MODE_VALUES: ["Vacation"]},
            const.CONF_ACTIVATION_BLOCKERS: {const.CONF_MODE_VALUES: ["Vacation"]},
            const.CONF_OFF_BLOCKERS: {const.CONF_MODE_VALUES: ["Vacation"]},
        }
    )

    for step in (
        flow.async_step_activation,
        flow.async_step_turn_off,
        flow.async_step_activation_blockers,
        flow.async_step_off_blockers,
    ):
        result = await step()
        mode_selector = _schema_fields(result["data_schema"])[const.CONF_MODE_VALUES]
        assert isinstance(mode_selector, selector.SelectSelector)
        assert _select_values(mode_selector) == ["Day", "Night", "Vacation"]
        assert mode_selector.config["multiple"] is True

    hass.states.async_set("input_select.house_mode", "Day")
    fallback = await flow.async_step_activation()
    assert isinstance(
        _schema_fields(fallback["data_schema"])[const.CONF_MODE_VALUES],
        selector.TextSelector,
    )


@pytest.mark.asyncio
async def test_profile_mode_rows_use_selected_entity_options_and_keep_unknowns(
    hass: HomeAssistant,
) -> None:
    """Mode-to-profile rows are dropdowns only when HA exposes real options."""
    hass.states.async_set(
        "select.house_mode",
        "Day",
        {"options": ["Day", "Night"]},
    )
    flow = RoomLightingOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            const.CONF_MODE_ENTITY: "select.house_mode",
            const.CONF_MODE_PROFILES: {"Vacation": "evening"},
            "profiles": {
                "default": {"name": "Default"},
                "evening": {"name": "Evening"},
            },
        }
    )

    result = await flow.async_step_profiles()
    row_selector = _schema_fields(result["data_schema"])["mode_profile_rows"]
    mode_selector = row_selector.config["fields"]["mode"]["selector"]
    assert isinstance(mode_selector, selector.SelectSelector)
    assert _select_values(mode_selector) == ["Day", "Night", "Vacation"]

    hass.states.async_set("select.house_mode", "Day")
    fallback = await flow.async_step_profiles()
    fallback_row_selector = _schema_fields(fallback["data_schema"])["mode_profile_rows"]
    assert isinstance(
        fallback_row_selector.config["fields"]["mode"]["selector"],
        selector.TextSelector,
    )


@pytest.mark.asyncio
async def test_existing_profile_capture_updates_only_the_selected_table(
    hass: HomeAssistant,
) -> None:
    """Available stateful values update narrowly; other profile data survives."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            const.CONF_CONTROLLED_ENTITIES: [
                "light.lamp",
                "switch.unavailable",
                "button.scene",
            ],
            const.CONF_PROFILES: {
                "evening": {
                    "name": "Evening",
                    const.CONF_ACTIVATION_TARGETS: {
                        "light.lamp": {"state": "on", "brightness_pct": 10},
                        "switch.unavailable": {"state": "on"},
                        "button.scene": {"state": "press"},
                    },
                    const.CONF_OFF_TARGETS: {
                        "light.lamp": {"state": "on", "brightness_pct": 5},
                        "switch.unavailable": {"state": "off"},
                        "button.scene": {"state": "ignore"},
                    },
                    const.CONF_DEVICE_SETTINGS: {
                        "light.lamp": {const.CONF_FORCE: True}
                    },
                    "motion_stay_seconds": 321,
                    const.CONF_IMPORT_METADATA: {"source": "test"},
                },
                const.PROFILE_TRANSITION_SOURCE: {
                    "name": "Transition Source (T)",
                    const.CONF_ACTIVATION_TARGETS: {"light.lamp": {"state": "off"}},
                },
            },
        }
    )
    hass.states.async_set(
        "light.lamp",
        "on",
        {"brightness": 128, "supported_color_modes": ["brightness"]},
    )
    hass.states.async_set("switch.unavailable", "unavailable")
    hass.states.async_set("button.scene", "2026-07-20T12:00:00+00:00")
    before = deepcopy(flow._config[const.CONF_PROFILES]["evening"])

    activation = await flow.async_step_profile_capture(
        {
            "profile_key": "evening",
            "profile_capture_table": "activation",
        }
    )

    assert activation["type"] is FlowResultType.CREATE_ENTRY
    profile = flow._config[const.CONF_PROFILES]["evening"]
    assert profile[const.CONF_ACTIVATION_TARGETS] == {
        "light.lamp": {"state": "on", "brightness_pct": 50.2},
        "switch.unavailable": {"state": "on"},
        "button.scene": {"state": "press"},
    }
    assert profile[const.CONF_OFF_TARGETS] == before[const.CONF_OFF_TARGETS]
    for key in (
        const.CONF_DEVICE_SETTINGS,
        "motion_stay_seconds",
        const.CONF_IMPORT_METADATA,
    ):
        assert profile[key] == before[key]

    hass.states.async_set("light.lamp", "off")
    preset_off = await flow.async_step_profile_capture(
        {
            "profile_key": "evening",
            "profile_capture_table": "preset_off",
        }
    )
    assert preset_off["type"] is FlowResultType.CREATE_ENTRY
    assert profile[const.CONF_OFF_TARGETS]["light.lamp"] == {"state": "off"}
    assert profile[const.CONF_ACTIVATION_TARGETS]["light.lamp"] == {
        "state": "on",
        "brightness_pct": 50.2,
    }

    before_forged = deepcopy(profile)
    forged = await flow.async_step_profile_capture(
        {
            "profile_key": "evening",
            "profile_capture_table": "forged_table",
        }
    )
    assert forged["errors"] == {
        "profile_capture_table": "invalid_profile_capture_table"
    }
    assert profile == before_forged

    assert const.PROFILE_TRANSITION_SOURCE not in _select_values(
        _schema_fields((await flow.async_step_profile_capture())["data_schema"])[
            "profile_key"
        ]
    )
    invalid = await flow.async_step_profile_capture(
        {
            "profile_key": const.PROFILE_TRANSITION_SOURCE,
            "profile_capture_table": "activation",
        }
    )
    assert invalid["errors"] == {"profile_key": "invalid_capture_profile"}

    hass.states.async_set("light.lamp", "unavailable")
    unavailable = await flow.async_step_profile_capture(
        {
            "profile_key": "evening",
            "profile_capture_table": "activation",
        }
    )
    assert unavailable["errors"] == {"base": "no_available_capture_devices"}


def test_old_arbitrary_transition_source_is_disabled_until_t_is_captured() -> None:
    """Old profile-to-profile transition settings cannot run as Hubitat T."""
    config = normalize_config(
        {
            const.CONF_SCENE_TRANSITION: {
                const.CONF_ENABLED: True,
                const.CONF_FROM_PROFILE: "old_source",
                const.CONF_TO_PROFILE: "night",
            },
            const.CONF_PROFILES: {
                "old_source": {
                    const.CONF_ACTIVATION_TARGETS: {"light.lamp": {"state": "on"}}
                }
            },
        }
    )

    assert config[const.CONF_SCENE_TRANSITION][const.CONF_ENABLED] is False
    assert (
        config[const.CONF_SCENE_TRANSITION][const.CONF_FROM_PROFILE]
        == const.PROFILE_TRANSITION_SOURCE
    )
    assert config[const.CONF_SCENE_TRANSITION][const.CONF_TO_PROFILE] == "active"


@pytest.mark.asyncio
async def test_transition_source_capture_is_confirmed_reserved_and_required(
    hass: HomeAssistant,
) -> None:
    """Create Transition can use only a separately confirmed captured T table."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            const.CONF_CONTROLLED_ENTITIES: [
                "light.lamp",
                "switch.unavailable",
                "input_button.scene",
            ],
            const.CONF_PROFILES: {
                "night": {
                    "name": "Night",
                    const.CONF_ACTIVATION_TARGETS: {
                        "light.lamp": {"state": "on", "brightness_pct": 10}
                    },
                    "motion_stay_seconds": 900,
                }
            },
        }
    )
    ordinary_profiles = deepcopy(flow._config[const.CONF_PROFILES])
    hass.states.async_set("light.lamp", "on", {"brightness": 64})
    hass.states.async_set("switch.unavailable", "unknown")
    hass.states.async_set("input_button.scene", "2026-07-20T12:00:00+00:00")

    blocked_enable = await flow.async_step_scene_transition(
        {
            const.CONF_ENABLED: True,
            const.CONF_DURATION: 60,
            const.CONF_INTERVAL: 5,
        }
    )
    assert blocked_enable["errors"] == {
        const.CONF_ENABLED: "transition_source_required"
    }

    unconfirmed = await flow.async_step_capture_transition_source(
        {"confirm_transition_source_capture": False}
    )
    assert unconfirmed["errors"] == {"base": "transition_source_confirmation_required"}
    captured = await flow.async_step_capture_transition_source(
        {"confirm_transition_source_capture": True}
    )
    assert captured["type"] is FlowResultType.CREATE_ENTRY
    source = flow._config[const.CONF_PROFILES][const.PROFILE_TRANSITION_SOURCE]
    assert source[const.CONF_ACTIVATION_TARGETS] == {
        "light.lamp": {"state": "on", "brightness_pct": 25.1}
    }
    for key, profile in ordinary_profiles.items():
        assert flow._config[const.CONF_PROFILES][key] == profile
    assert const.PROFILE_TRANSITION_SOURCE not in {
        option["value"] for option in flow._profile_options()
    }

    enabled = await flow.async_step_scene_transition(
        {
            const.CONF_ENABLED: True,
            const.CONF_DURATION: 60,
            const.CONF_INTERVAL: 5,
        }
    )
    assert enabled["type"] is FlowResultType.CREATE_ENTRY
    transition = flow._config[const.CONF_SCENE_TRANSITION]
    assert transition[const.CONF_ENABLED] is True
    assert transition[const.CONF_FROM_PROFILE] == const.PROFILE_TRANSITION_SOURCE
    assert transition[const.CONF_TO_PROFILE] == "active"

    reserved_name = await flow.async_step_capture_profile(
        {
            "profile_name": "Hubitat Transition Source",
            "replace_existing": True,
        }
    )
    assert reserved_name["errors"] == {"base": "reserved_profile"}


@pytest.mark.asyncio
async def test_transition_source_capture_rejects_stale_or_stateless_only_targets(
    hass: HomeAssistant,
) -> None:
    """T capture needs a fresh stateful target from the controlled-device set."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            const.CONF_CONTROLLED_ENTITIES: [
                "switch.unavailable",
                "button.scene",
            ],
            const.CONF_PROFILES: {
                const.PROFILE_TRANSITION_SOURCE: {
                    "name": "Imported T",
                    const.CONF_ACTIVATION_TARGETS: {
                        "light.no_longer_controlled": {"state": "on"}
                    },
                    const.CONF_IMPORT_METADATA: {"source": "hubitat"},
                }
            },
        }
    )
    hass.states.async_set("switch.unavailable", "unavailable")
    hass.states.async_set("button.scene", "2026-07-20T12:00:00+00:00")
    before = deepcopy(
        flow._config[const.CONF_PROFILES][const.PROFILE_TRANSITION_SOURCE]
    )

    result = await flow.async_step_capture_transition_source(
        {"confirm_transition_source_capture": True}
    )

    assert result["errors"] == {"base": "no_available_capture_devices"}
    assert flow._config[const.CONF_PROFILES][const.PROFILE_TRANSITION_SOURCE] == before


@pytest.mark.asyncio
async def test_options_room_cannot_clear_an_in_use_mode_entity(
    hass: HomeAssistant,
) -> None:
    """The room editor cannot strand saved mode-based means or blockers."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            "name": "Existing room",
            const.CONF_MODE_ENTITY: "select.house_mode",
            const.CONF_ACTIVATION: {const.CONF_MODE_VALUES: ["Evening"]},
        }
    )

    result = await flow.async_step_room({const.CONF_NAME: "Existing room"})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {const.CONF_MODE_ENTITY: "mode_entity_in_use"}
    assert flow._config[const.CONF_MODE_ENTITY] == "select.house_mode"


@pytest.mark.asyncio
async def test_light_device_choices_follow_capabilities_and_retain_legacy_values(
    hass: HomeAssistant,
) -> None:
    """Light Type and effect choices reflect metadata without stranding a row."""
    hass.states.async_set(
        "light.lamp",
        "off",
        {
            "supported_color_modes": [
                ColorMode.BRIGHTNESS,
                ColorMode.COLOR_TEMP,
            ],
            "effect_list": ["Pulse", "Rainbow"],
        },
    )
    flow = RoomLightingOptionsFlow()
    flow.hass = hass
    base_row = {
        const.CONF_CONTROL_AS: "auto",
        const.CONF_TARGET: {"state": "on"},
        "off_target": {"state": "off"},
    }

    fields = _schema_fields(flow._device_schema("light.lamp", base_row))
    assert _select_values(fields[const.CONF_CONTROL_AS]) == [
        "auto",
        "switch",
        "dimmer",
        "color_temp",
    ]
    assert "rgb" not in _select_values(fields[const.CONF_CONTROL_AS])
    assert _select_values(fields["target_effect"]) == ["Pulse", "Rainbow"]
    assert const.CONF_FORCE in fields

    legacy_row = {
        const.CONF_CONTROL_AS: "rgb",
        const.CONF_TARGET: {"state": "legacy_on", "effect": "Legacy sparkle"},
        "off_target": {"state": "legacy_off", "effect": "Legacy calm"},
    }
    legacy_fields = _schema_fields(flow._device_schema("light.lamp", legacy_row))
    assert "rgb" in _select_values(legacy_fields[const.CONF_CONTROL_AS])
    assert "legacy_on" in _select_values(legacy_fields["target_state"])
    assert "legacy_off" in _select_values(legacy_fields["off_state"])
    assert _select_values(legacy_fields["target_effect"]) == [
        "Pulse",
        "Rainbow",
        "Legacy sparkle",
        "Legacy calm",
    ]

    hass.states.async_set("light.lamp", "unavailable", {"supported_color_modes": []})
    fallback_fields = _schema_fields(flow._device_schema("light.lamp", base_row))
    assert _select_values(fallback_fields[const.CONF_CONTROL_AS]) == [
        "auto",
        "switch",
        "dimmer",
        "color_temp",
        "rgb",
    ]
    assert isinstance(fallback_fields["target_effect"], selector.TextSelector)


@pytest.mark.asyncio
async def test_cover_device_choices_follow_features_and_retain_existing_row(
    hass: HomeAssistant,
) -> None:
    """Cover state/type dropdowns narrow only when capability data is reliable."""
    hass.states.async_set(
        "cover.blind",
        "open",
        {"supported_features": int(CoverEntityFeature.SET_POSITION)},
    )
    flow = RoomLightingOptionsFlow()
    flow.hass = hass
    supported_row = {
        const.CONF_CONTROL_AS: "auto",
        const.CONF_TARGET: {"state": "position", "position": 30},
        "off_target": {"state": "position", "position": 0},
    }

    fields = _schema_fields(flow._device_schema("cover.blind", supported_row))
    assert _select_values(fields[const.CONF_CONTROL_AS]) == ["auto", "shade"]
    assert _select_values(fields["target_state"]) == ["position", "ignore"]
    assert _select_values(fields["off_state"]) == ["position", "ignore"]

    legacy_row = {
        const.CONF_CONTROL_AS: "blind",
        const.CONF_TARGET: {"state": "tilt", "tilt_position": 40},
        "off_target": {"state": "closed"},
    }
    legacy_fields = _schema_fields(flow._device_schema("cover.blind", legacy_row))
    assert _select_values(legacy_fields[const.CONF_CONTROL_AS]) == [
        "auto",
        "shade",
        "blind",
    ]
    assert "tilt" in _select_values(legacy_fields["target_state"])
    assert "closed" in _select_values(legacy_fields["off_state"])

    hass.states.async_set("cover.blind", "open")
    fallback_fields = _schema_fields(flow._device_schema("cover.blind", supported_row))
    assert _select_values(fallback_fields[const.CONF_CONTROL_AS]) == [
        "auto",
        "shade",
        "blind",
    ]
    assert _select_values(fallback_fields["target_state"]) == [
        "open",
        "closed",
        "position",
        "tilt",
        "ignore",
    ]


@pytest.mark.asyncio
async def test_options_day_groups_are_named_reusable_and_period_selectable(
    hass: HomeAssistant,
) -> None:
    """Day-group CRUD uses stable IDs and periods can select several groups."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            "name": "Scheduled room",
            "profiles": {
                "default": {"name": "Default"},
                "morning": {"name": "Morning"},
            },
        }
    )

    added = await flow.async_step_day_group_add(
        {
            "day_group_name": "Work Days",
            "day_group_weekdays": ["mon", "tue", "wed", "thu", "fri"],
        }
    )
    assert added["type"] is FlowResultType.CREATE_ENTRY
    assert flow._config[const.CONF_DAY_GROUPS] == {
        "work_days": {
            "name": "Work Days",
            "weekdays": ["mon", "tue", "wed", "thu", "fri"],
        }
    }

    added = await flow.async_step_day_group_add(
        {
            "day_group_name": "Weekend",
            "day_group_weekdays": ["sat", "sun"],
        }
    )
    assert added["type"] is FlowResultType.CREATE_ENTRY

    period = await flow.async_step_period_add(
        {
            "period_name": "Morning window",
            "period_start": "06:30:00",
            "period_day_groups": ["work_days", "weekend"],
            "period_weekdays": [],
            "period_profile": "morning",
        }
    )
    assert period["type"] is FlowResultType.CREATE_ENTRY
    assert flow._config[const.CONF_PERIODS] == [
        {
            "name": "Morning window",
            "start": "06:30:00",
            const.CONF_PERIOD_START_EVENT: "time",
            const.CONF_PERIOD_START_OFFSET: 0.0,
            const.CONF_PERIOD_DAY_GROUPS: ["work_days", "weekend"],
            "weekdays": [],
            "profile": "morning",
        }
    ]

    flow._day_group_id = "work_days"
    renamed = await flow.async_step_day_group_edit_settings(
        {
            "day_group_name": "Business Days",
            "day_group_weekdays": ["mon", "tue", "wed", "thu", "fri"],
        }
    )
    assert renamed["type"] is FlowResultType.CREATE_ENTRY
    assert "work_days" in flow._config[const.CONF_DAY_GROUPS]
    assert flow._config[const.CONF_DAY_GROUPS]["work_days"]["name"] == "Business Days"
    assert flow._config[const.CONF_PERIODS][0][const.CONF_PERIOD_DAY_GROUPS] == [
        "work_days",
        "weekend",
    ]

    blocked_delete = await flow.async_step_day_group_delete(
        {"day_group_id": "work_days"}
    )
    assert blocked_delete["type"] is FlowResultType.FORM
    assert blocked_delete["errors"] == {"base": "day_group_in_use"}


@pytest.mark.asyncio
async def test_numeric_activation_targets_require_and_save_fixed_fallbacks(
    hass: HomeAssistant,
) -> None:
    """Base and profile rows save live numeric sources only with safe fallbacks."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            "controlled_entities": ["light.lamp"],
            "profiles": {
                "default": {"name": "Default"},
                "night": {"name": "Night"},
            },
        }
    )
    flow._device_entity = "light.lamp"
    missing_fallback = await flow.async_step_device_settings(
        {
            const.CONF_ACTIVATE: True,
            const.CONF_TURN_OFF: True,
            const.CONF_FORCE: False,
            const.CONF_CONTROL_AS: "auto",
            "capture_current": False,
            "target_state": "on",
            "target_brightness_pct_entity": "sensor.room_level",
            "off_state": "off",
        }
    )
    assert missing_fallback["type"] is FlowResultType.FORM
    assert missing_fallback["errors"] == {
        "target_brightness_pct": "dynamic_target_fallback_required"
    }

    base_values = {
        const.CONF_ACTIVATE: True,
        const.CONF_TURN_OFF: True,
        const.CONF_FORCE: False,
        const.CONF_CONTROL_AS: "auto",
        "capture_current": False,
        "target_state": "on",
        "target_brightness_pct": 55,
        "target_brightness_pct_entity": "sensor.room_level",
        "target_color_temp_kelvin": 3000,
        "target_color_temp_kelvin_entity": "input_number.room_kelvin",
        "off_state": "off",
    }
    saved = await flow.async_step_device_settings(base_values)
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert flow._config[const.CONF_DEVICE_SETTINGS]["light.lamp"][
        const.CONF_TARGET
    ] == {
        "state": "on",
        "brightness_pct": 55,
        const.CONF_BRIGHTNESS_PCT_ENTITY: "sensor.room_level",
        "color_temp_kelvin": 3000,
        const.CONF_COLOR_TEMP_KELVIN_ENTITY: "input_number.room_kelvin",
    }

    flow._profile_key = "night"
    profile_values = dict(base_values)
    profile_values["target_brightness_pct"] = 25
    profile_values["target_brightness_pct_entity"] = "number.night_level"
    profile_saved = await flow.async_step_profile_device_settings(profile_values)
    assert profile_saved["type"] is FlowResultType.CREATE_ENTRY
    assert (
        flow._config[const.CONF_PROFILES]["night"][const.CONF_ACTIVATION_TARGETS][
            "light.lamp"
        ][const.CONF_BRIGHTNESS_PCT_ENTITY]
        == "number.night_level"
    )


@pytest.mark.asyncio
async def test_cover_rows_reject_incomplete_and_incompatible_targets(
    hass: HomeAssistant,
) -> None:
    """Cover rows require matching values and never save shade tilt targets."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            "controlled_entities": ["cover.blind"],
            "device_settings": {
                "cover.blind": {
                    "activate": True,
                    "turn_off": True,
                    "force": False,
                    "control_as": "auto",
                    "target": {"state": "open"},
                    "off_target": {"state": "closed"},
                }
            },
            "profiles": {
                "default": {"name": "Default"},
                "night": {"name": "Night"},
            },
        }
    )
    flow._device_entity = "cover.blind"
    original = deepcopy(flow._config[const.CONF_DEVICE_SETTINGS]["cover.blind"])
    common = {
        const.CONF_ACTIVATE: True,
        const.CONF_TURN_OFF: True,
        const.CONF_FORCE: False,
        "capture_current": False,
        "off_state": "closed",
    }

    shade_tilt = await flow.async_step_device_settings(
        {
            **common,
            const.CONF_CONTROL_AS: "shade",
            "target_state": "tilt",
            "target_tilt_position": 50,
        }
    )
    assert shade_tilt["errors"] == {"target_state": "shade_tilt_not_supported"}
    assert flow._config[const.CONF_DEVICE_SETTINGS]["cover.blind"] == original

    missing_position = await flow.async_step_device_settings(
        {
            **common,
            const.CONF_CONTROL_AS: "blind",
            "target_state": "position",
        }
    )
    assert missing_position["errors"] == {"target_position": "cover_position_required"}

    missing_off_tilt = await flow.async_step_device_settings(
        {
            **common,
            const.CONF_CONTROL_AS: "blind",
            "target_state": "open",
            "off_state": "tilt",
        }
    )
    assert missing_off_tilt["errors"] == {"off_tilt_position": "cover_tilt_required"}

    saved = await flow.async_step_device_settings(
        {
            **common,
            const.CONF_CONTROL_AS: "blind",
            "target_state": "position",
            "target_position": 0,
            "off_state": "position",
            "off_position": 0,
        }
    )
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    row = flow._config[const.CONF_DEVICE_SETTINGS]["cover.blind"]
    assert row[const.CONF_TARGET] == {"state": "position", "position": 0}
    assert row["off_target"] == {"state": "position", "position": 0}

    flow._profile_key = "night"
    invalid_profile = await flow.async_step_profile_device_settings(
        {
            **common,
            const.CONF_CONTROL_AS: "shade",
            "target_state": "tilt",
            "target_tilt_position": 25,
        }
    )
    assert invalid_profile["errors"] == {"target_state": "shade_tilt_not_supported"}
    assert (
        "cover.blind"
        not in flow._config[const.CONF_PROFILES]["night"][const.CONF_ACTIVATION_TARGETS]
    )

    hass.states.async_set("cover.blind", "open", {"current_tilt_position": 42})
    captured_shade = await flow.async_step_device_settings(
        {
            **common,
            const.CONF_CONTROL_AS: "shade",
            "capture_current": True,
        }
    )
    assert captured_shade["errors"] == {
        const.CONF_CONTROL_AS: "shade_tilt_not_supported"
    }
    assert flow._config[const.CONF_DEVICE_SETTINGS]["cover.blind"] == row


@pytest.mark.asyncio
async def test_period_flow_saves_solar_basis_offset_and_rejects_collision(
    hass: HomeAssistant,
) -> None:
    """Solar starts use explicit keys and collide only with the same schedule."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            "profiles": {
                "default": {"name": "Default"},
                "morning": {"name": "Morning"},
            }
        }
    )
    legacy_values = flow._period_form_values(
        {"start": "07:15:00", "weekdays": ["mon"], "profile": "morning"}
    )
    assert legacy_values["period_start"] == "07:15:00"
    assert legacy_values["period_start_event"] == "time"
    assert legacy_values["period_start_offset_seconds"] == 0
    solar = {
        "period_name": "Before sunrise",
        "period_start_event": "sunrise",
        "period_start_offset_seconds": -1800,
        "period_weekdays": ["mon"],
        "period_profile": "morning",
    }
    saved = await flow.async_step_period_add(solar)
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert flow._config[const.CONF_PERIODS][0] == {
        "name": "Before sunrise",
        "start": "00:00:00",
        const.CONF_PERIOD_START_EVENT: "sunrise",
        const.CONF_PERIOD_START_OFFSET: -1800.0,
        const.CONF_PERIOD_DAY_GROUPS: [],
        "weekdays": ["mon"],
        "profile": "morning",
    }

    collision = await flow.async_step_period_add(
        {**solar, "period_name": "Same boundary"}
    )
    assert collision["type"] is FlowResultType.FORM
    assert collision["errors"] == {"base": "period_schedule_conflict"}


def test_fixed_period_collision_accounts_for_offset_crossing_midnight() -> None:
    """Equivalent boundaries conflict even when their selected days differ."""
    config = normalize_config(
        {
            "periods": [
                {
                    "start": "00:30:00",
                    const.CONF_PERIOD_START_EVENT: "time",
                    const.CONF_PERIOD_START_OFFSET: -3600,
                    "weekdays": ["mon"],
                },
                {
                    "start": "23:30:00",
                    const.CONF_PERIOD_START_EVENT: "time",
                    const.CONF_PERIOD_START_OFFSET: 0,
                    "weekdays": ["sun"],
                },
            ]
        }
    )

    assert RoomLightingOptionsFlow._period_schedule_has_conflict(config) is True


@pytest.mark.asyncio
async def test_day_group_edit_rejects_new_period_collision(
    hass: HomeAssistant,
) -> None:
    """Changing shared weekdays cannot silently make same-time rows ambiguous."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            "day_groups": {
                "weekdays": {"name": "Weekdays", "weekdays": ["mon"]},
                "weekend": {"name": "Weekend", "weekdays": ["sat"]},
            },
            "periods": [
                {
                    "start": "08:00:00",
                    "day_group_ids": ["weekdays"],
                    "weekdays": [],
                    "profile": "default",
                },
                {
                    "start": "08:00:00",
                    "day_group_ids": ["weekend"],
                    "weekdays": [],
                    "profile": "default",
                },
            ],
        }
    )
    flow._day_group_id = "weekend"

    result = await flow.async_step_day_group_edit_settings(
        {"day_group_name": "Weekend", "day_group_weekdays": ["mon", "sat"]}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "day_group_period_conflict"}
    assert flow._config[const.CONF_DAY_GROUPS]["weekend"]["weekdays"] == ["sat"]


@pytest.mark.asyncio
async def test_replacing_capture_updates_only_activation_targets(
    hass: HomeAssistant,
) -> None:
    """Re-capture never resets a profile's independent settings."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    config = normalize_config(
        {
            "name": "Profile room",
            "controlled_entities": ["light.lamp", "switch.accent"],
            "device_settings": {
                "light.lamp": {
                    "target": {"state": "on", "brightness_pct": 80},
                    "off_target": {"state": "off"},
                },
                "switch.accent": {
                    "target": {"state": "on"},
                    "off_target": {"state": "off"},
                },
            },
            "profiles": {
                "movie": {
                    "name": "Original Movie Label",
                    "activation_targets": {
                        "light.lamp": {"state": "on", "brightness_pct": 5},
                        "light.removed": {"state": "on"},
                    },
                    "off_targets": {
                        "light.lamp": {"state": "on", "brightness_pct": 2},
                        "light.legacy": {"state": "off"},
                    },
                    "device_settings": {
                        "light.lamp": {
                            "activate": False,
                            "turn_off": True,
                            "force": True,
                            "control_as": "rgb",
                        }
                    },
                    "motion_stay_seconds": 901,
                    "contact_stay_seconds": 902,
                    "import_metadata": {"source": "Hubitat", "app_id": 25},
                }
            },
        }
    )
    prior = deepcopy(config[const.CONF_PROFILES]["movie"])
    hass.states.async_set(
        "light.lamp",
        "on",
        {
            "brightness": 128,
            "color_mode": "rgb",
            "rgb_color": (10, 20, 30),
        },
    )
    hass.states.async_set("switch.accent", "off")

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = config
    result = await flow.async_step_capture_profile(
        {"profile_name": "MOVIE", "replace_existing": True}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    replaced = flow._config[const.CONF_PROFILES]["movie"]
    assert replaced[const.CONF_ACTIVATION_TARGETS] == {
        "light.lamp": {
            "state": "on",
            "brightness_pct": 50.2,
            "rgb_color": [10, 20, 30],
        },
        "switch.accent": {"state": "off"},
    }
    for key, value in prior.items():
        if key != const.CONF_ACTIVATION_TARGETS:
            assert replaced[key] == value


@pytest.mark.asyncio
async def test_activator_forwards_and_persists_every_light_command_family(
    hass: HomeAssistant,
    service_recorder: ServiceRecorder,
) -> None:
    """The virtual light reports its forwarded level, color, and effect state."""
    config = normalize_config(
        {
            "name": "Activator room",
            "controlled_entities": ["light.lamp"],
            "device_settings": {
                "light.lamp": {
                    "target": {"state": "on"},
                    "off_target": {"state": "off"},
                }
            },
            "behavior": {"create_activator": True},
        }
    )
    controller = RoomLightingController(
        hass, SimpleNamespace(entry_id="activator-room"), config
    )
    entity = RoomActivatorLight(SimpleNamespace(entry_id="activator-room"), controller)
    service_recorder.register(hass, "light", "turn_on", "turn_off")
    hass.states.async_set(
        "light.lamp",
        "off",
        {
            "supported_color_modes": ["hs"],
            "supported_features": int(LightEntityFeature.EFFECT),
            "effect_list": ["rainbow"],
        },
    )

    await entity.async_turn_on(
        brightness=64,
        hs_color=(210.5, 72.0),
        effect="rainbow",
    )
    assert dict(service_recorder.calls[-1].data) == {
        "entity_id": "light.lamp",
        "brightness_pct": 25.1,
        "hs_color": (210.5, 72.0),
        "effect": "rainbow",
    }
    assert entity.is_on is True
    assert entity.brightness == 64
    assert entity.color_mode is ColorMode.HS
    assert entity.hs_color == (210.5, 72.0)
    assert entity.rgb_color is None
    assert entity.xy_color is None
    assert entity.color_temp_kelvin is None
    assert entity.effect == "rainbow"
    assert entity.supported_features & LightEntityFeature.EFFECT
    assert entity.supported_features & LightEntityFeature.TRANSITION
    assert {ColorMode.HS, ColorMode.XY} <= entity.supported_color_modes

    await entity.async_turn_on(xy_color=(0.25, 0.4))
    assert entity.color_mode is ColorMode.XY
    assert entity.xy_color == (0.25, 0.4)
    assert entity.hs_color is None
    assert entity.rgb_color is None
    assert entity.color_temp_kelvin is None

    await entity.async_turn_on(color_temp_kelvin=3200)
    assert entity.color_mode is ColorMode.COLOR_TEMP
    assert entity.color_temp_kelvin == 3200
    assert entity.xy_color is None

    await entity.async_turn_on(rgb_color=(1, 2, 3))
    assert entity.color_mode is ColorMode.RGB
    assert entity.rgb_color == (1, 2, 3)
    assert entity.color_temp_kelvin is None
    assert entity.brightness == 64
    assert entity.effect == "rainbow"

    restored = RuntimeFlags.from_dict(controller.flags.as_dict())
    assert restored.activator_brightness == 64
    assert restored.activator_color_mode == "rgb"
    assert restored.activator_rgb_color == [1, 2, 3]
    assert restored.activator_effect == "rainbow"

    await entity.async_turn_off()
    assert entity.is_on is False
    assert entity.brightness == 64
    assert entity.rgb_color == (1, 2, 3)

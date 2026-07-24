"""Native Home Assistant configuration-flow contract tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.room_lighting import const
from custom_components.room_lighting.config_flow import (
    RoomLightingConfigFlow,
    RoomLightingOptionsFlow,
    RoomSubentryFlowHandler,
    _advanced_errors,
    _advanced_schema,
    _behavior_schema,
    _devices_schema,
    _room_schema,
    _turn_off_schema,
)
from custom_components.room_lighting.model import normalize_config

_DISABLE_ACTIVATION = {
    "trigger": "state",
    "entity_id": "binary_sensor.pause",
    "to": "on",
}
_ENABLE_ACTIVATION = {
    "trigger": "state",
    "entity_id": "binary_sensor.pause",
    "to": "off",
}
_DISABLE_OFF = {
    "trigger": "state",
    "entity_id": "binary_sensor.disable_off",
    "to": "on",
}
_ENABLE_OFF = {
    "trigger": "state",
    "entity_id": "binary_sensor.disable_off",
    "to": "off",
}


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (
            {const.CONF_DISABLE_ACTIVATION_TRIGGERS: [_DISABLE_ACTIVATION]},
            {const.CONF_ENABLE_ACTIVATION_TRIGGERS: ("activation_reenable_required")},
        ),
        (
            {const.CONF_DISABLE_OFF_TRIGGERS: [_DISABLE_OFF]},
            {const.CONF_ENABLE_OFF_TRIGGERS: "off_reenable_required"},
        ),
        (
            {
                const.CONF_DISABLE_ACTIVATION_TRIGGERS: [_DISABLE_ACTIVATION],
                const.CONF_ENABLE_ACTIVATION_TRIGGERS: [_ENABLE_ACTIVATION],
                const.CONF_DISABLE_OFF_TRIGGERS: [_DISABLE_OFF],
                const.CONF_ENABLE_OFF_TRIGGERS: [_ENABLE_OFF],
            },
            {},
        ),
    ],
)
def test_advanced_validation_requires_latch_recovery_triggers(
    values: dict[str, object], expected: dict[str, str]
) -> None:
    """Every event latch must have an explicit recovery event."""
    assert _advanced_errors(values) == expected


def test_advanced_schema_accepts_native_condition_and_trigger_shapes() -> None:
    """HA ConditionSelector and TriggerSelector values survive schema validation."""
    submitted = {
        const.CONF_ACTIVATION_CONDITIONS: [
            {
                "condition": "state",
                "entity_id": "input_boolean.block",
                "state": "on",
            }
        ],
        const.CONF_DISABLE_ACTIVATION_TRIGGERS: [_DISABLE_ACTIVATION],
        const.CONF_ENABLE_ACTIVATION_TRIGGERS: [_ENABLE_ACTIVATION],
    }

    validated = _advanced_schema({})(submitted)
    assert validated[const.CONF_ACTIVATION_CONDITIONS] == [
        {
            "condition": "state",
            "entity_id": ["input_boolean.block"],
            "state": "on",
            "match": "all",
        }
    ]
    assert validated[const.CONF_DISABLE_ACTIVATION_TRIGGERS] == [
        {
            "platform": "state",
            "entity_id": "binary_sensor.pause",
            "to": "on",
        }
    ]
    assert validated[const.CONF_ENABLE_ACTIVATION_TRIGGERS] == [
        {
            "platform": "state",
            "entity_id": "binary_sensor.pause",
            "to": "off",
        }
    ]


@pytest.mark.asyncio
async def test_config_flow_surfaces_pair_error_and_saves_valid_advanced_data(
    hass: HomeAssistant,
) -> None:
    """The actual flow blocks an orphaned latch and accepts a paired one."""
    flow = RoomLightingConfigFlow()
    flow.hass = hass
    invalid = await flow.async_step_advanced(
        {const.CONF_DISABLE_ACTIVATION_TRIGGERS: [_DISABLE_ACTIVATION]}
    )
    assert invalid["type"] is FlowResultType.FORM
    assert invalid["errors"] == {
        const.CONF_ENABLE_ACTIVATION_TRIGGERS: "activation_reenable_required"
    }

    valid = await flow.async_step_advanced(
        {
            const.CONF_DISABLE_ACTIVATION_TRIGGERS: [_DISABLE_ACTIVATION],
            const.CONF_ENABLE_ACTIVATION_TRIGGERS: [_ENABLE_ACTIVATION],
        }
    )
    assert valid["type"] is FlowResultType.CREATE_ENTRY
    advanced = valid["options"][const.CONF_ADVANCED]
    assert advanced[const.CONF_DISABLE_ACTIVATION_TRIGGERS] == [_DISABLE_ACTIVATION]
    assert advanced[const.CONF_ENABLE_ACTIVATION_TRIGGERS] == [_ENABLE_ACTIVATION]


def test_every_behavior_field_has_config_and_options_translation() -> None:
    """No behavior control silently renders as a raw key in either workflow."""
    component = Path(__file__).parents[1] / "custom_components" / const.DOMAIN
    schema_keys = {
        str(getattr(marker, "schema", marker)) for marker in _behavior_schema({}).schema
    }

    for relative in (Path("strings.json"), Path("translations/en.json")):
        payload = json.loads((component / relative).read_text(encoding="utf-8"))
        assert schema_keys <= set(payload["config"]["step"]["behavior"]["data"])
        assert schema_keys <= set(payload["options"]["step"]["behavior"]["data"])


def test_optional_current_values_are_suggestions_and_can_be_cleared() -> None:
    """Existing optional selectors prefill the form without becoming defaults."""
    room = _room_schema(
        {
            const.CONF_NAME: "Kitchen",
            const.CONF_AREA_ID: ["kitchen"],
            const.CONF_MODE_ENTITY: "input_select.house_mode",
        }
    )
    markers = {str(getattr(marker, "schema", marker)): marker for marker in room.schema}
    assert markers[const.CONF_AREA_ID].description == {"suggested_value": ["kitchen"]}
    assert markers[const.CONF_MODE_ENTITY].description == {
        "suggested_value": "input_select.house_mode"
    }
    validated_room = room({const.CONF_NAME: "Kitchen"})
    assert const.CONF_AREA_ID not in validated_room
    assert const.CONF_MODE_ENTITY not in validated_room

    turn_off = _turn_off_schema(
        {
            const.CONF_TIME: "22:00:00",
            const.CONF_ELAPSED_ENTITY: "input_number.room_timeout",
        }
    )
    assert turn_off({}) == {}

    behavior = _behavior_schema(
        {
            const.CONF_ZIGBEE_GROUP_ENTITY: "light.kitchen_group",
            const.CONF_OFF_TRANSITION_STOP_ENTITY: "input_boolean.stop_fade",
        }
    )
    validated_behavior = behavior({})
    assert const.CONF_ZIGBEE_GROUP_ENTITY not in validated_behavior
    assert const.CONF_OFF_TRANSITION_STOP_ENTITY not in validated_behavior


@pytest.mark.asyncio
async def test_user_creation_is_one_workspace_confirmation(
    hass: HomeAssistant,
) -> None:
    """Initial setup creates only the singleton application workspace."""
    flow = RoomLightingConfigFlow()
    flow.hass = hass

    form = await flow.async_step_user()
    result = await flow.async_step_user({"create_workspace": True})

    assert form["type"] is FlowResultType.FORM
    assert form["step_id"] == "user"
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == const.NAME
    assert result["data"] == {
        const.CONF_ENTRY_KIND: const.CONFIG_ENTRY_KIND_ROOT,
        const.CONF_GLOBAL_SETTINGS: {},
    }
    assert result["options"] == {}


@pytest.mark.asyncio
async def test_obsolete_panel_config_flow_source_is_rejected(
    hass: HomeAssistant,
) -> None:
    """The panel creates supported config subentries, not config entries."""
    flow = RoomLightingConfigFlow()
    flow.hass = hass

    result = await flow.async_step_panel({const.CONF_NAME: "Kitchen"})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "panel_uses_subentries"


@pytest.mark.asyncio
async def test_room_subentry_flow_creates_inert_stable_room_data(
    hass: HomeAssistant,
) -> None:
    """Supported HA subentry creation stores a stable ID and no armed scope."""
    flow = RoomSubentryFlowHandler()
    flow.hass = hass
    flow.context = {"source": "user"}

    form = await flow.async_step_user()
    result = await flow.async_step_user(
        {const.CONF_NAME: "Kitchen", const.CONF_AREA_ID: ["kitchen"]}
    )

    assert form["type"] is FlowResultType.FORM
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kitchen"
    assert result["unique_id"] == result["data"]["room_id"]
    config = normalize_config(result["data"])
    assert config[const.CONF_NAME] == "Kitchen"
    assert config[const.CONF_AREA_ID] == ["kitchen"]
    assert config[const.CONF_CONTROLLED_ENTITIES] == []


def test_toggle_helpers_are_available_in_controlled_and_transition_selectors() -> None:
    """Both device selection and transition stopping expose input booleans."""
    controlled_selector = next(iter(_devices_schema({}).schema.values()))
    assert "input_boolean" in controlled_selector.config["filter"][0]["domain"]

    flow = RoomLightingOptionsFlow()
    flow._config = normalize_config(
        {
            "profiles": {
                "default": {"name": "Default"},
                "evening": {"name": "Evening"},
            }
        }
    )
    schema = flow._scene_transition_schema(flow._config[const.CONF_SCENE_TRANSITION])
    selectors = {
        str(getattr(marker, "schema", marker)): value
        for marker, value in schema.schema.items()
    }
    assert const.CONF_FROM_PROFILE not in selectors
    assert const.CONF_TO_PROFILE not in selectors
    assert selectors[const.CONF_STOP_ENTITY].config["filter"][0]["domain"] == [
        "switch",
        "input_boolean",
    ]


@pytest.mark.asyncio
async def test_scene_transition_stop_helper_can_be_cleared(
    hass: HomeAssistant,
) -> None:
    """Omitting a cleared single-entity selector removes its saved value."""

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, object]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = normalize_config(
        {
            const.CONF_SCENE_TRANSITION: {
                const.CONF_ENABLED: False,
                const.CONF_STOP_ENTITY: "input_boolean.stop_transition",
            }
        }
    )
    saved = await flow.async_step_scene_transition({const.CONF_ENABLED: False})
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert flow._config[const.CONF_SCENE_TRANSITION][const.CONF_STOP_ENTITY] is None
    assert flow._config[const.CONF_SCENE_TRANSITION][const.CONF_TO_PROFILE] == "active"


def test_new_validation_messages_exist_in_both_translation_trees() -> None:
    """Every new safety error has identical config/options English coverage."""
    component = Path(__file__).parents[1] / "custom_components" / const.DOMAIN
    strings = (component / "strings.json").read_bytes()
    english = (component / "translations" / "en.json").read_bytes()
    assert strings == english
    payload = json.loads(strings)

    for section in ("config", "options"):
        assert {
            "means_mode_entity_required",
            "unsupported_entity_mapping",
            "unknown_entity_mapping",
            "unknown_mode_mapping",
        } <= set(payload[section]["error"])
    assert {
        "shade_tilt_not_supported",
        "cover_position_required",
        "cover_tilt_required",
    } <= set(payload["options"]["error"])

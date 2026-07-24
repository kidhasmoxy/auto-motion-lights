"""End-to-end config-flow tests for safe Hubitat imports."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.room_lighting import const
from custom_components.room_lighting.config_flow import (
    RoomLightingConfigFlow,
    RoomLightingOptionsFlow,
)
from custom_components.room_lighting.controller import RoomLightingController
from custom_components.room_lighting.model import normalize_config

from .conftest import MemoryStore


def _setting(
    name: str,
    value: object,
    setting_type: str = "enum",
    *,
    multiple: bool = False,
    device_list: object = None,
) -> dict[str, object]:
    return {
        "name": name,
        "type": setting_type,
        "value": value,
        "multiple": multiple,
        "deviceList": device_list,
    }


def _export(
    *,
    app_id: str = "45",
    app_type: str = "Room Lights",
    settings: list[dict[str, object]] | None = None,
    state: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "deviceReplacements": {},
        "appReplacements": {
            app_id: {
                "appTypeName": app_type,
                "appName": app_type,
                "appLabel": f"{app_type} test",
            }
        },
        "appData": {
            app_id: {
                "state": state or {},
                "appSettings": settings or [],
                "subscriptions": [],
            }
        },
    }


def _room_export(*, include_mode: bool = False) -> dict[str, object]:
    settings = [
        _setting("origLabel", "Imported room", "text"),
        _setting("room", "hub-room", "enum"),
        _setting("roomDevsL", '["1", "2"]', multiple=True),
        _setting("accessToken", "credential-must-not-survive", "text"),
    ]
    state: dict[str, object] = {
        "capDevs0": {
            "1": {"type": "Dimmer", "switchState": "on", "level": 40},
            "2": {"type": "Switch", "switchState": "off"},
        }
    }
    if include_mode:
        settings.extend(
            [
                _setting("useModes", "true", "bool"),
                _setting("modes", '["Night"]', "mode", multiple=True),
            ]
        )
        state["modes"] = ["Night"]
    return _export(settings=settings, state=state)


@pytest.mark.asyncio
async def test_creation_starts_with_workspace_only_form(
    hass: HomeAssistant,
) -> None:
    flow = RoomLightingConfigFlow()
    flow.hass = hass

    form = await flow.async_step_user()
    result = await flow.async_step_user({"create_workspace": True})

    assert form["type"] is FlowResultType.FORM
    assert form["step_id"] == "user"
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][const.CONF_ENTRY_KIND] == const.CONFIG_ENTRY_KIND_ROOT


@pytest.mark.asyncio
async def test_room_export_requires_review_and_never_retains_credentials(
    hass: HomeAssistant,
) -> None:
    area_registry = ar.async_get(hass)
    await area_registry.async_load()
    area = area_registry.async_create("Imported area")
    flow = RoomLightingConfigFlow()
    flow.hass = hass
    hass.states.async_set("light.lamp", "off")
    hass.states.async_set("switch.accent", "off")
    raw = json.dumps(_room_export())

    mapping_form = await flow.async_step_import_hubitat({"hubitat_export": raw})

    assert mapping_form["step_id"] == "import_hubitat_mapping"
    assert "credential-must-not-survive" not in repr(flow._import_export)
    review = await flow.async_step_import_hubitat_mapping(
        {
            "device_mappings": [
                {"hubitat_device_id": "1", "entity_id": "light.lamp"},
                {"hubitat_device_id": "2", "entity_id": "switch.accent"},
            ],
            "area_id": area.id,
        }
    )
    assert review["type"] is FlowResultType.FORM
    assert review["step_id"] == "import_hubitat_review"
    assert review["description_placeholders"]["source_kind"] == "room lighting"
    assert "starts Paused" in review["description_placeholders"]["disabled"]
    assert "2 controlled devices" in review["description_placeholders"]["disabled"]
    assert "credential-must-not-survive" not in repr(review)
    assert flow._import_candidate["import_metadata"]["initially_paused"] is True
    candidate_audit = flow._import_candidate["import_metadata"]["review_audit"]
    assert candidate_audit["warning_count"] >= 1
    assert {
        "code",
        "path",
        "message",
    } <= candidate_audit["warnings"][0].keys()
    app_settings_audit = next(
        group
        for group in candidate_audit["unmapped_groups"]
        if group["group"] == "app_settings"
    )
    assert app_settings_audit["field_names"] == ["accessToken"]
    assert "credential-must-not-survive" not in json.dumps(candidate_audit)

    rejected = await flow.async_step_import_hubitat_review({"confirm_import": False})
    assert rejected["type"] is FlowResultType.FORM
    assert rejected["errors"] == {"base": "import_confirmation_required"}

    created = await flow.async_step_import_hubitat_review({"confirm_import": True})
    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["title"] == "Imported room"
    assert created["options"]["controlled_entities"] == [
        "light.lamp",
        "switch.accent",
    ]
    assert created["options"]["area_id"] == area.id
    assert created["options"]["import_metadata"]["initially_paused"] is True
    assert created["options"]["import_metadata"]["review_audit"] == candidate_audit
    revision = created["options"]["import_metadata"]["runtime_revision"]
    assert len(revision) == 32
    int(revision, 16)
    assert "credential-must-not-survive" not in repr(created)
    assert flow._import_export is None
    assert flow._import_result is None


@pytest.mark.asyncio
async def test_malformed_or_unsupported_payload_is_not_retained(
    hass: HomeAssistant,
) -> None:
    flow = RoomLightingConfigFlow()
    flow.hass = hass

    malformed = await flow.async_step_import_hubitat(
        {"hubitat_export": '{"accessToken":"secret"'}
    )
    assert malformed["errors"] == {"base": "invalid_hubitat_export"}
    assert flow._import_export is None
    assert "secret" not in repr(malformed)

    unsupported = _export(app_type="Rule Machine")
    result = await flow.async_step_import_hubitat(
        {"hubitat_export": json.dumps(unsupported)}
    )
    assert result["errors"] == {"base": "unsupported_hubitat_app"}
    assert flow._import_export is None


@pytest.mark.asyncio
async def test_multi_child_export_requires_valid_supported_selection(
    hass: HomeAssistant,
) -> None:
    payload = _export(app_id="1", app_type="Room Lights")
    payload["appData"]["2"] = {  # type: ignore[index]
        "state": {},
        "appSettings": [],
        "subscriptions": [],
    }
    payload["appReplacements"]["2"] = {  # type: ignore[index]
        "appTypeName": "Rule Machine",
        "appName": "Rule Machine",
        "appLabel": "Unsupported child",
    }
    flow = RoomLightingConfigFlow()
    flow.hass = hass

    choose = await flow.async_step_import_hubitat(
        {"hubitat_export": json.dumps(payload)}
    )
    assert choose["step_id"] == "import_hubitat_app"

    unsupported = await flow.async_step_import_hubitat_app({"hubitat_app_id": "2"})
    assert unsupported["errors"] == {"hubitat_app_id": "unsupported_hubitat_app"}
    mapping = await flow.async_step_import_hubitat_app({"hubitat_app_id": "1"})
    assert mapping["step_id"] == "import_hubitat_mapping"


@pytest.mark.asyncio
async def test_mapping_rows_are_complete_unique_and_selector_compatible(
    hass: HomeAssistant,
) -> None:
    await ar.async_get(hass).async_load()
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    await er.async_get(hass).async_load(load_empty=True)
    flow = RoomLightingConfigFlow()
    flow.hass = hass
    hass.states.async_set("light.one", "off")
    hass.states.async_set("light.same", "off")
    hass.states.async_set("switch.two", "off")
    hass.states.async_set("sensor.unsupported", "0")
    hass.states.async_set("input_select.house_mode", "Day")
    await flow.async_step_import_hubitat(
        {"hubitat_export": json.dumps(_room_export(include_mode=True))}
    )

    missing = await flow.async_step_import_hubitat_mapping(
        {"device_mappings": [{"hubitat_device_id": "1", "entity_id": "light.one"}]}
    )
    assert missing["errors"] == {"device_mappings": "incomplete_device_mapping"}

    duplicate = await flow.async_step_import_hubitat_mapping(
        {
            "device_mappings": [
                {"hubitat_device_id": "1", "entity_id": "light.same"},
                {"hubitat_device_id": "2", "entity_id": "light.same"},
            ]
        }
    )
    assert duplicate["errors"] == {"device_mappings": "duplicate_entity_mapping"}

    invalid = await flow.async_step_import_hubitat_mapping(
        {
            "device_mappings": [
                {"hubitat_device_id": "1", "entity_id": "not-an-entity"},
                {"hubitat_device_id": "2", "entity_id": "switch.two"},
            ],
            "area_id": "missing-area",
            "mode_entity": "light.not_a_mode",
        }
    )
    assert invalid["errors"] == {
        "device_mappings": "invalid_entity_mapping",
        "area_id": "invalid_area_mapping",
        "mode_entity": "invalid_mode_mapping",
    }

    unsupported = await flow.async_step_import_hubitat_mapping(
        {
            "device_mappings": [
                {
                    "hubitat_device_id": "1",
                    "entity_id": "sensor.unsupported",
                },
                {"hubitat_device_id": "2", "entity_id": "switch.two"},
            ]
        }
    )
    assert unsupported["errors"] == {"device_mappings": "unsupported_entity_mapping"}

    unknown = await flow.async_step_import_hubitat_mapping(
        {
            "device_mappings": [
                {"hubitat_device_id": "1", "entity_id": "light.missing"},
                {"hubitat_device_id": "2", "entity_id": "switch.two"},
            ]
        }
    )
    assert unknown["errors"] == {"device_mappings": "unknown_entity_mapping"}

    unknown_mode = await flow.async_step_import_hubitat_mapping(
        {
            "device_mappings": [
                {"hubitat_device_id": "1", "entity_id": "light.one"},
                {"hubitat_device_id": "2", "entity_id": "switch.two"},
            ],
            "mode_entity": "input_select.missing",
        }
    )
    assert unknown_mode["errors"] == {"mode_entity": "unknown_mode_mapping"}

    review = await flow.async_step_import_hubitat_mapping(
        {
            "device_mappings": [
                {"hubitat_device_id": "1", "entity_id": "light.one"},
                {"hubitat_device_id": "2", "entity_id": "switch.two"},
            ],
            "mode_entity": "input_select.house_mode",
        }
    )
    assert review["step_id"] == "import_hubitat_review"
    assert flow._import_candidate["profile_strategy"] == "default"
    assert any(
        "Mode profile selection was disabled" in item
        for item in flow._import_disabled_features
    )


@pytest.mark.asyncio
async def test_mapping_accepts_existing_non_output_source_references(
    hass: HomeAssistant,
) -> None:
    payload = _room_export()
    payload["appData"]["45"]["appSettings"].extend(  # type: ignore[index]
        [
            _setting("motionSensors", "3", "capability.motionSensor"),
            _setting("contacts", "4", "capability.contactSensor"),
            _setting("luxSensors", "5", "capability.illuminanceMeasurement"),
            _setting("presenceSensors", "6", "capability.presenceSensor"),
            _setting("locks", "7", "capability.lock"),
        ]
    )
    flow = RoomLightingConfigFlow()
    flow.hass = hass
    hass.states.async_set("light.lamp", "off")
    hass.states.async_set("switch.accent", "off")
    hass.states.async_set("binary_sensor.motion", "off", {"device_class": "motion"})
    hass.states.async_set("binary_sensor.contact", "off", {"device_class": "door"})
    hass.states.async_set("sensor.illuminance", "12", {"device_class": "illuminance"})
    hass.states.async_set("person.alex", "not_home")
    hass.states.async_set("lock.front_door", "locked")

    mapping = await flow.async_step_import_hubitat(
        {"hubitat_export": json.dumps(payload)}
    )
    assert mapping["step_id"] == "import_hubitat_mapping"

    review = await flow.async_step_import_hubitat_mapping(
        {
            "device_mappings": [
                {"hubitat_device_id": "1", "entity_id": "light.lamp"},
                {"hubitat_device_id": "2", "entity_id": "switch.accent"},
                {
                    "hubitat_device_id": "3",
                    "entity_id": "binary_sensor.motion",
                },
                {
                    "hubitat_device_id": "4",
                    "entity_id": "binary_sensor.contact",
                },
                {
                    "hubitat_device_id": "5",
                    "entity_id": "sensor.illuminance",
                },
                {"hubitat_device_id": "6", "entity_id": "person.alex"},
                {"hubitat_device_id": "7", "entity_id": "lock.front_door"},
            ]
        }
    )

    assert review["step_id"] == "import_hubitat_review"
    assert flow._import_candidate["controlled_entities"] == [
        "light.lamp",
        "switch.accent",
    ]
    assert flow._import_candidate["import_metadata"]["device_entity_map"] == {
        "1": "light.lamp",
        "2": "switch.accent",
        "3": "binary_sensor.motion",
        "4": "binary_sensor.contact",
        "5": "sensor.illuminance",
        "6": "person.alex",
        "7": "lock.front_door",
    }


@pytest.mark.asyncio
async def test_motion_lighting_device_lists_reach_mapping_and_profiles(
    hass: HomeAssistant,
) -> None:
    payload = _export(
        app_type="Motion Lighting",
        settings=[
            _setting(
                "activeMotions",
                None,
                "capability.motionSensor",
                multiple=True,
                device_list={"10": "Living Room Motion"},
            ),
            _setting(
                "ctM",
                None,
                "capability.colorTemperature",
                multiple=True,
                device_list={"1": "Living Room Lamp"},
            ),
            _setting(
                "switchM",
                None,
                "capability.switch",
                multiple=True,
                device_list={"2": "Living Room Sconces"},
            ),
            _setting("ctModes", '["Day","Night"]', multiple=True),
            _setting("switchModes", '["Day"]', multiple=True),
            _setting("tempDay", "3500", "number"),
            _setting("tempDay_Level", "100", "number"),
            _setting("tempNight", "2000", "number"),
            _setting("tempNight_Level", "1", "number"),
            _setting("useModes", "true", "bool"),
            _setting("useModeDelay", "true", "bool"),
            _setting("delayModes", '["Day","Night"]', multiple=True),
            _setting("offDelayDay", "15", "number"),
            _setting("offDelayNight", "1", "number"),
            _setting("offDelay", "1", "number"),
            _setting("origLabel", "Living Room Motion Lighting", "text"),
        ],
    )
    flow = RoomLightingConfigFlow()
    flow.hass = hass
    hass.states.async_set("light.lamp", "off")
    hass.states.async_set("switch.sconces", "off")
    hass.states.async_set("binary_sensor.motion", "off", {"device_class": "motion"})
    hass.states.async_set(
        "input_select.home_mode",
        "Day",
        {"options": ["Away", "Day", "Evening", "Night"]},
    )

    mapping = await flow.async_step_import_hubitat(
        {"hubitat_export": json.dumps(payload)}
    )

    assert mapping["step_id"] == "import_hubitat_mapping"
    assert flow._import_device_labels == {
        "10": "Living Room Motion",
        "1": "Living Room Lamp",
        "2": "Living Room Sconces",
    }

    review = await flow.async_step_import_hubitat_mapping(
        {
            "device_mappings": [
                {
                    "hubitat_device_id": "10",
                    "entity_id": "binary_sensor.motion",
                },
                {"hubitat_device_id": "1", "entity_id": "light.lamp"},
                {
                    "hubitat_device_id": "2",
                    "entity_id": "switch.sconces",
                },
            ],
            "mode_entity": "input_select.home_mode",
        }
    )

    assert review["step_id"] == "import_hubitat_review"
    candidate = flow._import_candidate
    assert candidate is not None
    assert candidate["mode_profiles"] == {"Day": "day", "Night": "night"}
    assert candidate["profiles"]["day"]["motion_stay_seconds"] == 900
    assert candidate["profiles"]["night"]["motion_stay_seconds"] == 60
    assert (
        candidate["profiles"]["night"]["device_settings"]["switch.sconces"]["activate"]
        is False
    )


@pytest.mark.parametrize(
    ("app_type", "source_kind"),
    [
        ("Motion Lighting", "motion_lighting"),
        ("Mode Lighting", "mode_lighting"),
        ("Group-2.1", "group_2_1"),
        ("Scene-1.2", "scene_1_2"),
        ("Scene Transition", "scene_transition"),
    ],
)
@pytest.mark.asyncio
async def test_all_five_legacy_classes_reach_safe_mandatory_review(
    hass: HomeAssistant,
    app_type: str,
    source_kind: str,
) -> None:
    flow = RoomLightingConfigFlow()
    flow.hass = hass
    payload = _export(
        app_type=app_type,
        settings=[_setting("name", f"Imported {app_type}", "text")],
    )

    mapping = await flow.async_step_import_hubitat(
        {"hubitat_export": json.dumps(payload)}
    )
    assert mapping["step_id"] == "import_hubitat_mapping"
    review = await flow.async_step_import_hubitat_mapping({})

    assert review["step_id"] == "import_hubitat_review"
    assert flow._import_result.source_kind == source_kind
    assert flow._import_candidate["import_metadata"]["initially_paused"] is True
    if source_kind == "motion_lighting":
        assert flow._import_candidate["controlled_entities"] == []
        assert flow._import_candidate["activation"]["motion_entities"] == []
    else:
        assert flow._import_candidate["activation"]["do_not_activate"] is True
        assert flow._import_candidate["turn_off"]["do_not_turn_off"] is True
        assert flow._import_candidate["import_metadata"]["needs_mapping"] is True
        assert (
            "legacy_schema_requires_review"
            in review["description_placeholders"]["warnings"]
        )


@pytest.mark.asyncio
async def test_options_import_does_not_replace_until_confirmed(
    hass: HomeAssistant,
) -> None:
    original = normalize_config(
        {"name": "Original", "controlled_entities": ["light.original"]}
    )
    entry = SimpleNamespace(data={}, options=original, title="Original")

    class TestOptionsFlow(RoomLightingOptionsFlow):
        saved: dict[str, Any] | None = None

        @property
        def config_entry(self) -> Any:
            return entry

        def _finish(self) -> dict[str, Any]:
            self.saved = self._current()
            return {"type": FlowResultType.CREATE_ENTRY, "data": self.saved}

    flow = TestOptionsFlow()
    flow.hass = hass
    hass.states.async_set("light.new", "off")
    hass.states.async_set("switch.new", "off")
    menu = await flow.async_step_init()
    assert "import_hubitat" in menu["menu_options"]

    await flow.async_step_import_hubitat({"hubitat_export": json.dumps(_room_export())})
    await flow.async_step_import_hubitat_mapping(
        {
            "device_mappings": [
                {"hubitat_device_id": "1", "entity_id": "light.new"},
                {"hubitat_device_id": "2", "entity_id": "switch.new"},
            ]
        }
    )
    rejected = await flow.async_step_import_hubitat_review({"confirm_import": False})
    assert rejected["type"] is FlowResultType.FORM
    assert flow._config["name"] == "Original"
    assert flow.saved is None

    saved = await flow.async_step_import_hubitat_review({"confirm_import": True})
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    assert flow.saved["name"] == "Imported room"
    revision = flow.saved["import_metadata"]["runtime_revision"]
    assert len(revision) == 32
    int(revision, 16)
    assert entry.options["name"] == "Original"


@pytest.mark.asyncio
async def test_imported_controller_starts_paused_only_without_saved_flags(
    hass: HomeAssistant,
) -> None:
    config = normalize_config(
        {
            "name": "Imported",
            "import_metadata": {"initially_paused": True},
        }
    )
    controller = RoomLightingController(
        hass, SimpleNamespace(entry_id="imported-new"), config
    )
    controller._store = MemoryStore()
    await controller.async_start()
    assert controller.flags.paused is True
    assert controller.flags.last_reason == "Imported configuration starts paused"
    await controller.async_stop()

    restored = RoomLightingController(
        hass, SimpleNamespace(entry_id="imported-restored"), config
    )
    restored._store = MemoryStore(loaded={"flags": {"paused": False}})
    await restored.async_start()
    assert restored.flags.paused is False
    await restored.async_stop()

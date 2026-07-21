"""Tests for the pure Hubitat lighting-app import boundary."""

from __future__ import annotations

import json

import pytest

from custom_components.room_lighting import const
from custom_components.room_lighting.hubitat_import import (
    MAX_EXPORT_BYTES,
    REDACTED,
    HubitatImportError,
    ImportResult,
    ImportWarning,
    LegacyGroup21Input,
    LegacyModeLightingInput,
    LegacyMotionLightingInput,
    LegacyScene12Input,
    LegacySceneTransitionInput,
    build_import_review_audit,
    detect_hubitat_app_kind,
    infer_activator_type,
    map_legacy_group_2_1,
    map_legacy_mode_lighting,
    map_legacy_motion_lighting,
    map_legacy_scene_1_2,
    map_legacy_scene_transition,
    normalize_hubitat_lighting_export,
    normalize_room_lighting_export,
    parse_hubitat_export,
)


@pytest.mark.parametrize(
    ("targets", "expected"),
    [
        ({"switch.plug": {"state": "on"}}, "switch"),
        ({"light.dimmer": {"state": "on", "brightness_pct": 50}}, "dimmer"),
        ({"light.bulb": {"state": "on", "rgb_color": [1, 2, 3]}}, "bulb"),
        ({"cover.shade": {"state": "position", "position": 50}}, "shade"),
        (
            {
                "light.dimmer": {"state": "on", "brightness_pct": 50},
                "switch.plug": {"state": "on"},
            },
            "full",
        ),
        (
            {
                "light.dimmer": {"state": "on", "brightness_pct": 50},
                "button.scene": {"state": "press"},
            },
            "dimmer",
        ),
        ({"button.scene": {"state": "press"}}, None),
        ({"light.opaque": {"state": "on"}}, None),
    ],
)
def test_infer_activator_type_is_explicit_and_conservative(
    targets: dict[str, dict[str, object]], expected: str | None
) -> None:
    """Typed import helpers infer proven capabilities and leave opacity visible."""
    assert infer_activator_type(targets) == expected


def _setting(
    name: str,
    value: object,
    setting_type: str = "enum",
    *,
    multiple: bool = False,
) -> dict[str, object]:
    return {
        "deviceList": None,
        "multiple": multiple,
        "name": name,
        "type": setting_type,
        "value": value,
    }


def _export(
    *,
    settings: list[dict[str, object]] | dict[str, object] | None = None,
    state: dict[str, object] | None = None,
    app_id: str = "45",
) -> dict[str, object]:
    return {
        "deviceReplacements": {"1": {"label": "Lamp"}},
        "appReplacements": {
            app_id: {"appTypeName": "Room Lights", "appLabel": "Fallback room"}
        },
        "appData": {
            app_id: {
                "state": state or {},
                "appSettings": settings or [],
                "subscriptions": [],
            }
        },
    }


def test_parse_typed_list_settings() -> None:
    parsed = parse_hubitat_export(
        json.dumps(
            _export(
                settings=[
                    _setting("enabled", "true", "bool"),
                    _setting("seconds", "2.5", "number"),
                    _setting("devices", '["1", "2"]', multiple=True),
                ]
            )
        )
    )

    settings = parsed.apps["45"].app_settings
    assert settings["enabled"].value is True
    assert settings["seconds"].value == 2.5
    assert settings["devices"].value == ["1", "2"]
    assert settings["devices"].multiple is True


def test_parse_name_keyed_settings() -> None:
    parsed = parse_hubitat_export(
        _export(
            settings={
                "origLabel": {"type": "text", "value": "Office"},
                "logging": "false",
            }
        )
    )

    assert parsed.apps["45"].app_settings["origLabel"].value == "Office"
    assert parsed.apps["45"].app_settings["logging"].value == "false"


def test_name_keyed_setting_cannot_override_its_object_key() -> None:
    parsed = parse_hubitat_export(
        _export(
            settings={
                "origLabel": {
                    "name": "apiToken",
                    "type": "text",
                    "value": "Office",
                    "multiple": "false",
                }
            }
        )
    )

    assert set(parsed.apps["45"].app_settings) == {"origLabel"}
    assert parsed.apps["45"].app_settings["origLabel"].multiple is False


def test_parse_whole_document_escaped_json() -> None:
    ordinary = json.dumps(
        _export(settings=[_setting("roomDevsL", '["1"]', multiple=True)]),
        separators=(",", ":"),
    )
    escaped = ordinary.replace('"', r"\"")

    parsed = parse_hubitat_export(escaped)

    assert parsed.apps["45"].app_settings["roomDevsL"].value == ["1"]


def test_parse_repairs_platform_250_double_escaped_enum_arrays() -> None:
    ordinary = json.dumps(
        _export(settings=[_setting("delayModes", '["Day","Night"]', multiple=True)]),
        separators=(",", ":"),
    )
    broken = ordinary.replace(r"[\"Day\",\"Night\"]", r'[\\"Day\\",\\"Night\\"]')

    parsed = parse_hubitat_export(broken)

    assert parsed.apps["45"].app_settings["delayModes"].value == ["Day", "Night"]


def test_parse_nested_json_string_and_utf8_bom() -> None:
    payload = ("\ufeff" + json.dumps(json.dumps(_export()))).encode()

    parsed = parse_hubitat_export(payload)

    assert set(parsed.apps) == {"45"}


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ("", "empty_payload"),
        ("{broken", "invalid_json"),
        ("[]", "invalid_root"),
        ({"deviceReplacements": {}, "appReplacements": {}}, "missing_app_data"),
        (
            {
                "deviceReplacements": [],
                "appReplacements": {},
                "appData": {"1": {}},
            },
            "invalid_replacements",
        ),
    ],
)
def test_parse_rejects_invalid_documents(payload: object, code: str) -> None:
    with pytest.raises(HubitatImportError) as error:
        parse_hubitat_export(payload)  # type: ignore[arg-type]

    assert error.value.code == code


def test_parse_rejects_duplicate_setting_names() -> None:
    payload = _export(settings=[_setting("modes", "Day"), _setting("modes", "Night")])

    with pytest.raises(HubitatImportError) as error:
        parse_hubitat_export(payload)

    assert error.value.code == "duplicate_app_setting"


def test_parse_enforces_size_and_depth_limits() -> None:
    with pytest.raises(HubitatImportError) as oversized:
        parse_hubitat_export(" " * (MAX_EXPORT_BYTES + 1))
    assert oversized.value.code == "payload_too_large"

    nested: object = "bottom"
    for _index in range(70):
        nested = {"next": nested}
    payload = _export(state={"nested": nested})
    with pytest.raises(HubitatImportError) as too_deep:
        parse_hubitat_export(payload)
    assert too_deep.value.code == "payload_too_deep"


@pytest.mark.parametrize("invalid", [float("nan"), float("inf")])
def test_parse_rejects_non_finite_numbers(invalid: float) -> None:
    with pytest.raises(HubitatImportError) as error:
        parse_hubitat_export(_export(state={"number": invalid}))

    assert error.value.code == "invalid_number"


def test_parse_rejects_non_json_sequences_from_mapping_input() -> None:
    with pytest.raises(HubitatImportError) as error:
        parse_hubitat_export(_export(state={"tuple": (1, 2)}))

    assert error.value.code == "invalid_value"


def test_parse_redacts_setting_keys_urls_and_bearer_credentials() -> None:
    payload = _export(
        settings=[_setting("accessToken", "should-never-survive", "text")],
        state={
            "callback": "https://hub.local/app?access_token=abc123&x=1",
            "headers": {"Authorization": "Bearer secret"},
            "note": "Authorization: Bearer still-secret",
        },
    )

    parsed = parse_hubitat_export(payload)

    assert parsed.apps["45"].app_settings["accessToken"].value == REDACTED
    state = parsed.apps["45"].state
    assert state["callback"] == f"https://hub.local/app?access_token={REDACTED}&x=1"
    assert state["headers"]["Authorization"] == REDACTED
    assert "still-secret" not in state["note"]


def test_import_review_audit_is_bounded_json_safe_and_redacted() -> None:
    result = ImportResult(
        config={},
        warnings=tuple(
            ImportWarning(
                code=f"warning_{index}",
                path=f"appSettings.field_{index}",
                message=f"Bearer secret_{index} " + ("x" * 500),
            )
            for index in range(35)
        ),
        unmapped={
            "app_settings": {
                f"field_{index}": {"value": f"token=raw_secret_{index}"}
                for index in range(50)
            },
            **{
                f"extra_group_{index}": {"field": f"password=secret_{index}"}
                for index in range(15)
            },
            "subscriptions": [
                {"authorization": f"Bearer subscription_secret_{index}"}
                for index in range(25)
            ],
        },
        source_kind="room_lighting",
    )

    audit = build_import_review_audit(result)
    encoded = json.dumps(audit, allow_nan=False)

    assert audit["warning_count"] == 35
    assert len(audit["warnings"]) == 20
    assert audit["warnings_omitted"] == 15
    assert len(audit["warnings"][0]["message"]) <= 300
    assert audit["unmapped_item_count"] == 90
    assert len(audit["unmapped_groups"]) == 12
    assert audit["unmapped_groups_omitted"] == 5
    app_settings = next(
        group for group in audit["unmapped_groups"] if group["group"] == "app_settings"
    )
    assert app_settings["count"] == 50
    assert len(app_settings["field_names"]) == 20
    assert app_settings["field_names_omitted"] == 30
    assert "secret_" not in encoded
    assert "raw_secret" not in encoded
    assert len(encoded) < 50_000


def test_normalize_maps_evidenced_room_fields_and_capture_rows() -> None:
    payload = _export(
        settings=[
            _setting("origLabel", "Living <b>Room</b>", "text"),
            _setting("room", "room-7", "enum"),
            _setting("roomDevsL", '["1", "2"]', multiple=True),
            _setting("offLightsL", '["2"]', multiple=True),
            _setting("alexaName", "Living lights", "text"),
            _setting("preventMotionOff", "true", "bool"),
            _setting("doTurnOff", "false", "bool"),
        ],
        state={
            "capDevs0": {
                "1": {
                    "type": "RGBW as RGB",
                    "switchState": "on",
                    "level": 42,
                    "rgb": [10, 20, 30],
                    "colorTemperature": 2700,
                    "act": True,
                    "off": False,
                    "force": True,
                },
                "2": {"type": "Switch", "switchState": "off"},
            }
        },
    )

    result = normalize_room_lighting_export(
        payload,
        device_entity_map={"1": "light.lamp", "2": "switch.accent"},
        room_area_map={"room-7": "living_room"},
    )

    assert result.config["name"] == "Living Room"
    assert result.config["area_id"] == "living_room"
    assert result.config["controlled_entities"] == ["light.lamp", "switch.accent"]
    lamp = result.config["device_settings"]["light.lamp"]
    assert lamp == {
        "activate": True,
        "turn_off": False,
        "force": True,
        "control_as": "rgb",
        "target": {
            "state": "on",
            "brightness_pct": 42.0,
            "rgb_color": [10, 20, 30],
        },
    }
    assert result.config["behavior"]["all_off_entities"] == ["switch.accent"]
    assert result.config["behavior"]["manual_level_override"] is True
    assert result.config["behavior"]["create_activator"] is True
    assert result.config["turn_off"]["do_not_turn_off"] is True
    assert result.warnings == ()


def test_normalize_requires_explicit_device_and_room_mappings() -> None:
    result = normalize_room_lighting_export(
        _export(
            settings=[
                _setting("room", "bedroom", "enum"),
                _setting("roomDevsL", '["981"]', multiple=True),
            ]
        )
    )

    assert result.config["controlled_entities"] == []
    assert {warning.code for warning in result.warnings} == {
        "device_mapping_required",
        "room_mapping_required",
    }


def test_normalize_preserves_unknown_fields_and_redacts_them() -> None:
    result = normalize_room_lighting_export(
        _export(
            settings=[
                _setting("logging", "true", "bool"),
                _setting("apiToken", "abc", "text"),
            ],
            state={"privateState": {"password": "abc", "value": 3}},
        )
    )

    assert result.unmapped["app_settings"]["logging"]["value"] is True
    assert result.unmapped["app_settings"]["apiToken"]["value"] == REDACTED
    assert result.unmapped["state"]["privateState"]["password"] == REDACTED
    assert {warning.code for warning in result.warnings} == {
        "redacted_setting",
        "unmapped_setting",
        "unmapped_state",
    }
    assert result.requires_attention is True
    assert result.as_dict()["source_app_id"] == "45"


def test_normalize_maps_do_not_means_and_known_off_method() -> None:
    result = normalize_room_lighting_export(
        _export(
            settings=[
                _setting("onMeans", '["don\'t activate"]', multiple=True),
                _setting("offMeans", '["do not turn off"]', multiple=True),
                _setting("alterTurnOff", "Use preset settings for off"),
            ]
        )
    )

    assert result.config["activation"]["do_not_activate"] is True
    assert result.config["turn_off"]["do_not_turn_off"] is True
    assert result.config["behavior"]["off_method"] == "preset"
    assert result.warnings == ()


def test_normalize_does_not_hide_partially_unmapped_means() -> None:
    result = normalize_room_lighting_export(
        _export(
            settings=[
                _setting(
                    "onMeans",
                    '["don\'t activate", "motion active"]',
                    multiple=True,
                )
            ]
        )
    )

    assert result.config["activation"]["do_not_activate"] is True
    assert result.unmapped["app_settings"]["onMeans"]["value"] == [
        "don't activate",
        "motion active",
    ]
    assert [warning.code for warning in result.warnings] == ["unmapped_setting"]


def test_normalize_builds_mode_profiles_only_from_unambiguous_tables() -> None:
    result = normalize_room_lighting_export(
        _export(
            settings=[
                _setting("roomDevsL", '["1"]', multiple=True),
                _setting("useModes", "true", "bool"),
                _setting("modes", '["m1", "m2"]', "mode", multiple=True),
            ],
            state={
                "modes": ["m1", "m2"],
                "modeIds": ["m1", "m2"],
                "modeNames": ["Day", "Night"],
                "capDevs0": {"1": {"type": "Dimmer", "level": 50}},
                "capDevsm1": {
                    "1": {
                        "type": "Dimmer",
                        "level": 90,
                        "act": False,
                        "off": True,
                        "force": True,
                    }
                },
                "capDevsm2": {
                    "1": {
                        "type": "Dimmer",
                        "level": 10,
                        "act": True,
                        "off": False,
                    }
                },
            },
        ),
        device_entity_map={"1": "light.ceiling"},
        mode_entity="input_select.house_mode",
    )

    assert result.config["profile_strategy"] == "mode"
    assert result.config["mode_entity"] == "input_select.house_mode"
    assert result.config["mode_profiles"] == {"Day": "day", "Night": "night"}
    assert (
        result.config["profiles"]["day"]["activation_targets"]["light.ceiling"][
            "brightness_pct"
        ]
        == 90
    )
    assert (
        result.config["profiles"]["night"]["activation_targets"]["light.ceiling"][
            "brightness_pct"
        ]
        == 10
    )
    assert result.config["profiles"]["day"]["device_settings"]["light.ceiling"] == {
        "activate": False,
        "turn_off": True,
        "force": True,
        "control_as": "dimmer",
    }
    assert result.config["profiles"]["night"]["device_settings"]["light.ceiling"] == {
        "activate": True,
        "turn_off": False,
        "force": False,
        "control_as": "dimmer",
    }
    assert result.warnings == ()


def test_normalize_reports_missing_mode_entity_and_capture() -> None:
    result = normalize_room_lighting_export(
        _export(
            settings=[
                _setting("useModes", "true", "bool"),
                _setting("modes", '["Night"]', "mode", multiple=True),
            ]
        )
    )

    assert result.config["profile_strategy"] == "mode"
    assert {warning.code for warning in result.warnings} == {
        "missing_mode_capture",
        "mode_entity_required",
    }


def test_transition_source_slug_is_reserved_for_modern_and_legacy_modes() -> None:
    """A mode name can never collide with the dedicated captured T table."""
    mode_name = "Hubitat transition source"
    modern = normalize_room_lighting_export(
        _export(
            settings=[
                _setting("useModes", "true", "bool"),
                _setting("modes", f'["{mode_name}"]', "mode", multiple=True),
            ]
        )
    )
    legacy = map_legacy_mode_lighting(
        LegacyModeLightingInput(
            name="Legacy modes",
            controlled_devices=("1",),
            mode_entity="input_select.house_mode",
            mode_targets={mode_name: {"1": {"state": "on"}}},
        ),
        device_entity_map={"1": "light.lamp"},
    )

    expected_key = f"{const.PROFILE_TRANSITION_SOURCE}_2"
    assert modern.config[const.CONF_MODE_PROFILES][mode_name] == expected_key
    assert expected_key in modern.config[const.CONF_PROFILES]
    assert legacy.config[const.CONF_MODE_PROFILES][mode_name] == expected_key
    assert expected_key in legacy.config[const.CONF_PROFILES]


def test_transition_capture_is_retained_but_not_enabled_by_guess() -> None:
    result = normalize_room_lighting_export(
        _export(
            settings=[
                _setting("roomDevsL", '["1"]', multiple=True),
                _setting("onMeans", '["create transition"]', multiple=True),
            ],
            state={
                "capDevs0": {"1": {"type": "Dimmer", "level": 10}},
                "capDevsT": {
                    "1": {
                        "type": "Dimmer",
                        "level": 90,
                        "act": False,
                        "off": False,
                        "force": True,
                    }
                },
            },
        ),
        device_entity_map={"1": "light.lamp"},
    )

    assert result.config["scene_transition"]["enabled"] is False
    source = result.config["profiles"]["hubitat_transition_source"]
    assert source["activation_targets"]["light.lamp"]["brightness_pct"] == 90
    assert source["device_settings"]["light.lamp"] == {
        "activate": False,
        "turn_off": False,
        "force": True,
        "control_as": "dimmer",
    }
    assert result.config["scene_transition"]["from_profile"] == (
        "hubitat_transition_source"
    )
    assert result.config["scene_transition"]["to_profile"] == "active"
    assert [warning.code for warning in result.warnings] == [
        "transition_requires_review"
    ]


def test_transition_only_device_is_included_in_mapping_review() -> None:
    result = normalize_room_lighting_export(
        _export(state={"capDevsT": {"7": {"type": "Dimmer", "level": 60}}}),
        device_entity_map={"7": "light.transition_only"},
    )

    assert result.config["controlled_entities"] == ["light.transition_only"]
    source = result.config["profiles"]["hubitat_transition_source"]
    assert source["activation_targets"]["light.transition_only"] == {
        "state": "on",
        "brightness_pct": 60.0,
    }


def test_normalize_requires_app_id_when_export_is_ambiguous() -> None:
    payload = _export()
    payload["appData"]["46"] = {  # type: ignore[index]
        "state": {},
        "appSettings": [],
        "subscriptions": [],
    }
    payload["appReplacements"] = {}

    with pytest.raises(HubitatImportError) as error:
        normalize_room_lighting_export(payload)
    assert error.value.code == "ambiguous_app"

    chosen = normalize_room_lighting_export(payload, app_id="46")
    assert chosen.source_app_id == "46"


def test_normalize_can_select_single_room_lights_candidate() -> None:
    payload = _export(app_id="45")
    payload["appData"]["46"] = {  # type: ignore[index]
        "state": {},
        "appSettings": [],
        "subscriptions": [],
    }

    result = normalize_room_lighting_export(payload)

    assert result.source_app_id == "45"


def test_map_legacy_motion_lighting_maps_representable_behavior() -> None:
    source = LegacyMotionLightingInput(
        name="Hall Motion",
        controlled_devices=("1", "switch.night_light"),
        motion_sensors=("10",),
        inactivity_seconds=120,
        activation_contact_sensors=("binary_sensor.door",),
        contact_closed_turn_off_sensors=("binary_sensor.door",),
        contact_stay_seconds=30,
        illuminance_sensors=("sensor.lux",),
        illuminance_below=25,
        activation_switches=("input_boolean.enable_hall",),
        turn_off_switches=("input_boolean.disable_hall",),
        activation_delay_seconds=2,
        off_delay_seconds=3,
        activate_even_if_partial=True,
        turn_off_even_if_partial=True,
        manual_level_override=True,
        activation_blocked_modes=("Away",),
        off_blocked_modes=("Party",),
        default_targets={"1": {"state": "on", "brightness_pct": 35}},
        activate_devices={"switch.night_light": False},
        turn_off_devices={"1": False},
        force_devices=("1",),
    )

    result = map_legacy_motion_lighting(
        source,
        device_entity_map={"1": "light.hall", "10": "binary_sensor.hall_motion"},
    )

    config = result.config
    assert config["controlled_entities"] == ["light.hall", "switch.night_light"]
    assert config["activation"]["motion_entities"] == ["binary_sensor.hall_motion"]
    assert config["turn_off"]["motion_stay_seconds"] == 120
    assert config["turn_off"]["all_contact_entities"] == ["binary_sensor.door"]
    assert config["behavior"]["activation_delay"] == 2
    assert config["behavior"]["off_delay"] == 3
    assert config["activation_blockers"]["mode_values"] == ["Away"]
    assert config["off_blockers"]["mode_values"] == ["Party"]
    assert config["device_settings"]["light.hall"]["force"] is True
    assert config["device_settings"]["light.hall"]["turn_off"] is False
    assert config["device_settings"]["switch.night_light"]["activate"] is False
    assert result.warnings == ()


def test_observed_motion_lighting_export_builds_per_mode_profiles() -> None:
    payload = _export(
        settings=[
            {
                **_setting(
                    "activeMotions", None, "capability.motionSensor", multiple=True
                ),
                "deviceList": {"10": "Motion"},
            },
            {
                **_setting("ctM", None, "capability.colorTemperature", multiple=True),
                "deviceList": {"1": "Lamp"},
            },
            _setting("ctModes", '["Day","Night"]', multiple=True),
            _setting("tempDay", "3500", "number"),
            _setting("tempDay_Level", "100", "number"),
            _setting("tempNight", "2000", "number"),
            _setting("tempNight_Level", "1", "number"),
            {
                **_setting("switchM", None, "capability.switch", multiple=True),
                "deviceList": {"2": "Sconces"},
            },
            _setting("switchModes", '["Day"]', multiple=True),
            {
                **_setting("switchesOff", None, "capability.switch", multiple=True),
                "deviceList": {"3": "Other lights"},
            },
            _setting("useModes", "true", "bool"),
            _setting("useModeDelay", "true", "bool"),
            _setting("delayModes", '["Day","Night"]', multiple=True),
            _setting("offDelayDay", "15", "number"),
            _setting("offDelayNight", "1", "number"),
            _setting("offDelay", "1", "number"),
            _setting("dontTurnOn", "true", "bool"),
            _setting("overrideEnable", "true", "bool"),
            _setting("overrideLevel", "true", "bool"),
            _setting("overridePhysical", "false", "bool"),
            _setting("origLabel", "Example room", "text"),
        ]
    )
    payload["appReplacements"]["45"].update(
        {"appTypeName": "Motion Lighting", "appName": "Motion Lighting"}
    )

    result = normalize_hubitat_lighting_export(
        payload,
        device_entity_map={
            "1": "light.lamp",
            "2": "switch.sconces",
            "3": "switch.other",
            "10": "binary_sensor.motion",
        },
        mode_entity="input_select.home_mode",
    )

    config = result.config
    assert config["mode_profiles"] == {"Day": "day", "Night": "night"}
    day = config["profiles"]["day"]
    night = config["profiles"]["night"]
    assert day["motion_stay_seconds"] == 900
    assert night["motion_stay_seconds"] == 60
    assert night["activation_targets"]["light.lamp"] == {
        "state": "on",
        "brightness_pct": 1,
        "color_temp_kelvin": 2000,
    }
    assert night["device_settings"]["switch.sconces"]["activate"] is False
    assert night["device_settings"]["switch.other"]["turn_off"] is True
    assert config["activation"]["motion_entities"] == ["binary_sensor.motion"]
    assert config["activation_blockers"]["manual_off"] is True
    assert config["behavior"]["manual_level_override"] is True
    assert result.source_app_id == "45"
    assert result.warnings == ()


def test_unrecognized_motion_lighting_outputs_remain_inert() -> None:
    payload = _export(
        settings=[
            {
                **_setting("colorM", None, "capability.colorControl", multiple=True),
                "deviceList": {"8": "Color light"},
            },
            {
                **_setting("pushM", None, "capability.pushableButton", multiple=True),
                "deviceList": {"9": "Button"},
            },
        ]
    )
    payload["appReplacements"]["45"].update(
        {"appTypeName": "Motion Lighting", "appName": "Motion Lighting"}
    )

    result = normalize_hubitat_lighting_export(
        payload,
        device_entity_map={"8": "light.color", "9": "button.scene"},
    )

    assert result.config["controlled_entities"] == []
    assert {warning.code for warning in result.warnings} == {
        "unsupported_legacy_setting"
    }


def test_map_legacy_motion_reports_unsupported_and_redacts_secrets() -> None:
    result = map_legacy_motion_lighting(
        LegacyMotionLightingInput(
            name="Legacy",
            controlled_devices=("light.one",),
            motion_sensors=(),
            default_targets={
                "light.one": {
                    "state": "on",
                    "color_temp_kelvin": 3000,
                    "rgb_color": [1, 2, 3],
                    "hubitatOnly": 7,
                }
            },
            unsupported_settings={"private": {"accessToken": "abc"}},
        )
    )

    target = result.config["device_settings"]["light.one"]["target"]
    assert target == {"state": "on", "rgb_color": [1, 2, 3]}
    assert result.unmapped["unsupported_settings"] == {
        "private": {"accessToken": REDACTED}
    }
    assert {warning.code for warning in result.warnings} == {
        "exclusive_color_fields",
        "unmapped_target_fields",
        "unsupported_legacy_setting",
    }


def test_legacy_target_validation_omits_unsafe_values() -> None:
    result = map_legacy_motion_lighting(
        LegacyMotionLightingInput(
            name="Legacy",
            controlled_devices=("light.one",),
            motion_sensors=(),
            default_targets={
                "light.one": {
                    "state": "launch",
                    "brightness_pct": {"not": "numeric"},
                    "rgb_color": [1, 2],
                    "effect": ["not", "text"],
                }
            },
        )
    )

    assert result.config["device_settings"]["light.one"]["target"] == {"state": "on"}
    assert {warning.code for warning in result.warnings} == {
        "invalid_target_field",
        "invalid_target_state",
    }


def test_legacy_uncontrolled_device_settings_are_preserved() -> None:
    result = map_legacy_motion_lighting(
        LegacyMotionLightingInput(
            name="Legacy",
            controlled_devices=("light.one",),
            motion_sensors=(),
            default_targets={"light.missing": {"state": "off"}},
            activate_devices={"light.missing": False},
            force_devices=("switch.uncontrolled",),
        )
    )

    assert result.unmapped["uncontrolled_device_settings"] == {
        "default_targets": {"light.missing": {"state": "off"}},
        "activate_devices": {"light.missing": False},
        "force_entities": ["switch.uncontrolled"],
    }
    assert {warning.code for warning in result.warnings} == {
        "legacy_device_not_controlled"
    }


def test_map_legacy_mode_lighting_creates_per_mode_profiles() -> None:
    source = LegacyModeLightingInput(
        name="Kitchen Modes",
        controlled_devices=("1", "2"),
        mode_entity="input_select.house_mode",
        default_targets={"1": {"state": "on", "brightness_pct": 50}},
        mode_targets={
            "Day": {
                "1": {"state": "on", "brightness_pct": 100},
                "2": {"state": "on"},
            },
            "Night": {"1": {"state": "on", "brightness_pct": 10}},
        },
        mode_off_targets={"Night": {"1": {"state": "on", "brightness_pct": 1}}},
        activator_name="Kitchen lights",
    )

    result = map_legacy_mode_lighting(
        source,
        device_entity_map={"1": "light.ceiling", "2": "switch.counter"},
    )

    config = result.config
    assert config["profile_strategy"] == "mode"
    assert config["mode_profiles"] == {"Day": "day", "Night": "night"}
    assert config["profiles"]["day"]["activation_targets"] == {
        "light.ceiling": {"state": "on", "brightness_pct": 100},
        "switch.counter": {"state": "on"},
    }
    assert config["profiles"]["night"]["off_targets"]["light.ceiling"] == {
        "state": "on",
        "brightness_pct": 1,
    }
    assert (
        config["profiles"]["night"]["device_settings"]["switch.counter"]["activate"]
        is False
    )
    assert config["behavior"]["adjust_on_profile_change"] is True
    assert config["behavior"]["activator_name"] == "Kitchen lights"
    assert config["behavior"]["activator_type"] == "full"
    assert result.warnings == ()


def test_mode_and_transition_import_infer_every_activation_endpoint() -> None:
    """Type inference includes all mode/transition targets, not only defaults."""
    mode = map_legacy_mode_lighting(
        LegacyModeLightingInput(
            name="Shade modes",
            controlled_devices=("1",),
            mode_entity="input_select.mode",
            default_targets={"1": {"state": "open"}},
            mode_targets={"Evening": {"1": {"state": "position", "position": 25}}},
            activator_name="Shade modes",
        ),
        device_entity_map={"1": "cover.shade"},
    )
    assert mode.config["behavior"]["activator_type"] == "shade"
    assert "activator_type_requires_review" not in {
        warning.code for warning in mode.warnings
    }

    transition = map_legacy_scene_transition(
        LegacySceneTransitionInput(
            name="Color transition",
            controlled_devices=("1",),
            from_targets={"1": {"state": "on", "brightness_pct": 10}},
            to_targets={"1": {"state": "on", "rgb_color": [20, 40, 60]}},
            duration=30,
            interval=2,
        ),
        device_entity_map={"1": "light.transition_lamp"},
    )
    assert transition.config["behavior"]["activator_type"] == "bulb"


def test_map_legacy_mode_warns_for_missing_mode_entity_and_unknown_device() -> None:
    result = map_legacy_mode_lighting(
        LegacyModeLightingInput(
            name="Modes",
            controlled_devices=("light.one",),
            mode_targets={"Evening": {"999": {"state": "on"}}},
        )
    )

    assert {warning.code for warning in result.warnings} == {
        "mode_entity_required",
        "mode_target_device_not_controlled",
    }


def test_map_legacy_mode_retains_off_only_mode_and_uncontrolled_default() -> None:
    result = map_legacy_mode_lighting(
        LegacyModeLightingInput(
            name="Modes",
            controlled_devices=("light.one",),
            mode_entity="input_select.mode",
            mode_targets={},
            mode_off_targets={"Sleep": {"light.one": {"state": "off"}}},
            default_targets={"light.missing": {"state": "on"}},
        )
    )

    assert result.config["mode_profiles"] == {"Sleep": "sleep"}
    assert result.config["profiles"]["sleep"]["off_targets"] == {
        "light.one": {"state": "off"}
    }
    assert result.unmapped["uncontrolled_default_targets"] == {
        "light.missing": {"state": "on"}
    }


def test_import_results_do_not_share_default_config_state() -> None:
    first = normalize_room_lighting_export(_export())
    second = normalize_room_lighting_export(_export())

    first.config["activation"]["motion_entities"].append("binary_sensor.motion")

    assert second.config["activation"]["motion_entities"] == []


def test_day_groups_and_period_associations_are_retained_as_inactive_metadata() -> None:
    result = normalize_room_lighting_export(
        _export(
            state={
                "dayGroups": {"weekend": ["sat", "sun"]},
                "periodDayGroupMap": {"night": "weekend"},
            }
        )
    )

    metadata = result.config["import_metadata"]
    assert metadata["initially_paused"] is True
    assert metadata["day_groups"] == {
        "dayGroups": {"weekend": ["sat", "sun"]},
        "periodDayGroupMap": {"night": "weekend"},
    }
    assert {warning.code for warning in result.warnings} == {
        "day_groups_require_review"
    }


@pytest.mark.parametrize(
    ("app_type", "expected"),
    [
        ("Room Lights", "room_lighting"),
        ("Motion Lighting", "motion_lighting"),
        ("Mode Lighting", "mode_lighting"),
        ("Group-2.1", "group_2_1"),
        ("Scene-1.2", "scene_1_2"),
        ("Scene Transition", "scene_transition"),
    ],
)
def test_detects_every_documented_hubitat_lighting_child(
    app_type: str, expected: str
) -> None:
    payload = _export()
    payload["appReplacements"]["45"]["appTypeName"] = app_type  # type: ignore[index]
    payload["appReplacements"]["45"]["appName"] = app_type  # type: ignore[index]
    parsed = parse_hubitat_export(payload)

    assert detect_hubitat_app_kind(parsed, "45") == expected


def test_opaque_legacy_export_dispatch_is_explicitly_inert_and_unverified() -> None:
    payload = _export(
        settings=[
            _setting("name", "Legacy scene", "text"),
            _setting("dimmers", '["1"]', multiple=True),
        ],
        state={"capturedDevs": {"1": {"switchState": "on", "dimmerValue": 33}}},
    )
    payload["appReplacements"]["45"]["appTypeName"] = "Scene-1.2"  # type: ignore[index]
    payload["appReplacements"]["45"]["appName"] = "Scene-1.2"  # type: ignore[index]

    result = normalize_hubitat_lighting_export(
        payload, device_entity_map={"1": "light.scene_lamp"}
    )

    assert result.source_kind == "scene_1_2"
    assert result.config["activation"]["do_not_activate"] is True
    assert result.config["turn_off"]["do_not_turn_off"] is True
    assert result.config["import_metadata"]["needs_mapping"] is True
    assert result.config["import_metadata"]["initially_paused"] is True
    assert result.config["device_settings"]["light.scene_lamp"]["target"] == {
        "state": "on",
        "brightness_pct": 33.0,
    }
    assert "capturedDevs" in result.unmapped["state"]
    assert {warning.code for warning in result.warnings} >= {
        "legacy_behavior_disabled",
        "legacy_schema_requires_review",
        "unmapped_legacy_setting",
        "unmapped_legacy_state",
    }


def test_dispatch_rejects_non_lighting_child_instead_of_guessing() -> None:
    payload = _export()
    payload["appReplacements"]["45"]["appTypeName"] = "Rule Machine"  # type: ignore[index]
    payload["appReplacements"]["45"]["appName"] = "Rule Machine"  # type: ignore[index]

    with pytest.raises(HubitatImportError) as error:
        normalize_hubitat_lighting_export(payload)

    assert error.value.code == "unsupported_app"


def test_explicit_group_scene_and_transition_mappers_remain_paused() -> None:
    group = map_legacy_group_2_1(
        LegacyGroup21Input(
            name="Legacy group",
            controlled_devices=("1",),
            default_targets={"1": {"state": "on"}},
        ),
        device_entity_map={"1": "light.group_lamp"},
    )
    assert group.config["behavior"]["activator_group_on"] is True
    assert group.config["behavior"]["activator_type"] == "bulb"
    assert group.config["import_metadata"]["initially_paused"] is True
    assert [warning.code for warning in group.warnings] == [
        "activator_type_requires_review"
    ]

    scene = map_legacy_scene_1_2(
        LegacyScene12Input(
            name="Legacy scene",
            controlled_devices=("1",),
            captured_targets={"1": {"state": "on", "brightness_pct": 25}},
        ),
        device_entity_map={"1": "light.scene_lamp"},
    )
    assert scene.config["profiles"]["default"]["activation_targets"] == {
        "light.scene_lamp": {"state": "on", "brightness_pct": 25.0}
    }
    assert scene.config["behavior"]["activator_type"] == "dimmer"
    assert scene.config["import_metadata"]["initially_paused"] is True

    transition = map_legacy_scene_transition(
        LegacySceneTransitionInput(
            name="Legacy transition",
            controlled_devices=("1",),
            from_targets={"1": {"state": "on", "brightness_pct": 10}},
            to_targets={"1": {"state": "on", "brightness_pct": 90}},
            duration=30,
            interval=2,
        ),
        device_entity_map={"1": "light.transition_lamp"},
    )
    assert transition.config["scene_transition"] == {
        "enabled": False,
        "from_profile": "hubitat_transition_source",
        "to_profile": "active",
        "duration": 30.0,
        "interval": 2.0,
        "stop_entity": None,
    }
    assert transition.config["profiles"]["default"]["activation_targets"] == {
        "light.transition_lamp": {"state": "on", "brightness_pct": 90.0}
    }
    assert transition.config["profiles"]["hubitat_transition_source"][
        "activation_targets"
    ] == {"light.transition_lamp": {"state": "on", "brightness_pct": 10.0}}
    assert transition.config["behavior"]["activator_type"] == "dimmer"
    assert [warning.code for warning in transition.warnings] == [
        "legacy_transition_requires_review"
    ]

"""Contracts for the Auto Motion Lights v2 integration."""

from __future__ import annotations

import json
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntry
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.auto_motion_lights import const
from custom_components.auto_motion_lights.catalog import build_catalog
from custom_components.auto_motion_lights.config_flow import (
    AutoMotionLightsConfigFlow,
    RuleSubentryFlow,
    _activation_schema,
    _controlled_schema,
    _participation_schema,
    _provenance_schema,
    _turn_off_schema,
)
from custom_components.auto_motion_lights.drafts import RuleDraftError
from custom_components.auto_motion_lights.engine import (
    CanonicalAttributes,
    CanonicalStateEvent,
    ControlFlag,
    Operation,
    SetControlFlag,
    evaluate_shadow_rule,
)
from custom_components.auto_motion_lights.http import (
    _async_require_ingress_admin,
    _simulate_timeline,
    _simulation_inputs,
    _single_simulation_event,
)
from custom_components.auto_motion_lights.model import normalize_rule
from custom_components.auto_motion_lights.provenance import (
    EventOrigin,
    OriginClass,
    OriginConfidence,
    classify_origin,
    origin_matches_policy,
)
from custom_components.auto_motion_lights.sensor import AutoMotionLightsRuleSensor
from tests.config_entry_helpers import install_config_entries


@pytest.mark.asyncio
async def test_workspace_is_singleton_and_stores_current_schema(
    hass: HomeAssistant,
) -> None:
    flow = AutoMotionLightsConfigFlow()
    flow.hass = hass

    form = await flow.async_step_user()
    result = await flow.async_step_user({"create_workspace": True})

    assert form["type"] is FlowResultType.FORM
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {const.CONF_SCHEMA_VERSION: const.SCHEMA_VERSION}


def test_selectors_filter_by_hubitat_equivalent_capability() -> None:
    controlled = next(iter(_controlled_schema().schema.values()))
    assert controlled.config["filter"][0]["domain"] == const.CONTROLLED_DOMAINS
    assert controlled.config["multiple"] is True
    assert controlled.config["reorder"] is True

    activation = {
        str(getattr(marker, "schema", marker)): value
        for marker, value in _activation_schema().schema.items()
    }
    motion = activation[const.CONF_ACTIVATION_MOTION_ENTITIES]
    assert motion.config["filter"][0] == {
        "domain": ["binary_sensor"],
        "device_class": const.MOTION_DEVICE_CLASSES,
    }
    illuminance = activation[const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES]
    assert illuminance.config["filter"][0] == {
        "domain": ["sensor"],
        "device_class": ["illuminance"],
    }
    activation_threshold = activation[const.CONF_ACTIVATION_ILLUMINANCE_BELOW]
    assert activation_threshold.config["min"] == 0
    assert activation_threshold.config["mode"] == "box"
    assert activation_threshold.config["unit_of_measurement"] == "lx"
    presence = activation[const.CONF_ACTIVATION_PRESENCE_ENTITIES]
    assert presence.config["filter"] == [
        {"domain": ["person", "device_tracker"]},
        {
            "domain": ["binary_sensor"],
            "device_class": ["occupancy", "presence"],
        },
    ]
    assert const.CONF_DO_NOT_ACTIVATE in activation

    turn_off = {
        str(getattr(marker, "schema", marker)): value
        for marker, value in _turn_off_schema().schema.items()
    }
    assert const.CONF_TURN_OFF_EVEN_IF_PARTIAL in turn_off
    assert turn_off[const.CONF_TURN_OFF_ILLUMINANCE_ABOVE].config["min"] == 0
    for field in (
        const.CONF_TURN_OFF_BLOCK_ON_ENTITIES,
        const.CONF_ALL_OFF_ENTITIES,
    ):
        assert turn_off[field].config["filter"][0]["domain"] == const.STATEFUL_DOMAINS

    provenance = {
        str(getattr(marker, "schema", marker)): value
        for marker, value in _provenance_schema().schema.items()
    }
    assert const.CONF_MANUAL_OFF_LOCKOUT in provenance
    assert const.CONF_MANUAL_LEVEL_OVERRIDE in provenance
    assert const.CONF_ACTIVATION_LEVELS not in provenance


def test_model_normalizes_optional_illuminance_thresholds_fail_closed() -> None:
    valid = normalize_rule(
        {
            const.CONF_ACTIVATION_ILLUMINANCE_BELOW: 50,
            const.CONF_TURN_OFF_ILLUMINANCE_ABOVE: 80.5,
        }
    )
    assert valid[const.CONF_ACTIVATION_ILLUMINANCE_BELOW] == 50.0
    assert valid[const.CONF_TURN_OFF_ILLUMINANCE_ABOVE] == 80.5

    for value in (True, -1, float("inf"), float("nan"), "50"):
        normalized = normalize_rule({const.CONF_ACTIVATION_ILLUMINANCE_BELOW: value})
        assert normalized[const.CONF_ACTIVATION_ILLUMINANCE_BELOW] is None

    inverted = normalize_rule(
        {
            const.CONF_ACTIVATION_ILLUMINANCE_BELOW: 81,
            const.CONF_TURN_OFF_ILLUMINANCE_ABOVE: 80,
        }
    )
    assert inverted[const.CONF_ACTIVATION_ILLUMINANCE_BELOW] is None
    assert inverted[const.CONF_TURN_OFF_ILLUMINANCE_ABOVE] is None


def test_participation_picker_contains_only_controlled_outputs() -> None:
    controlled = ["light.kitchen", "switch.accent"]
    selectors = list(_participation_schema(controlled).schema.values())
    assert len(selectors) == 3
    assert all(item.config["include_entities"] == controlled for item in selectors)


@pytest.mark.asyncio
async def test_rule_flow_builds_complete_live_configuration(
    hass: HomeAssistant,
) -> None:
    entry = ConfigEntry(
        data={const.CONF_SCHEMA_VERSION: const.SCHEMA_VERSION},
        discovery_keys=MappingProxyType({}),
        domain=const.DOMAIN,
        entry_id="aml-native-create",
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title=const.NAME,
        unique_id=const.ROOT_UNIQUE_ID,
        version=1,
    )
    await install_config_entries(hass, [entry])
    area = ar.async_get(hass).async_get_or_create("Kitchen")
    hass.states.async_set("light.kitchen_ceiling", "off")
    hass.states.async_set("switch.kitchen_accent", "off")
    hass.states.async_set(
        "binary_sensor.kitchen_motion", "off", {"device_class": "motion"}
    )
    hass.states.async_set("switch.wall_paddle", "off")
    flow = RuleSubentryFlow()
    flow.hass = hass
    flow.handler = (entry.entry_id, const.SUBENTRY_TYPE_RULE)
    flow.context = {"source": "user"}

    controlled = await flow.async_step_user(
        {
            const.CONF_NAME: "Kitchen",
            const.CONF_ENABLED: True,
            const.CONF_AREA_IDS: [area.id],
        }
    )
    participation = await flow.async_step_controlled(
        {
            const.CONF_CONTROLLED_ENTITIES: [
                "light.kitchen_ceiling",
                "switch.kitchen_accent",
            ]
        }
    )
    activation = await flow.async_step_participation(
        {
            const.CONF_ACTIVATE_ENTITIES: ["light.kitchen_ceiling"],
            const.CONF_OFF_ENTITIES: [
                "light.kitchen_ceiling",
                "switch.kitchen_accent",
            ],
            const.CONF_FORCE_ENTITIES: ["switch.kitchen_accent"],
        }
    )
    turn_off = await flow.async_step_activation(
        {
            const.CONF_ACTIVATION_MOTION_ENTITIES: ["binary_sensor.kitchen_motion"],
            const.CONF_ACTIVATION_SWITCH_ON_ENTITIES: ["switch.wall_paddle"],
            const.CONF_DO_NOT_ACTIVATE: True,
        }
    )
    provenance = await flow.async_step_turn_off(
        {
            const.CONF_TURN_OFF_MOTION_ENTITIES: ["binary_sensor.kitchen_motion"],
            const.CONF_TURN_OFF_EVEN_IF_PARTIAL: True,
            const.CONF_TURN_OFF_BLOCK_ON_ENTITIES: ["switch.wall_paddle"],
            const.CONF_ALL_OFF_ENTITIES: ["light.kitchen_ceiling"],
            const.CONF_TURN_OFF_DELAY: {"minutes": 3},
        }
    )
    result = await flow.async_step_provenance(
        {
            const.CONF_ACTIVATION_SWITCH_ON_ORIGIN: (const.ORIGIN_POLICY_PHYSICAL_ONLY),
            const.CONF_ACTIVATION_SWITCH_OFF_ORIGIN: (const.ORIGIN_POLICY_ANY_EXTERNAL),
            const.CONF_TURN_OFF_SWITCH_ON_ORIGIN: const.ORIGIN_POLICY_ANY_EXTERNAL,
            const.CONF_TURN_OFF_SWITCH_OFF_ORIGIN: const.ORIGIN_POLICY_PHYSICAL_ONLY,
            const.CONF_MANUAL_OFF_ORIGIN: const.ORIGIN_POLICY_PHYSICAL_ONLY,
            const.CONF_MANUAL_OFF_LOCKOUT: True,
            const.CONF_MANUAL_LEVEL_ORIGIN: const.ORIGIN_POLICY_PHYSICAL_ONLY,
            const.CONF_MANUAL_LEVEL_OVERRIDE: True,
        }
    )

    assert controlled["step_id"] == "controlled"
    assert participation["step_id"] == "participation"
    assert activation["step_id"] == "activation"
    assert turn_off["step_id"] == "turn_off"
    assert provenance["step_id"] == "provenance"
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["unique_id"] == result["data"][const.CONF_RULE_ID]
    assert result["data"][const.CONF_ENABLED] is True
    assert result["data"][const.CONF_DO_NOT_ACTIVATE] is True
    assert result["data"][const.CONF_TURN_OFF_EVEN_IF_PARTIAL] is True
    assert result["data"][const.CONF_TURN_OFF_BLOCK_ON_ENTITIES] == [
        "switch.wall_paddle"
    ]
    assert result["data"][const.CONF_ALL_OFF_ENTITIES] == ["light.kitchen_ceiling"]
    assert result["data"][const.CONF_MANUAL_OFF_LOCKOUT] is True
    assert result["data"][const.CONF_MANUAL_LEVEL_OVERRIDE] is True
    assert result["data"][const.CONF_DEVICE_ROWS] == {
        "light.kitchen_ceiling": {"act": True, "off": True, "force": False},
        "switch.kitchen_accent": {"act": False, "off": True, "force": True},
    }


@pytest.mark.asyncio
async def test_native_rule_reconfigure_prefills_and_updates_the_same_subentry(
    hass: HomeAssistant,
) -> None:
    await ar.async_load(hass, load_empty=True)
    area = ar.async_get(hass).async_get_or_create("Kitchen")
    hass.states.async_set("light.kitchen", "off")
    hass.states.async_set("binary_sensor.motion", "off", {"device_class": "motion"})
    existing = normalize_rule(
        {
            const.CONF_RULE_ID: "kitchen-rule",
            const.CONF_NAME: "Kitchen",
            const.CONF_AREA_IDS: [area.id],
            const.CONF_CONTROLLED_ENTITIES: ["light.kitchen"],
            const.CONF_ACTIVATE_ENTITIES: ["light.kitchen"],
            const.CONF_OFF_ENTITIES: ["light.kitchen"],
            const.CONF_ACTIVATION_MOTION_ENTITIES: ["binary_sensor.motion"],
            const.CONF_ACTIVATION_TRIGGERS: [
                {"platform": "event", "event_type": "kitchen_motion"}
            ],
            const.CONF_TURN_OFF_DELAY: {"minutes": 3},
        }
    )
    entry = ConfigEntry(
        data={const.CONF_SCHEMA_VERSION: const.SCHEMA_VERSION},
        discovery_keys=MappingProxyType({}),
        domain=const.DOMAIN,
        entry_id="aml-native-reconfigure",
        minor_version=1,
        options={},
        source="user",
        subentries_data=[
            {
                "subentry_id": "kitchen-subentry",
                "data": existing,
                "subentry_type": const.SUBENTRY_TYPE_RULE,
                "title": "Kitchen",
                "unique_id": "kitchen-rule",
            }
        ],
        title=const.NAME,
        unique_id=const.ROOT_UNIQUE_ID,
        version=1,
    )
    await install_config_entries(hass, [entry])

    flow = RuleSubentryFlow()
    flow.hass = hass
    flow.handler = (entry.entry_id, const.SUBENTRY_TYPE_RULE)
    flow.context = {
        "source": SOURCE_RECONFIGURE,
        "subentry_id": "kitchen-subentry",
    }

    form = await flow.async_step_reconfigure()
    name_marker = next(
        marker
        for marker in form["data_schema"].schema
        if str(getattr(marker, "schema", marker)) == const.CONF_NAME
    )
    assert name_marker.description["suggested_value"] == "Kitchen"

    await flow.async_step_user(
        {
            const.CONF_NAME: "Kitchen revised",
            const.CONF_ENABLED: True,
            const.CONF_AREA_IDS: [area.id],
        }
    )
    await flow.async_step_controlled(
        {const.CONF_CONTROLLED_ENTITIES: ["light.kitchen"]}
    )
    await flow.async_step_participation(
        {
            const.CONF_ACTIVATE_ENTITIES: ["light.kitchen"],
            const.CONF_OFF_ENTITIES: ["light.kitchen"],
            const.CONF_FORCE_ENTITIES: [],
        }
    )
    await flow.async_step_activation(
        {const.CONF_ACTIVATION_MOTION_ENTITIES: ["binary_sensor.motion"]}
    )
    await flow.async_step_turn_off({const.CONF_TURN_OFF_DELAY: {"minutes": 4}})
    result = await flow.async_step_provenance(
        {
            const.CONF_ACTIVATION_SWITCH_ON_ORIGIN: const.ORIGIN_POLICY_ANY_EXTERNAL,
            const.CONF_ACTIVATION_SWITCH_OFF_ORIGIN: const.ORIGIN_POLICY_ANY_EXTERNAL,
            const.CONF_TURN_OFF_SWITCH_ON_ORIGIN: const.ORIGIN_POLICY_ANY_EXTERNAL,
            const.CONF_TURN_OFF_SWITCH_OFF_ORIGIN: const.ORIGIN_POLICY_ANY_EXTERNAL,
            const.CONF_MANUAL_OFF_ORIGIN: const.ORIGIN_POLICY_PHYSICAL_ONLY,
            const.CONF_MANUAL_LEVEL_ORIGIN: const.ORIGIN_POLICY_PHYSICAL_ONLY,
        }
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    updated = entry.subentries["kitchen-subentry"]
    assert updated.unique_id == "kitchen-rule"
    assert updated.title == "Kitchen revised"
    assert updated.data[const.CONF_TURN_OFF_DELAY] == {"minutes": 4}
    assert updated.data[const.CONF_ACTIVATION_TRIGGERS] == [
        {"platform": "event", "event_type": "kitchen_motion"}
    ]
    assert updated.data[const.CONF_ENABLED] is True


@pytest.mark.asyncio
async def test_rule_flow_rejects_unsupported_controlled_domains(
    hass: HomeAssistant,
) -> None:
    flow = RuleSubentryFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    await flow.async_step_user({const.CONF_NAME: "Unsafe", const.CONF_ENABLED: True})

    result = await flow.async_step_controlled(
        {const.CONF_CONTROLLED_ENTITIES: ["sensor.temperature"]}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {
        const.CONF_CONTROLLED_ENTITIES: "unsupported_controlled"
    }


def test_normalization_respects_enabled_and_removes_legacy_pilot_markers() -> None:
    config = normalize_rule(
        {
            const.CONF_NAME: "Attempted active rule",
            const.CONF_CONTROLLED_ENTITIES: ["light.one"],
            const.CONF_ACTIVATE_ENTITIES: ["light.one", "light.outside_scope"],
            const.CONF_ENABLED: False,
            "commands_enabled": True,
            "shadow_only": False,
        }
    )
    assert config[const.CONF_ENABLED] is False
    assert "commands_enabled" not in config
    assert "shadow_only" not in config
    assert config[const.CONF_ACTIVATE_ENTITIES] == ["light.one"]


def test_normalization_keeps_only_safe_activation_levels_for_act_lights() -> None:
    config = normalize_rule(
        {
            const.CONF_CONTROLLED_ENTITIES: ["light.kitchen", "switch.wall"],
            const.CONF_ACTIVATE_ENTITIES: ["light.kitchen", "switch.wall"],
            const.CONF_MANUAL_LEVEL_OVERRIDE: True,
            const.CONF_ACTIVATION_LEVELS: {
                "switch.wall": 25,
                "light.kitchen": 55,
                "light.not_active": 20,
                "light.bad id": 20,
                "light.bool": True,
                "light.nan": float("nan"),
                "light.over": 101,
            },
        }
    )

    assert config[const.CONF_MANUAL_LEVEL_OVERRIDE] is True
    assert config[const.CONF_ACTIVATION_LEVELS] == {"light.kitchen": 55.0}
    assert config[const.CONF_DEVICE_ROWS]["light.kitchen"] == {
        "act": True,
        "off": False,
        "force": False,
        "activation_level": 55.0,
    }
    assert "activation_level" not in config[const.CONF_DEVICE_ROWS]["switch.wall"]


def test_normalization_accepts_and_stably_deduplicates_trigger_mappings() -> None:
    trigger = {
        "platform": "event",
        "event_type": "custom_motion_event",
        "event_data": {"room": "kitchen"},
    }
    config = normalize_rule(
        {
            const.CONF_ACTIVATION_TRIGGERS: [trigger, trigger],
            const.CONF_TURN_OFF_TRIGGERS: [
                {"platform": "state", "entity_id": "input_boolean.away"}
            ],
        }
    )

    assert config[const.CONF_ACTIVATION_TRIGGERS] == [trigger]
    assert config[const.CONF_TURN_OFF_TRIGGERS] == [
        {"platform": "state", "entity_id": "input_boolean.away"}
    ]


def test_rule_sensor_counts_every_configured_mean() -> None:
    configured = {
        const.CONF_CONTROLLED_ENTITIES: ["light.one"],
        const.CONF_ACTIVATION_MOTION_ENTITIES: ["binary_sensor.motion"],
        const.CONF_ACTIVATION_CONTACT_OPEN_ENTITIES: ["binary_sensor.door"],
        const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES: ["sensor.lux"],
        const.CONF_ACTIVATION_PRESENCE_ENTITIES: ["person.someone"],
        const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES: ["sensor.lux"],
        const.CONF_TURN_OFF_PRESENCE_ENTITIES: ["person.someone"],
        const.CONF_TURN_OFF_SWITCH_OFF_ENTITIES: ["switch.wall"],
    }
    rule = SimpleNamespace(
        rule_id="rule",
        enabled=True,
        config=normalize_rule(configured),
        summary_payload=lambda: {
            "timer_mode": "autonomous",
            "autonomous_timers": True,
            "total_records": 0,
            "retained_records": 0,
            "last_sequence": 0,
            "last_event_id": None,
            "last_observed_at": None,
            "runtime_state": {},
            "error_count": 0,
            "last_error": None,
        },
    )
    runtime = SimpleNamespace(
        control_status=lambda: {"command_count": 0, "last_command_at": None}
    )
    entry = SimpleNamespace(entry_id="root")
    attributes = AutoMotionLightsRuleSensor(entry, rule, runtime).extra_state_attributes

    assert attributes["activation_means"] == 4
    assert attributes["turn_off_means"] == 3


@pytest.mark.parametrize(
    ("context", "expected"),
    [
        (Context(user_id="dashboard-user"), OriginClass.DASHBOARD),
        (Context(parent_id="automation-context"), OriginClass.AUTOMATION),
        (Context(), OriginClass.UNKNOWN),
        (None, OriginClass.UNKNOWN),
    ],
)
def test_context_never_guesses_physical(
    context: Context | None, expected: OriginClass
) -> None:
    origin = classify_origin(context)
    assert origin.origin_class is expected
    assert origin.origin_class is not OriginClass.PHYSICAL


def test_explicit_physical_and_digital_policy_truth_table() -> None:
    physical = classify_origin(Context(), explicit_origin=OriginClass.PHYSICAL)
    digital = classify_origin(Context(), explicit_origin=OriginClass.DIGITAL)
    unknown = classify_origin(Context())
    controller = classify_origin(Context(), internal_controller=True)

    assert origin_matches_policy(physical, const.ORIGIN_POLICY_PHYSICAL_ONLY)
    assert origin_matches_policy(physical, const.ORIGIN_POLICY_ANY_EXTERNAL)
    assert not origin_matches_policy(digital, const.ORIGIN_POLICY_PHYSICAL_ONLY)
    assert origin_matches_policy(digital, const.ORIGIN_POLICY_ANY_EXTERNAL)
    assert not origin_matches_policy(unknown, const.ORIGIN_POLICY_PHYSICAL_ONLY)
    assert origin_matches_policy(unknown, const.ORIGIN_POLICY_ANY_EXTERNAL)
    assert not origin_matches_policy(controller, const.ORIGIN_POLICY_ANY_EXTERNAL)


def test_only_explicit_physical_confidence_satisfies_physical_only() -> None:
    derived_physical = EventOrigin(
        OriginClass.PHYSICAL,
        OriginConfidence.DERIVED,
        None,
        None,
        None,
    )
    assert not origin_matches_policy(
        derived_physical, const.ORIGIN_POLICY_PHYSICAL_ONLY
    )


def test_v2_strings_and_translation_are_identical() -> None:
    component = Path(__file__).parents[1] / "custom_components" / const.DOMAIN
    strings = json.loads((component / "strings.json").read_text(encoding="utf-8"))
    english = json.loads(
        (component / "translations" / "en.json").read_text(encoding="utf-8")
    )
    assert strings == english


def test_v2_manifest_declares_single_workspace() -> None:
    manifest_path = (
        Path(__file__).parents[1] / "custom_components" / const.DOMAIN / "manifest.json"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["single_config_entry"] is True


@pytest.mark.asyncio
async def test_core_api_rechecks_the_actual_ingress_user_is_admin() -> None:
    users = {
        "admin-id": SimpleNamespace(is_active=True, is_admin=True),
        "regular-id": SimpleNamespace(is_active=True, is_admin=False),
        "inactive-admin-id": SimpleNamespace(is_active=False, is_admin=True),
    }
    auth = SimpleNamespace(async_get_user=AsyncMock(side_effect=users.get))
    hass = SimpleNamespace(auth=auth)

    await _async_require_ingress_admin(hass, "admin-id")  # type: ignore[arg-type]
    with pytest.raises(web.HTTPForbidden):
        await _async_require_ingress_admin(  # type: ignore[arg-type]
            hass, "regular-id"
        )
    with pytest.raises(web.HTTPForbidden):
        await _async_require_ingress_admin(  # type: ignore[arg-type]
            hass, "inactive-admin-id"
        )
    with pytest.raises(web.HTTPForbidden):
        await _async_require_ingress_admin(hass, None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_catalog_filters_by_capability_and_preserves_repair_items(
    hass: HomeAssistant,
) -> None:
    await ar.async_load(hass, load_empty=True)
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    registry = er.async_get(hass)
    await registry.async_load(load_empty=True)
    area = ar.async_get(hass).async_get_or_create("Kitchen")
    other_area = ar.async_get(hass).async_get_or_create("Office")

    def add(
        domain: str,
        object_id: str,
        state: str,
        *,
        device_class: str | None = None,
    ) -> str:
        entry = registry.async_get_or_create(
            domain,
            "auto_motion_lights_test",
            f"{domain}-{object_id}",
            suggested_object_id=object_id,
        )
        registry.async_update_entity(entry.entity_id, area_id=area.id)
        attributes = {
            "friendly_name": object_id.replace("_", " ").title(),
            **({"device_class": device_class} if device_class else {}),
        }
        hass.states.async_set(entry.entity_id, state, attributes)
        return entry.entity_id

    lamp = add("light", "ceiling_lamp", "off")
    unavailable_lamp = add("light", "missing_lamp", "unavailable")
    motion = add("binary_sensor", "motion", "off", device_class="motion")
    registry_motion = registry.async_get_or_create(
        "binary_sensor",
        "auto_motion_lights_test",
        "registry-motion",
        suggested_object_id="registry_motion",
        original_device_class="motion",
    )
    hass.states.async_set(registry_motion.entity_id, "off")
    add("sensor", "temperature", "72", device_class="temperature")
    lux = add("sensor", "illuminance", "14", device_class="illuminance")

    controlled = build_catalog(hass, kind="controlled", area_id=area.id)
    assert [item["entity_id"] for item in controlled["entities"]] == [lamp]

    repaired = build_catalog(
        hass,
        kind="controlled",
        area_id=area.id,
        retained=[unavailable_lamp],
    )
    repaired_row = next(
        item for item in repaired["entities"] if item["entity_id"] == unavailable_lamp
    )
    assert repaired_row["retained"] is True
    assert repaired_row["needs_repair"] == ["unavailable"]
    assert {item["area_id"] for item in repaired["areas"]} == {
        area.id,
        other_area.id,
    }

    missing = "switch.removed_completely"
    missing_row = build_catalog(
        hass,
        kind="controlled",
        area_id=other_area.id,
        retained=[missing, unavailable_lamp],
    )["entities"]
    missing_row = next(item for item in missing_row if item["entity_id"] == missing)
    assert missing_row["retained"] is True
    assert missing_row["needs_repair"] == [
        "missing_registry",
        "missing_state",
        "outside_selected_area",
    ]

    motion_catalog = build_catalog(hass, kind="motion")
    assert {item["entity_id"] for item in motion_catalog["entities"]} == {
        motion,
        registry_motion.entity_id,
    }
    lux_catalog = build_catalog(hass, kind="illuminance")
    assert [item["entity_id"] for item in lux_catalog["entities"]] == [lux]
    stateful = build_catalog(hass, kind="stateful", area_id=area.id)
    assert {item["entity_id"] for item in stateful["entities"]} == {lamp}


def test_catalog_rejects_unknown_filter_kind() -> None:
    with pytest.raises(ValueError, match="Unsupported catalog kind"):
        build_catalog(None, kind="everything")  # type: ignore[arg-type]


def _switch_rule(policy: str) -> dict[str, object]:
    return normalize_rule(
        {
            const.CONF_NAME: "Switch provenance",
            const.CONF_CONTROLLED_ENTITIES: ["light.target"],
            const.CONF_ACTIVATE_ENTITIES: ["light.target"],
            const.CONF_OFF_ENTITIES: ["light.target"],
            const.CONF_ACTIVATION_SWITCH_ON_ENTITIES: ["switch.wall"],
            const.CONF_ACTIVATION_SWITCH_ON_ORIGIN: policy,
        }
    )


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        (OriginClass.PHYSICAL, Operation.ACTIVATE),
        (OriginClass.DASHBOARD, Operation.NONE),
        (OriginClass.AUTOMATION, Operation.NONE),
        (OriginClass.DIGITAL, Operation.NONE),
        (OriginClass.UNKNOWN, Operation.NONE),
    ],
)
def test_shadow_engine_physical_only_truth_table(
    origin: OriginClass, expected: Operation
) -> None:
    normalized_origin = (
        classify_origin(Context())
        if origin is OriginClass.UNKNOWN
        else classify_origin(Context(), explicit_origin=origin)
    )
    decision = evaluate_shadow_rule(
        _switch_rule(const.ORIGIN_POLICY_PHYSICAL_ONLY),
        CanonicalStateEvent("switch.wall", "off", "on", normalized_origin),
    )
    assert decision.operation is expected
    assert decision.effects_suppressed is True
    assert decision.commands_enabled is False
    assert decision.targets == (
        ("light.target",) if expected is Operation.ACTIVATE else ()
    )


@pytest.mark.parametrize(
    "origin",
    [
        OriginClass.PHYSICAL,
        OriginClass.DASHBOARD,
        OriginClass.AUTOMATION,
        OriginClass.DIGITAL,
        OriginClass.UNKNOWN,
    ],
)
def test_shadow_engine_any_external_accepts_every_external_origin(
    origin: OriginClass,
) -> None:
    normalized_origin = (
        classify_origin(Context())
        if origin is OriginClass.UNKNOWN
        else classify_origin(Context(), explicit_origin=origin)
    )
    decision = evaluate_shadow_rule(
        _switch_rule(const.ORIGIN_POLICY_ANY_EXTERNAL),
        CanonicalStateEvent("switch.wall", "off", "on", normalized_origin),
    )
    assert decision.operation is Operation.ACTIVATE


def test_single_event_shadow_simulator_honors_do_not_activate() -> None:
    config = _switch_rule(const.ORIGIN_POLICY_ANY_EXTERNAL)
    config[const.CONF_DO_NOT_ACTIVATE] = True
    origin = classify_origin(Context(), explicit_origin=OriginClass.PHYSICAL)

    decision = evaluate_shadow_rule(
        config,
        CanonicalStateEvent("switch.wall", "off", "on", origin),
    )

    assert decision.operation is Operation.NONE
    assert decision.targets == ()
    assert "disabled by configuration" in decision.reason


def test_shadow_engine_suppresses_controller_recursion_and_same_state_reports() -> None:
    config = _switch_rule(const.ORIGIN_POLICY_ANY_EXTERNAL)
    controller = classify_origin(Context(), internal_controller=True)
    external = classify_origin(Context(), explicit_origin=OriginClass.PHYSICAL)

    recursive = evaluate_shadow_rule(
        config, CanonicalStateEvent("switch.wall", "off", "on", controller)
    )
    same_state = evaluate_shadow_rule(
        config, CanonicalStateEvent("switch.wall", "on", "on", external)
    )

    assert recursive.operation is Operation.NONE
    assert "recursively" in recursive.reason
    assert same_state.operation is Operation.NONE


def test_shadow_engine_motion_edges_select_act_and_off_targets() -> None:
    config = normalize_rule(
        {
            const.CONF_CONTROLLED_ENTITIES: ["light.one", "switch.two"],
            const.CONF_ACTIVATE_ENTITIES: ["light.one"],
            const.CONF_OFF_ENTITIES: ["light.one", "switch.two"],
            const.CONF_ACTIVATION_MOTION_ENTITIES: ["binary_sensor.motion"],
            const.CONF_TURN_OFF_MOTION_ENTITIES: ["binary_sensor.motion"],
        }
    )
    origin = classify_origin(Context())

    activated = evaluate_shadow_rule(
        config, CanonicalStateEvent("binary_sensor.motion", "off", "on", origin)
    )
    turned_off = evaluate_shadow_rule(
        config, CanonicalStateEvent("binary_sensor.motion", "on", "off", origin)
    )

    assert activated.operation is Operation.ACTIVATE
    assert activated.targets == ("light.one",)
    assert turned_off.operation is Operation.TURN_OFF
    assert turned_off.targets == ("light.one", "switch.two")


def test_shadow_engine_does_not_guess_order_for_conflicting_switch_means() -> None:
    config = normalize_rule(
        {
            const.CONF_CONTROLLED_ENTITIES: ["light.one"],
            const.CONF_ACTIVATE_ENTITIES: ["light.one"],
            const.CONF_OFF_ENTITIES: ["light.one"],
            const.CONF_ACTIVATION_SWITCH_ON_ENTITIES: ["switch.wall"],
            const.CONF_TURN_OFF_SWITCH_ON_ENTITIES: ["switch.wall"],
        }
    )
    origin = classify_origin(Context(), explicit_origin=OriginClass.PHYSICAL)
    decision = evaluate_shadow_rule(
        config, CanonicalStateEvent("switch.wall", "off", "on", origin)
    )
    assert decision.operation is Operation.CONFLICT
    assert decision.targets == ()
    assert "no ordering is guessed" in decision.reason


def test_timeline_simulator_exercises_delays_without_enabling_commands() -> None:
    config = normalize_rule(
        {
            const.CONF_CONTROLLED_ENTITIES: ["light.hall"],
            const.CONF_ACTIVATE_ENTITIES: ["light.hall"],
            const.CONF_ACTIVATION_MOTION_ENTITIES: ["binary_sensor.hall_motion"],
            const.CONF_ACTIVATION_DELAY: {"seconds": 5},
        }
    )
    inputs = _simulation_inputs(
        {
            "rule_id": "hall-rule",
            "steps": [
                {
                    "type": "event",
                    "at": 0,
                    "entity_id": "binary_sensor.hall_motion",
                    "old_state": "off",
                    "new_state": "on",
                    "origin": "physical",
                },
                {"type": "advance", "at": 4.999},
                {"type": "advance", "at": 5},
            ],
        }
    )

    payload = _simulate_timeline(config, "hall-rule", inputs)

    assert payload["schema_version"] == 2
    assert payload["simulation"] == {"device_commands_sent": False}
    assert payload["transitions"][1]["decisions"] == []
    assert payload["transitions"][2]["decisions"][0]["operation"] == "activate"
    assert payload["final_state"]["logical_active"] is True


def test_timeline_simulator_round_trips_simulator_only_control_inputs() -> None:
    inputs = _simulation_inputs(
        {
            "rule_id": "hall-rule",
            "steps": [
                {
                    "type": "control",
                    "at": 0,
                    "flag": "paused",
                    "enabled": True,
                },
                {
                    "type": "control",
                    "at": 1,
                    "flag": "activation_disabled",
                    "enabled": True,
                },
                {
                    "type": "control",
                    "at": 2,
                    "flag": "paused",
                    "enabled": False,
                },
                {
                    "type": "control",
                    "at": 3,
                    "flag": "off_disabled",
                    "enabled": True,
                },
            ],
        }
    )

    assert inputs == [
        SetControlFlag(0.0, ControlFlag.PAUSED, True, "simulator"),
        SetControlFlag(1.0, ControlFlag.ACTIVATION_DISABLED, True, "simulator"),
        SetControlFlag(2.0, ControlFlag.PAUSED, False, "simulator"),
        SetControlFlag(3.0, ControlFlag.OFF_DISABLED, True, "simulator"),
    ]

    payload = _simulate_timeline(normalize_rule({}), "hall-rule", inputs)

    assert [transition["input"] for transition in payload["transitions"]] == [
        {
            "type": "control",
            "at": 0.0,
            "flag": "paused",
            "enabled": True,
            "source": "simulator",
        },
        {
            "type": "control",
            "at": 1.0,
            "flag": "activation_disabled",
            "enabled": True,
            "source": "simulator",
        },
        {
            "type": "control",
            "at": 2.0,
            "flag": "paused",
            "enabled": False,
            "source": "simulator",
        },
        {
            "type": "control",
            "at": 3.0,
            "flag": "off_disabled",
            "enabled": True,
            "source": "simulator",
        },
    ]
    assert all(
        {"paused", "activation_disabled", "off_disabled"} <= set(transition["state"])
        for transition in payload["transitions"]
    )
    assert payload["final_state"]["paused"] is False
    assert payload["final_state"]["activation_disabled"] is True
    assert payload["final_state"]["off_disabled"] is True


def test_timeline_simulator_round_trips_strict_level_events_and_runtime_latch() -> None:
    config = normalize_rule(
        {
            const.CONF_CONTROLLED_ENTITIES: ["light.hall"],
            const.CONF_ACTIVATE_ENTITIES: ["light.hall"],
            const.CONF_OFF_ENTITIES: ["light.hall"],
            const.CONF_ACTIVATION_MOTION_ENTITIES: ["binary_sensor.motion"],
            const.CONF_MANUAL_LEVEL_OVERRIDE: True,
            const.CONF_ACTIVATION_LEVELS: {"light.hall": 40},
        }
    )
    inputs = _simulation_inputs(
        {
            "rule_id": "hall-rule",
            "steps": [
                {
                    "type": "event",
                    "at": 0,
                    "entity_id": "binary_sensor.motion",
                    "old_state": "off",
                    "new_state": "on",
                    "origin": "physical",
                },
                {
                    "type": "event",
                    "at": 1,
                    "entity_id": "light.hall",
                    "old_state": "on",
                    "new_state": "on",
                    "origin": "physical",
                    "event_kind": "level_changed",
                    "old_level_pct": 40,
                    "new_level_pct": 75.5,
                },
            ],
        }
    )

    assert inputs[1].old_attributes == CanonicalAttributes(level_pct=40.0)
    assert inputs[1].new_attributes == CanonicalAttributes(level_pct=75.5)
    payload = _simulate_timeline(config, "hall-rule", inputs)

    level_input = payload["transitions"][1]["input"]
    assert level_input["event_kind"] == "level_changed"
    assert level_input["old_level_pct"] == 40.0
    assert level_input["new_level_pct"] == 75.5
    assert payload["final_state"]["manual_level_override_latched"] is True
    assert payload["final_state"]["manual_off_latched"] is False


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"old_state": "off"}, "requires old_state and new_state on"),
        ({"old_level_pct": True}, "old_level_pct must be a percentage"),
        ({"new_level_pct": float("nan")}, "finite percentage"),
        ({"new_level_pct": 101}, "finite percentage"),
        ({"event_kind": ["level_changed"]}, "event_kind must be"),
    ],
)
def test_simulator_level_events_fail_closed(
    changes: dict[str, object], error: str
) -> None:
    step: dict[str, object] = {
        "type": "event",
        "at": 1,
        "entity_id": "light.hall",
        "old_state": "on",
        "new_state": "on",
        "origin": "physical",
        "event_kind": "level_changed",
        "old_level_pct": 40,
        "new_level_pct": 75,
    }
    step.update(changes)

    with pytest.raises(RuleDraftError, match=error):
        _simulation_inputs({"rule_id": "hall-rule", "steps": [step]})

    state_step = {
        "type": "event",
        "at": 1,
        "entity_id": "light.hall",
        "old_state": "on",
        "new_state": "on",
        "origin": "physical",
        "old_level_pct": 40,
    }
    with pytest.raises(RuleDraftError, match="Unsupported simulation field"):
        _simulation_inputs({"rule_id": "hall-rule", "steps": [state_step]})


def test_simulator_rejects_actions_bad_steps_and_backward_virtual_time() -> None:
    with pytest.raises(RuleDraftError, match="Unsupported simulation field"):
        _single_simulation_event(
            {
                "rule_id": "hall-rule",
                "entity_id": "switch.wall",
                "old_state": "off",
                "new_state": "on",
                "service": "light.turn_on",
            }
        )
    with pytest.raises(RuleDraftError, match="event, control, or clock advance"):
        _simulation_inputs(
            {
                "rule_id": "hall-rule",
                "steps": [{"type": "service", "at": 0}],
            }
        )

    for step, error in (
        (
            {
                "type": "control",
                "at": 0,
                "flag": "paused",
                "enabled": "true",
            },
            "enabled must be true or false",
        ),
        (
            {
                "type": "control",
                "at": 0,
                "flag": "other",
                "enabled": True,
            },
            "flag must be a supported control flag",
        ),
        (
            {
                "type": "control",
                "at": 0,
                "flag": "paused",
                "enabled": True,
                "source": "client",
            },
            "Unsupported simulation field: source",
        ),
        (
            {
                "type": "control",
                "at": -1,
                "flag": "paused",
                "enabled": True,
            },
            "at must be a finite nonnegative number",
        ),
    ):
        with pytest.raises(RuleDraftError, match=error):
            _simulation_inputs({"rule_id": "hall-rule", "steps": [step]})

    with pytest.raises(
        RuleDraftError, match="Control simulation inputs require timeline steps"
    ):
        _single_simulation_event(
            {
                "rule_id": "hall-rule",
                "type": "control",
                "at": 0,
                "flag": "paused",
                "enabled": True,
            }
        )

    inputs = _simulation_inputs(
        {
            "rule_id": "hall-rule",
            "steps": [
                {"type": "advance", "at": 2},
                {"type": "advance", "at": 1},
            ],
        }
    )
    with pytest.raises(ValueError, match="cannot move backward"):
        _simulate_timeline(normalize_rule({}), "hall-rule", inputs)

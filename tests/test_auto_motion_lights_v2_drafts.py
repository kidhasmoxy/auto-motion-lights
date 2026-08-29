"""Shadow-rule draft API contracts: validation, revisioning, and subentry CRUD."""

from __future__ import annotations

from types import MappingProxyType
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar

from custom_components.auto_motion_lights import const
from custom_components.auto_motion_lights.drafts import (
    RuleDraftError,
    config_revision,
    create_rule_subentry,
    remove_rule_subentry,
    rule_payload,
    update_rule_subentry,
    validate_rule_draft,
)
from custom_components.auto_motion_lights.http import (
    _draft_from_body,
    _require_current_revision,
    _revision_from_body,
    _StaleRevisionError,
)
from custom_components.auto_motion_lights.model import normalize_rule
from tests.config_entry_helpers import install_config_entries


def _entry() -> ConfigEntry:
    return ConfigEntry(
        data={const.CONF_SCHEMA_VERSION: const.SCHEMA_VERSION},
        discovery_keys=MappingProxyType({}),
        domain=const.DOMAIN,
        entry_id="aml-root",
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="Auto Motion Lights",
        unique_id=const.ROOT_UNIQUE_ID,
        version=1,
    )


async def _workspace(hass: HomeAssistant) -> tuple[ConfigEntry, str]:
    entry = _entry()
    await install_config_entries(hass, [entry])
    area = ar.async_get(hass).async_get_or_create("Kitchen")
    hass.states.async_set("light.kitchen", "off")
    hass.states.async_set("binary_sensor.motion", "off", {"device_class": "motion"})
    hass.states.async_set("binary_sensor.door", "off", {"device_class": "door"})
    hass.states.async_set("sensor.lux", "5", {"device_class": "illuminance"})
    hass.states.async_set("switch.wall", "off")
    return entry, area.id


def _draft(area_id: str, **overrides: Any) -> dict[str, Any]:
    draft: dict[str, Any] = {
        const.CONF_NAME: "Kitchen motion",
        const.CONF_AREA_IDS: [area_id],
        const.CONF_CONTROLLED_ENTITIES: ["light.kitchen"],
        const.CONF_ACTIVATE_ENTITIES: ["light.kitchen"],
        const.CONF_OFF_ENTITIES: ["light.kitchen"],
        const.CONF_ACTIVATION_MOTION_ENTITIES: ["binary_sensor.motion"],
        const.CONF_TURN_OFF_CONTACT_CLOSED_ENTITIES: ["binary_sensor.door"],
        const.CONF_TURN_OFF_DELAY: {"minutes": 3},
    }
    draft.update(overrides)
    return draft


@pytest.mark.asyncio
async def test_validation_is_pure_and_preserves_live_enablement(
    hass: HomeAssistant,
) -> None:
    entry, area_id = await _workspace(hass)
    raw = _draft(
        area_id,
        **{
            const.CONF_ENABLED: True,
            const.CONF_ACTIVATION_SWITCH_ON_ENTITIES: ["switch.wall"],
        },
    )

    validated = validate_rule_draft(hass, entry, raw)

    assert entry.subentries == {}
    assert validated.config[const.CONF_ENABLED] is True
    assert validated.config[const.CONF_DO_NOT_ACTIVATE] is False
    assert validated.config[const.CONF_TURN_OFF_EVEN_IF_PARTIAL] is False
    assert validated.config[const.CONF_TURN_OFF_BLOCK_ON_ENTITIES] == []
    assert validated.config[const.CONF_ALL_OFF_ENTITIES] == []
    assert validated.config[const.CONF_MANUAL_OFF_LOCKOUT] is False
    assert validated.config[const.CONF_MANUAL_LEVEL_OVERRIDE] is False
    assert validated.config[const.CONF_ACTIVATION_LEVELS] == {}
    assert validated.warnings == []


@pytest.mark.asyncio
async def test_validation_accepts_trigger_objects_without_treating_them_as_entities(
    hass: HomeAssistant,
) -> None:
    entry, area_id = await _workspace(hass)
    activation = {
        "trigger": "event",
        "event_type": "custom_motion_event",
        "event_data": {"room": "kitchen"},
    }
    turn_off = {
        "platform": "device",
        "domain": "zwave_js",
        "device_id": "zwave-keypad-device",
        "type": "event.value_notification.central_scene",
        "subtype": "scene_002",
    }

    validated = validate_rule_draft(
        hass,
        entry,
        _draft(
            area_id,
            **{
                const.CONF_ACTIVATION_TRIGGERS: [activation],
                const.CONF_TURN_OFF_TRIGGERS: [turn_off],
            },
        ),
    )

    assert validated.config[const.CONF_ACTIVATION_TRIGGERS] == [activation]
    assert validated.config[const.CONF_TURN_OFF_TRIGGERS] == [turn_off]


@pytest.mark.parametrize(
    "trigger",
    [
        {"trigger": "state", "entity_id": "input_boolean.away", "to": "on"},
        {
            "trigger": "event",
            "event_type": "button_event",
            "sequence": [{"action": "light.turn_on"}],
        },
    ],
)
@pytest.mark.asyncio
async def test_validation_rejects_unsupported_or_action_shaped_live_triggers(
    hass: HomeAssistant, trigger: dict[str, object]
) -> None:
    entry, area_id = await _workspace(hass)

    with pytest.raises(RuleDraftError):
        validate_rule_draft(
            hass,
            entry,
            _draft(area_id, **{const.CONF_ACTIVATION_TRIGGERS: [trigger]}),
        )


@pytest.mark.asyncio
async def test_illuminance_thresholds_are_required_typed_and_ordered(
    hass: HomeAssistant,
) -> None:
    entry, area_id = await _workspace(hass)
    valid = validate_rule_draft(
        hass,
        entry,
        _draft(
            area_id,
            **{
                const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES: ["sensor.lux"],
                const.CONF_ACTIVATION_ILLUMINANCE_BELOW: 50,
                const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES: ["sensor.lux"],
                const.CONF_TURN_OFF_ILLUMINANCE_ABOVE: 80,
            },
        ),
    )
    assert valid.config[const.CONF_ACTIVATION_ILLUMINANCE_BELOW] == 50.0
    assert valid.config[const.CONF_TURN_OFF_ILLUMINANCE_ABOVE] == 80.0

    invalid = [
        _draft(
            area_id,
            **{const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES: ["sensor.lux"]},
        ),
        _draft(
            area_id,
            **{const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES: ["sensor.lux"]},
        ),
        *[
            _draft(
                area_id,
                **{
                    const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES: ["sensor.lux"],
                    const.CONF_ACTIVATION_ILLUMINANCE_BELOW: value,
                },
            )
            for value in (True, -1, float("inf"), float("nan"), "50")
        ],
        _draft(
            area_id,
            **{
                const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES: ["sensor.lux"],
                const.CONF_ACTIVATION_ILLUMINANCE_BELOW: 81,
                const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES: ["sensor.lux"],
                const.CONF_TURN_OFF_ILLUMINANCE_ABOVE: 80,
            },
        ),
    ]
    for draft in invalid:
        with pytest.raises(RuleDraftError):
            validate_rule_draft(hass, entry, draft)


@pytest.mark.asyncio
async def test_validation_rejects_unknown_fields_invalid_scopes_and_wrong_capability(
    hass: HomeAssistant,
) -> None:
    entry, area_id = await _workspace(hass)

    for bad in (
        _draft(area_id, action={"service": "light.turn_on"}),
        _draft("not-a-real-area"),
        _draft(area_id, **{const.CONF_CONTROLLED_ENTITIES: ["sensor.lux"]}),
        _draft(area_id, **{const.CONF_ACTIVATION_MOTION_ENTITIES: ["sensor.lux"]}),
        _draft(area_id, **{const.CONF_TURN_OFF_DELAY: {"minutes": -1}}),
        _draft(
            area_id,
            **{const.CONF_ACTIVATION_SWITCH_ON_ORIGIN: "physical_or_maybe"},
        ),
    ):
        with pytest.raises(RuleDraftError):
            validate_rule_draft(hass, entry, bad)


@pytest.mark.asyncio
async def test_validation_keeps_repair_lane_and_reports_ambiguous_overlaps(
    hass: HomeAssistant,
) -> None:
    entry, area_id = await _workspace(hass)
    hass.states.async_set("switch.unavailable", "unavailable")
    draft = _draft(
        area_id,
        **{
            const.CONF_CONTROLLED_ENTITIES: ["light.kitchen", "switch.unavailable"],
            const.CONF_ACTIVATE_ENTITIES: ["light.kitchen"],
            const.CONF_OFF_ENTITIES: ["light.kitchen", "switch.unavailable"],
            const.CONF_ACTIVATION_SWITCH_ON_ENTITIES: ["switch.wall"],
            const.CONF_TURN_OFF_SWITCH_ON_ENTITIES: ["switch.wall"],
        },
    )

    validated = validate_rule_draft(hass, entry, draft)

    assert {warning["code"] for warning in validated.warnings} == {
        "unavailable",
        "ambiguous_event_overlap",
    }
    assert validated.config[const.CONF_OFF_ENTITIES] == [
        "light.kitchen",
        "switch.unavailable",
    ]


@pytest.mark.asyncio
async def test_subentry_crud_has_stable_revisions_and_live_enablement(
    hass: HomeAssistant,
) -> None:
    entry, area_id = await _workspace(hass)
    created = create_rule_subentry(
        hass, entry, validate_rule_draft(hass, entry, _draft(area_id)).config
    )
    first_payload = rule_payload(hass, created, entry=entry)
    assert len(first_payload["revision"]) == 64
    assert first_payload["revision"] == config_revision(first_payload["config"])
    assert first_payload["name"] == "Kitchen motion"
    assert first_payload["config"][const.CONF_ENABLED] is True

    revised = _draft(area_id, **{const.CONF_NAME: "Kitchen revised"})
    updated = update_rule_subentry(
        hass,
        entry,
        created,
        validate_rule_draft(
            hass, entry, revised, except_subentry_id=created.subentry_id
        ).config,
    )
    second_payload = rule_payload(hass, updated, entry=entry)
    assert second_payload["revision"] != first_payload["revision"]
    assert second_payload["config"][const.CONF_RULE_ID] == first_payload["rule_id"]

    remove_rule_subentry(hass, entry, updated)
    assert entry.subentries == {}


@pytest.mark.asyncio
async def test_revision_and_envelope_contract_reject_stale_or_extra_mutations(
    hass: HomeAssistant,
) -> None:
    entry, area_id = await _workspace(hass)
    created = create_rule_subentry(
        hass, entry, validate_rule_draft(hass, entry, _draft(area_id)).config
    )
    payload = rule_payload(hass, created, entry=entry)

    _require_current_revision(created, payload["revision"])
    with pytest.raises(_StaleRevisionError):
        _require_current_revision(created, "0" * 64)
    assert (
        _draft_from_body(
            {"revision": payload["revision"], "config": _draft(area_id)},
            allow_revision=True,
        )[const.CONF_NAME]
        == "Kitchen motion"
    )
    assert (
        _draft_from_body(
            {"expected_revision": payload["revision"], "draft": _draft(area_id)},
            allow_revision=True,
        )[const.CONF_NAME]
        == "Kitchen motion"
    )
    assert (
        _revision_from_body({"expected_revision": payload["revision"]})
        == payload["revision"]
    )
    assert (
        _draft_from_body(
            {"draft": _draft(area_id), "rule_id": payload["rule_id"]},
            allow_rule_id=True,
        )[const.CONF_NAME]
        == "Kitchen motion"
    )
    with pytest.raises(RuleDraftError):
        _draft_from_body({"config": _draft(area_id), "service": "light.turn_on"})
    with pytest.raises(RuleDraftError):
        _revision_from_body({"revision": "one", "expected_revision": "two"})


@pytest.mark.asyncio
async def test_timer_draft_fields_are_validated_and_preserved(
    hass: HomeAssistant,
) -> None:
    entry, area_id = await _workspace(hass)
    raw = _draft(
        area_id,
        **{
            const.CONF_ACTIVATION_DELAY: {"seconds": 2.5},
            const.CONF_ALL_MOTION_STAY_ENTITIES: ["binary_sensor.motion"],
            const.CONF_MOTION_STAY: {"seconds": 5},
            const.CONF_ELAPSED_TURN_OFF: {"minutes": 10},
            const.CONF_ELAPSED_FROM: const.ELAPSED_FROM_FIRST,
            const.CONF_BLOCK_WHILE_STAYS_PENDING: True,
            const.CONF_BLOCK_WHILE_MOTION_ACTIVE: True,
            const.CONF_BLOCKING_MOTION_ENTITIES: ["binary_sensor.motion"],
            const.CONF_DO_NOT_ACTIVATE: True,
            const.CONF_TURN_OFF_EVEN_IF_PARTIAL: True,
            const.CONF_TURN_OFF_BLOCK_ON_ENTITIES: ["switch.wall", "light.kitchen"],
            const.CONF_ALL_OFF_ENTITIES: ["light.kitchen", "switch.wall"],
            const.CONF_MANUAL_OFF_LOCKOUT: True,
            const.CONF_MANUAL_LEVEL_OVERRIDE: True,
            const.CONF_ACTIVATION_LEVELS: {"light.kitchen": 42.5},
        },
    )

    config = validate_rule_draft(hass, entry, raw).config

    assert config[const.CONF_ACTIVATION_DELAY] == {"seconds": 2.5}
    assert config[const.CONF_ALL_MOTION_STAY_ENTITIES] == ["binary_sensor.motion"]
    assert config[const.CONF_ELAPSED_FROM] == const.ELAPSED_FROM_FIRST
    assert config[const.CONF_BLOCK_WHILE_STAYS_PENDING] is True
    assert config[const.CONF_DO_NOT_ACTIVATE] is True
    assert config[const.CONF_TURN_OFF_EVEN_IF_PARTIAL] is True
    assert config[const.CONF_MANUAL_OFF_LOCKOUT] is True
    assert config[const.CONF_MANUAL_LEVEL_OVERRIDE] is True
    assert config[const.CONF_ACTIVATION_LEVELS] == {"light.kitchen": 42.5}
    assert config[const.CONF_DEVICE_ROWS]["light.kitchen"]["activation_level"] == 42.5
    assert config[const.CONF_TURN_OFF_BLOCK_ON_ENTITIES] == [
        "switch.wall",
        "light.kitchen",
    ]
    assert config[const.CONF_ALL_OFF_ENTITIES] == ["light.kitchen", "switch.wall"]

    for field, value in (
        (const.CONF_ACTIVATION_DELAY, {"seconds": float("nan")}),
        (const.CONF_MOTION_STAY, {"seconds": -1}),
        (const.CONF_ELAPSED_FROM, "middle"),
        (const.CONF_BLOCK_WHILE_MOTION_ACTIVE, "yes"),
        (const.CONF_ALL_MOTION_STAY_ENTITIES, ["binary_sensor.door"]),
        (const.CONF_DO_NOT_ACTIVATE, "yes"),
        (const.CONF_MANUAL_OFF_LOCKOUT, "yes"),
        (const.CONF_MANUAL_LEVEL_OVERRIDE, "yes"),
        (const.CONF_ACTIVATION_LEVELS, []),
        (const.CONF_ACTIVATION_LEVELS, {"light.kitchen": True}),
        (const.CONF_ACTIVATION_LEVELS, {"light.kitchen": float("nan")}),
        (const.CONF_ACTIVATION_LEVELS, {"light.kitchen": 101}),
        (const.CONF_ACTIVATION_LEVELS, {"light.bad id": 50}),
        (const.CONF_ACTIVATION_LEVELS, {"light.not_controlled": 50}),
        (const.CONF_TURN_OFF_BLOCK_ON_ENTITIES, ["binary_sensor.motion"]),
        (const.CONF_ALL_OFF_ENTITIES, ["binary_sensor.motion"]),
    ):
        with pytest.raises(RuleDraftError):
            validate_rule_draft(hass, entry, _draft(area_id, **{field: value}))

    with pytest.raises(RuleDraftError):
        validate_rule_draft(
            hass,
            entry,
            _draft(
                area_id,
                **{
                    const.CONF_CONTROLLED_ENTITIES: ["light.kitchen", "switch.wall"],
                    const.CONF_ACTIVATE_ENTITIES: ["light.kitchen", "switch.wall"],
                    const.CONF_ACTIVATION_LEVELS: {"switch.wall": 50},
                },
            ),
        )

    with pytest.raises(RuleDraftError):
        validate_rule_draft(
            hass,
            entry,
            _draft(
                area_id,
                **{
                    const.CONF_ACTIVATE_ENTITIES: [],
                    const.CONF_ACTIVATION_LEVELS: {"light.kitchen": 50},
                },
            ),
        )


@pytest.mark.asyncio
async def test_new_missing_entities_are_rejected_but_legacy_repair_items_survive(
    hass: HomeAssistant,
) -> None:
    entry, area_id = await _workspace(hass)
    legacy_config = normalize_rule(
        _draft(
            area_id,
            **{
                const.CONF_NAME: "Legacy repair",
                const.CONF_CONTROLLED_ENTITIES: ["light.kitchen", "switch.stale"],
                const.CONF_OFF_ENTITIES: ["light.kitchen", "switch.stale"],
                const.CONF_TURN_OFF_BLOCK_ON_ENTITIES: ["switch.stale"],
                const.CONF_ALL_OFF_ENTITIES: ["switch.stale"],
            },
        )
    )
    legacy_config[const.CONF_RULE_ID] = "legacy-rule"
    legacy = ConfigSubentry(
        data=MappingProxyType(legacy_config),
        subentry_type=const.SUBENTRY_TYPE_RULE,
        title="Legacy repair",
        unique_id="legacy-rule",
    )
    assert hass.config_entries.async_add_subentry(entry, legacy)

    with pytest.raises(RuleDraftError, match=r"missing entity: switch\.new_missing"):
        validate_rule_draft(
            hass,
            entry,
            _draft(
                area_id,
                **{
                    const.CONF_CONTROLLED_ENTITIES: [
                        "light.kitchen",
                        "switch.new_missing",
                    ],
                    const.CONF_OFF_ENTITIES: [
                        "light.kitchen",
                        "switch.new_missing",
                    ],
                },
            ),
        )

    with pytest.raises(RuleDraftError, match=r"missing entity: switch\.new_missing"):
        validate_rule_draft(
            hass,
            entry,
            _draft(
                area_id,
                **{const.CONF_TURN_OFF_BLOCK_ON_ENTITIES: ["switch.new_missing"]},
            ),
        )

    repaired = validate_rule_draft(
        hass,
        entry,
        _draft(
            area_id,
            **{
                const.CONF_NAME: "Legacy repair revised",
                const.CONF_CONTROLLED_ENTITIES: ["light.kitchen", "switch.stale"],
                const.CONF_OFF_ENTITIES: ["light.kitchen", "switch.stale"],
                const.CONF_TURN_OFF_BLOCK_ON_ENTITIES: ["switch.stale"],
                const.CONF_ALL_OFF_ENTITIES: ["switch.stale"],
            },
        ),
        except_subentry_id=legacy.subentry_id,
    )
    assert {
        (warning["code"], warning.get("entity_id")) for warning in repaired.warnings
    } >= {("missing_state", "switch.stale")}
    stale_warning = next(
        warning
        for warning in repaired.warnings
        if warning["code"] == "missing_state" and warning["entity_id"] == "switch.stale"
    )
    assert {
        const.CONF_TURN_OFF_BLOCK_ON_ENTITIES,
        const.CONF_ALL_OFF_ENTITIES,
    } <= set(stale_warning["fields"])


@pytest.mark.asyncio
async def test_enabled_output_overlap_is_rejected_but_disabled_draft_is_repairable(
    hass: HomeAssistant,
) -> None:
    entry, area_id = await _workspace(hass)
    first = create_rule_subentry(
        hass, entry, validate_rule_draft(hass, entry, _draft(area_id)).config
    )
    with pytest.raises(RuleDraftError, match="cannot share controlled outputs"):
        validate_rule_draft(
            hass,
            entry,
            _draft(area_id, **{const.CONF_NAME: "Kitchen second"}),
        )
    second_draft = validate_rule_draft(
        hass,
        entry,
        _draft(
            area_id,
            **{
                const.CONF_NAME: "Kitchen second",
                const.CONF_ENABLED: False,
            },
        ),
    )

    expected = {
        "code": "controlled_output_overlap",
        "entity_id": "light.kitchen",
        "other_rules": [
            {
                "rule_id": str(first.unique_id),
                "subentry_id": first.subentry_id,
                "name": "Kitchen motion",
            }
        ],
    }
    assert expected in second_draft.warnings

    second = create_rule_subentry(hass, entry, second_draft.config)
    first_payload = rule_payload(hass, first, entry=entry)
    assert first_payload["warnings"] == [
        {
            "code": "controlled_output_overlap",
            "entity_id": "light.kitchen",
            "other_rules": [
                {
                    "rule_id": str(second.unique_id),
                    "subentry_id": second.subentry_id,
                    "name": "Kitchen second",
                }
            ],
        }
    ]

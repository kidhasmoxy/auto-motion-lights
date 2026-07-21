"""Compatibility coverage for directions on Hubitat's public feature page."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Event, HomeAssistant, State

from custom_components.room_lighting import const
from custom_components.room_lighting import controller as controller_module
from custom_components.room_lighting.config_flow import (
    RoomLightingConfigFlow,
    RoomLightingOptionsFlow,
)
from custom_components.room_lighting.controller import RoomLightingController
from custom_components.room_lighting.model import DEFAULT_CONFIG, normalize_config

_DIRECTION_CASES = (
    (
        "activation",
        const.CONF_CONTACT_CLOSE_ENTITIES,
        "binary_sensor.activation_close",
        "on",
        "off",
        "binary_sensor.activation_close closed",
        "contact",
    ),
    (
        "activation",
        const.CONF_LOCK_ENTITIES,
        "lock.activation_unlock",
        "locked",
        "unlocked",
        "lock.activation_unlock unlocked",
        "lock",
    ),
    (
        "activation",
        const.CONF_LOCK_LOCKED_ENTITIES,
        "lock.activation_lock",
        "unlocked",
        "locked",
        "lock.activation_lock locked",
        "lock",
    ),
    (
        "turn_off",
        const.CONF_ANY_CONTACT_ENTITIES,
        "binary_sensor.off_close",
        "on",
        "off",
        "binary_sensor.off_close closed",
        "contact_any",
    ),
    (
        "turn_off",
        const.CONF_ANY_CONTACT_OPEN_ENTITIES,
        "binary_sensor.off_open",
        "off",
        "on",
        "binary_sensor.off_open opened",
        "contact_any",
    ),
    (
        "turn_off",
        const.CONF_LOCK_LOCKED_ENTITIES,
        "lock.off_lock",
        "unlocked",
        "locked",
        "lock.off_lock locked",
        "lock",
    ),
    (
        "turn_off",
        const.CONF_LOCK_UNLOCKED_ENTITIES,
        "lock.off_unlock",
        "locked",
        "unlocked",
        "lock.off_unlock unlocked",
        "lock",
    ),
)


def _schema_fields(schema: Any) -> dict[str, Any]:
    """Index one form schema by its user-facing key."""
    return {
        str(getattr(marker, "schema", marker)): field_selector
        for marker, field_selector in schema.schema.items()
    }


def _state_event(entity_id: str, old: str | None, new: str) -> Event:
    """Build a state_changed event with an optional prior state."""
    return Event(
        "state_changed",
        {
            "entity_id": entity_id,
            "old_state": State(entity_id, old) if old is not None else None,
            "new_state": State(entity_id, new),
        },
    )


def _controller_for_direction(
    make_controller: Callable[..., RoomLightingController],
    section: str,
    field: str,
    entity_id: str,
) -> RoomLightingController:
    """Build a controller with exactly one directional means selected."""
    return make_controller(normalize_config({section: {field: [entity_id]}}))


def test_direction_defaults_are_explicit_and_legacy_unlock_is_preserved() -> None:
    """Normalization adds new lists without changing the legacy unlock field."""
    config = normalize_config(
        {const.CONF_ACTIVATION: {const.CONF_LOCK_ENTITIES: ["lock.legacy_unlock"]}}
    )

    assert config[const.CONF_ACTIVATION][const.CONF_LOCK_ENTITIES] == [
        "lock.legacy_unlock"
    ]
    assert config[const.CONF_ACTIVATION][const.CONF_LOCK_LOCKED_ENTITIES] == []
    assert config[const.CONF_TURN_OFF][const.CONF_ANY_CONTACT_OPEN_ENTITIES] == []
    assert config[const.CONF_TURN_OFF][const.CONF_LOCK_LOCKED_ENTITIES] == []
    assert config[const.CONF_TURN_OFF][const.CONF_LOCK_UNLOCKED_ENTITIES] == []
    assert DEFAULT_CONFIG[const.CONF_ACTIVATION][const.CONF_LOCK_ENTITIES] == []


@pytest.mark.asyncio
async def test_real_config_and_options_forms_expose_documented_directions(
    hass: HomeAssistant,
) -> None:
    """Normalized creation and editing forms render every direction selector."""
    config_flow = RoomLightingConfigFlow()
    config_flow.hass = hass
    activation = _schema_fields(
        (await config_flow.async_step_activation())["data_schema"]
    )
    turn_off = _schema_fields((await config_flow.async_step_turn_off())["data_schema"])

    options_flow = RoomLightingOptionsFlow()
    options_flow.hass = hass
    options_flow._config = normalize_config(None)
    options_activation = _schema_fields(
        (await options_flow.async_step_activation())["data_schema"]
    )
    options_turn_off = _schema_fields(
        (await options_flow.async_step_turn_off())["data_schema"]
    )

    activation_keys = {
        const.CONF_CONTACT_CLOSE_ENTITIES,
        const.CONF_LOCK_ENTITIES,
        const.CONF_LOCK_LOCKED_ENTITIES,
    }
    turn_off_keys = {
        const.CONF_ANY_CONTACT_ENTITIES,
        const.CONF_ANY_CONTACT_OPEN_ENTITIES,
        const.CONF_ALL_CONTACT_ENTITIES,
        const.CONF_LOCK_LOCKED_ENTITIES,
        const.CONF_LOCK_UNLOCKED_ENTITIES,
    }
    assert activation_keys <= activation.keys()
    assert activation_keys <= options_activation.keys()
    assert turn_off_keys <= turn_off.keys()
    assert turn_off_keys <= options_turn_off.keys()
    for fields, keys in (
        (activation, {const.CONF_LOCK_ENTITIES, const.CONF_LOCK_LOCKED_ENTITIES}),
        (
            turn_off,
            {const.CONF_LOCK_LOCKED_ENTITIES, const.CONF_LOCK_UNLOCKED_ENTITIES},
        ),
    ):
        for key in keys:
            assert fields[key].config["filter"][0]["domain"] == ["lock"]


def test_documented_direction_strings_are_mirrored_and_candid() -> None:
    """Both translation surfaces identify the source and evidence boundary."""
    component = Path(__file__).parents[1] / "custom_components" / const.DOMAIN
    strings_path = component / "strings.json"
    translation_path = component / "translations" / "en.json"
    assert strings_path.read_bytes() == translation_path.read_bytes()
    payload = json.loads(strings_path.read_text(encoding="utf-8"))

    section_fields: Mapping[str, set[str]] = {
        const.CONF_ACTIVATION: {
            const.CONF_CONTACT_CLOSE_ENTITIES,
            const.CONF_LOCK_LOCKED_ENTITIES,
        },
        const.CONF_TURN_OFF: {
            const.CONF_ANY_CONTACT_OPEN_ENTITIES,
            const.CONF_LOCK_LOCKED_ENTITIES,
            const.CONF_LOCK_UNLOCKED_ENTITIES,
        },
    }
    for workflow in ("config", "options"):
        for section, fields in section_fields.items():
            step = payload[workflow]["step"][section]
            assert fields <= step["data"].keys()
            assert fields <= step["data_description"].keys()
            for field in fields:
                label = step["data"][field]
                description = step["data_description"][field]
                assert "documented compatibility" in label
                assert "public documented feature surface" in description
                assert "pinned v1.2.3 menu evidence" in description


def test_all_direction_entities_are_subscribed(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every compatibility selector participates in state-change tracking."""
    selected = {
        "binary_sensor.activation_close",
        "lock.activation_unlock",
        "lock.activation_lock",
        "binary_sensor.off_close",
        "binary_sensor.off_open",
        "binary_sensor.off_stays_close",
        "lock.off_lock",
        "lock.off_unlock",
    }
    controller = make_controller(
        normalize_config(
            {
                const.CONF_ACTIVATION: {
                    const.CONF_CONTACT_CLOSE_ENTITIES: [
                        "binary_sensor.activation_close"
                    ],
                    const.CONF_LOCK_ENTITIES: ["lock.activation_unlock"],
                    const.CONF_LOCK_LOCKED_ENTITIES: ["lock.activation_lock"],
                },
                const.CONF_TURN_OFF: {
                    const.CONF_ANY_CONTACT_ENTITIES: ["binary_sensor.off_close"],
                    const.CONF_ANY_CONTACT_OPEN_ENTITIES: ["binary_sensor.off_open"],
                    const.CONF_ALL_CONTACT_ENTITIES: ["binary_sensor.off_stays_close"],
                    const.CONF_LOCK_LOCKED_ENTITIES: ["lock.off_lock"],
                    const.CONF_LOCK_UNLOCKED_ENTITIES: ["lock.off_unlock"],
                },
            }
        )
    )
    subscribed: list[str] = []

    def capture_listener(
        _hass: HomeAssistant,
        entity_ids: list[str],
        _listener: Callable[..., Any],
    ) -> Callable[[], None]:
        subscribed.extend(entity_ids)
        return lambda: None

    monkeypatch.setattr(
        controller_module, "async_track_state_change_event", capture_listener
    )

    controller._attach_state_listener()

    assert set(subscribed) == selected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("section", "field", "entity_id", "old", "new", "reason", "source_kind"),
    _DIRECTION_CASES,
)
async def test_each_configured_direction_fires_only_its_operation(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    field: str,
    entity_id: str,
    old: str,
    new: str,
    reason: str,
    source_kind: str,
) -> None:
    """Every documented and legacy direction dispatches its exact edge."""
    controller = _controller_for_direction(make_controller, section, field, entity_id)
    activate = AsyncMock(return_value=True)
    turn_off = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_activate", activate)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)

    await controller._async_handle_state_event(_state_event(entity_id, old, new))

    operation = activate if section == const.CONF_ACTIVATION else turn_off
    opposite = turn_off if section == const.CONF_ACTIVATION else activate
    operation.assert_awaited_once()
    assert operation.await_args.kwargs["reason"] == reason
    assert operation.await_args.kwargs["source_kind"] == source_kind
    if section == const.CONF_ACTIVATION:
        assert operation.await_args.kwargs["source_entity"] == entity_id
    opposite.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("section", "field", "entity_id", "opposite", "target", "_reason", "_kind"),
    _DIRECTION_CASES,
)
@pytest.mark.parametrize("edge", ["reverse", "repeat_target", "repeat_opposite"])
async def test_reverse_and_non_edges_never_fire(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    field: str,
    entity_id: str,
    opposite: str,
    target: str,
    _reason: str,
    _kind: str,
    edge: str,
) -> None:
    """Reverse transitions and repeated states cannot impersonate an edge."""
    controller = _controller_for_direction(make_controller, section, field, entity_id)
    activate = AsyncMock(return_value=True)
    turn_off = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_activate", activate)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)
    old, new = {
        "reverse": (target, opposite),
        "repeat_target": (target, target),
        "repeat_opposite": (opposite, opposite),
    }[edge]

    await controller._async_handle_state_event(_state_event(entity_id, old, new))

    activate.assert_not_awaited()
    turn_off.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("section", "field", "entity_id", "opposite", "target", "_reason", "_kind"),
    _DIRECTION_CASES,
)
@pytest.mark.parametrize("unknown_state", [None, "unknown", "unavailable"])
async def test_startup_or_recovery_into_target_fails_closed(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    field: str,
    entity_id: str,
    opposite: str,
    target: str,
    _reason: str,
    _kind: str,
    unknown_state: str | None,
) -> None:
    """Missing and unavailable prior reports never synthesize a target edge."""
    del opposite
    controller = _controller_for_direction(make_controller, section, field, entity_id)
    activate = AsyncMock(return_value=True)
    turn_off = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_activate", activate)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)

    await controller._async_handle_state_event(
        _state_event(entity_id, unknown_state, target)
    )

    activate.assert_not_awaited()
    turn_off.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("section", "field", "entity_id", "opposite", "_target", "_reason", "_kind"),
    _DIRECTION_CASES,
)
@pytest.mark.parametrize("unknown_state", ["unknown", "unavailable"])
async def test_transition_to_unknown_or_unavailable_fails_closed(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    field: str,
    entity_id: str,
    opposite: str,
    _target: str,
    _reason: str,
    _kind: str,
    unknown_state: str,
) -> None:
    """Loss of a report never counts as any configured direction."""
    controller = _controller_for_direction(make_controller, section, field, entity_id)
    activate = AsyncMock(return_value=True)
    turn_off = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_activate", activate)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)

    await controller._async_handle_state_event(
        _state_event(entity_id, opposite, unknown_state)
    )

    activate.assert_not_awaited()
    turn_off.assert_not_awaited()

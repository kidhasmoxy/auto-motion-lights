"""Room-subentry sidebar WebSocket API and atomic-save tests."""

from __future__ import annotations

from copy import deepcopy
from inspect import isawaitable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er

from custom_components.room_lighting.const import DOMAIN
from custom_components.room_lighting.controller import RoomLightingController
from custom_components.room_lighting.manager import (
    RoomLightingManager,
    RoomRuntime,
    room_config_from_subentry,
    room_id_for_subentry,
)
from custom_components.room_lighting.model import normalize_config
from custom_components.room_lighting.panel import (
    config_revision,
    validate_room_config,
    websocket_application_state,
    websocket_capture_profile,
    websocket_clone_room,
    websocket_create_room,
    websocket_delete_room,
    websocket_export_room,
    websocket_get_room,
    websocket_import_hubitat,
    websocket_import_room,
    websocket_list_rooms,
    websocket_probe_entity,
    websocket_room_diagnostics,
    websocket_save_room,
    websocket_suggest_entities,
    websocket_test_action,
    websocket_validate_room,
)

from .config_entry_helpers import install_config_entries, make_root_entry

_COMMANDS = (
    websocket_application_state,
    websocket_list_rooms,
    websocket_create_room,
    websocket_get_room,
    websocket_validate_room,
    websocket_save_room,
    websocket_clone_room,
    websocket_delete_room,
    websocket_suggest_entities,
    websocket_probe_entity,
    websocket_capture_profile,
    websocket_export_room,
    websocket_import_room,
    websocket_import_hubitat,
    websocket_test_action,
    websocket_room_diagnostics,
)


class _Connection:
    """Capture WebSocket replies while satisfying the admin decorator."""

    def __init__(self, *, admin: bool = True) -> None:
        self.user = SimpleNamespace(is_admin=admin)
        self.results: dict[int, Any] = {}
        self.errors: dict[int, tuple[str, str]] = {}
        self.exceptions: list[Exception] = []

    def send_result(self, message_id: int, result: Any = None) -> None:
        self.results[message_id] = result

    def send_error(self, message_id: int, code: str, message: str) -> None:
        self.errors[message_id] = (code, message)

    def async_handle_exception(self, _msg: dict[str, Any], err: Exception) -> None:
        self.exceptions.append(err)


def _room(name: str = "Kitchen") -> dict[str, Any]:
    return normalize_config(
        {
            "name": name,
            "controlled_entities": ["light.kitchen"],
            "device_settings": {
                "light.kitchen": {
                    "activate": True,
                    "turn_off": True,
                    "force": False,
                    "control_as": "dimmer",
                    "target": {"state": "on", "brightness_pct": 50},
                    "off_target": {"state": "off"},
                }
            },
        }
    )


async def _loaded_workspace(
    hass: HomeAssistant,
) -> tuple[Any, Any, RoomLightingManager, RoomLightingController]:
    config = _room()
    root = make_root_entry([("sub-kitchen", "stable-kitchen", config)])
    await install_config_entries(hass, [root])
    subentry = root.subentries["sub-kitchen"]
    manager = RoomLightingManager(hass, root)
    controller = RoomLightingController(
        hass,
        root,
        config,
        room_id="stable-kitchen",
        command_tracker=manager.command_origins,
        command_coordinator=manager.shared_devices,
    )
    manager.rooms["stable-kitchen"] = RoomRuntime(
        root, subentry, "stable-kitchen", controller
    )
    manager._subentry_rooms[subentry.subentry_id] = "stable-kitchen"
    root.runtime_data = manager
    object.__setattr__(root, "state", ConfigEntryState.LOADED)
    return root, subentry, manager, controller


async def _call(
    hass: HomeAssistant,
    connection: _Connection,
    command: Any,
    message: dict[str, Any],
) -> None:
    handler = command
    while hasattr(handler, "__wrapped__"):
        handler = handler.__wrapped__
    result = handler(hass, connection, message)
    if isawaitable(result):
        await result
    assert connection.exceptions == []


def test_all_panel_commands_are_named_and_admin_only(hass: HomeAssistant) -> None:
    expected = {
        "state",
        "list",
        "create",
        "get",
        "validate",
        "save",
        "clone",
        "delete",
        "suggest_entities",
        "probe",
        "capture",
        "export",
        "import_room",
        "import_hubitat",
        "test",
        "diagnostics",
    }
    assert {
        command._ws_command.removeprefix(f"{DOMAIN}/panel/") for command in _COMMANDS
    } == expected
    connection = _Connection(admin=False)
    for index, command in enumerate(_COMMANDS, start=1):
        with pytest.raises(Unauthorized):
            command(hass, connection, {"id": index, "type": command._ws_command})


def test_complete_room_validation_rejects_unsafe_nested_drafts(
    hass: HomeAssistant,
) -> None:
    """The sidebar cannot bypass backend schema and dependency checks."""
    config = _room()

    unknown = deepcopy(config)
    unknown["activation"]["typo_field"] = True
    with pytest.raises(vol.Invalid, match="unsupported fields"):
        validate_room_config(hass, unknown)

    missing_recovery = deepcopy(config)
    missing_recovery["advanced"]["disable_activation_triggers"] = [
        {"trigger": "state", "entity_id": "input_boolean.block_room", "to": "on"}
    ]
    with pytest.raises(vol.Invalid, match="enable_activation_triggers"):
        validate_room_config(hass, missing_recovery)

    bad_profile_row = deepcopy(config)
    bad_profile_row["profiles"]["default"]["device_settings"] = {
        "light.kitchen": {"activate": "yes"}
    }
    with pytest.raises(vol.Invalid, match="must be true or false"):
        validate_room_config(hass, bad_profile_row)

    missing_transition_source = deepcopy(config)
    missing_transition_source["scene_transition"].update(
        {"enabled": True, "duration": 10, "interval": 1}
    )
    with pytest.raises(vol.Invalid, match="captured transition source"):
        validate_room_config(hass, missing_transition_source)


def test_period_validation_preserves_valid_groups_and_rejects_collisions(
    hass: HomeAssistant,
) -> None:
    config = _room()
    config["profile_strategy"] = "period"
    config["day_groups"] = {
        "work_days": {"name": "Work days", "weekdays": ["mon", "tue"]}
    }
    config["periods"] = [
        {
            "name": "Morning",
            "start": "07:00:00",
            "start_event": "time",
            "start_offset_seconds": 0,
            "day_group_ids": ["work_days"],
            "weekdays": [],
            "profile": "default",
        }
    ]

    validated = validate_room_config(hass, config)
    assert validated["periods"][0]["start"] == "07:00:00"
    assert validated["periods"][0]["day_group_ids"] == ["work_days"]

    collision = deepcopy(config)
    collision["periods"].append(
        {
            **collision["periods"][0],
            "name": "Duplicate boundary",
        }
    )
    with pytest.raises(vol.Invalid, match="conflicts with"):
        validate_room_config(hass, collision)


@pytest.mark.asyncio
async def test_server_validation_and_atomic_save_enforce_inert_new_devices(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, subentry, _manager, _controller = await _loaded_workspace(hass)
    reload_entry = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_reload", reload_entry)
    current = room_config_from_subentry(subentry)
    candidate = deepcopy(current)
    candidate["name"] = "Kitchen renamed"
    candidate["controlled_entities"].append("switch.new_sconces")
    candidate["device_settings"]["switch.new_sconces"] = {
        "activate": True,
        "turn_off": True,
        "force": True,
        "control_as": "switch",
        "target": {"state": "on"},
        "off_target": {"state": "off"},
    }
    connection = _Connection()

    await _call(
        hass,
        connection,
        websocket_save_room,
        {
            "id": 1,
            "type": f"{DOMAIN}/panel/save",
            "room_id": "stable-kitchen",
            "revision": config_revision(current),
            "config": candidate,
            "confirmed_removals": [],
        },
    )

    assert 1 not in connection.errors
    saved = room_config_from_subentry(subentry)
    assert saved["name"] == "Kitchen renamed"
    assert saved["device_settings"]["switch.new_sconces"] == {
        "activate": False,
        "turn_off": False,
        "force": False,
        "control_as": "switch",
        "target": {"state": "on"},
        "off_target": {"state": "off"},
    }
    reload_entry.assert_awaited_once_with(root.entry_id)

    invalid = deepcopy(saved)
    invalid["controlled_entities"].append("sensor.not_controllable")
    invalid["device_settings"]["sensor.not_controllable"] = {}
    await _call(
        hass,
        connection,
        websocket_validate_room,
        {
            "id": 2,
            "type": f"{DOMAIN}/panel/validate",
            "room_id": "stable-kitchen",
            "config": invalid,
        },
    )
    assert "Unsupported controlled entity" in connection.errors[2][1]
    assert room_config_from_subentry(subentry) == saved


@pytest.mark.asyncio
async def test_removed_scope_requires_exact_confirmation_and_reload_failure_rolls_back(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, subentry, _manager, _controller = await _loaded_workspace(hass)
    current = room_config_from_subentry(subentry)
    removed = deepcopy(current)
    removed["controlled_entities"] = []
    removed["device_settings"] = {}
    connection = _Connection()
    reload_entry = AsyncMock(return_value=True)
    monkeypatch.setattr(hass.config_entries, "async_reload", reload_entry)

    await _call(
        hass,
        connection,
        websocket_validate_room,
        {
            "id": 10,
            "type": f"{DOMAIN}/panel/validate",
            "room_id": "stable-kitchen",
            "config": removed,
        },
    )
    assert connection.results[10]["removed_entities"] == ["light.kitchen"]

    await _call(
        hass,
        connection,
        websocket_save_room,
        {
            "id": 11,
            "type": f"{DOMAIN}/panel/save",
            "room_id": "stable-kitchen",
            "revision": config_revision(current),
            "config": removed,
            "confirmed_removals": [],
        },
    )
    assert "Confirm the exact" in connection.errors[11][1]
    assert room_config_from_subentry(subentry) == current

    failed_candidate = deepcopy(current)
    failed_candidate["name"] = "Must roll back"
    failed_reload = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(hass.config_entries, "async_reload", failed_reload)
    await _call(
        hass,
        connection,
        websocket_save_room,
        {
            "id": 12,
            "type": f"{DOMAIN}/panel/save",
            "room_id": "stable-kitchen",
            "revision": config_revision(current),
            "config": failed_candidate,
            "confirmed_removals": [],
        },
    )
    assert "Save rolled back" in connection.errors[12][1]
    assert room_config_from_subentry(subentry) == current
    assert failed_reload.await_count == 2
    assert root.subentries["sub-kitchen"].title == "Kitchen"


@pytest.mark.asyncio
async def test_room_create_clone_export_import_delete_and_hubitat_review(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _subentry, _manager, _controller = await _loaded_workspace(hass)
    monkeypatch.setattr(
        hass.config_entries, "async_reload", AsyncMock(return_value=True)
    )
    connection = _Connection()

    await _call(
        hass,
        connection,
        websocket_create_room,
        {"id": 20, "type": f"{DOMAIN}/panel/create", "name": "New room"},
    )
    created_id = connection.results[20]["room_id"]
    created = next(
        subentry
        for subentry in root.subentries.values()
        if room_id_for_subentry(subentry) == created_id
    )
    created_config = room_config_from_subentry(created)
    assert created_config["controlled_entities"] == []

    await _call(
        hass,
        connection,
        websocket_clone_room,
        {
            "id": 21,
            "type": f"{DOMAIN}/panel/clone",
            "room_id": "stable-kitchen",
            "name": "Kitchen clone",
        },
    )
    clone_config = connection.results[21]["config"]
    assert clone_config["import_metadata"]["initially_paused"] is True
    assert clone_config["import_metadata"]["cloned_from_room_id"] == ("stable-kitchen")

    await _call(
        hass,
        connection,
        websocket_export_room,
        {
            "id": 22,
            "type": f"{DOMAIN}/panel/export",
            "room_id": "stable-kitchen",
        },
    )
    document = connection.results[22]
    assert document["format"] == "room_lighting_room"
    await _call(
        hass,
        connection,
        websocket_import_room,
        {
            "id": 23,
            "type": f"{DOMAIN}/panel/import_room",
            "document": document,
            "name": "Imported export",
            "confirm": True,
        },
    )
    assert (
        connection.results[23]["config"]["import_metadata"]["initially_paused"] is True
    )

    hubitat_payload = {
        "deviceReplacements": {},
        "appReplacements": {
            "45": {
                "appTypeName": "Room Lights",
                "appName": "Room Lights",
                "appLabel": "Room Lights test",
            }
        },
        "appData": {
            "45": {
                "state": {},
                "appSettings": [
                    {
                        "name": "origLabel",
                        "type": "text",
                        "value": "Imported Hubitat room",
                        "multiple": False,
                        "deviceList": None,
                    }
                ],
                "subscriptions": [],
            }
        },
    }
    await _call(
        hass,
        connection,
        websocket_import_hubitat,
        {
            "id": 24,
            "type": f"{DOMAIN}/panel/import_hubitat",
            "payload": hubitat_payload,
            "device_entity_map": {},
            "confirm": False,
        },
    )
    assert connection.results[24]["paused"] is True
    assert (
        connection.results[24]["candidate"]["import_metadata"]["initially_paused"]
        is True
    )

    await _call(
        hass,
        connection,
        websocket_delete_room,
        {
            "id": 25,
            "type": f"{DOMAIN}/panel/delete",
            "room_id": created_id,
            "confirm": False,
        },
    )
    assert "requires confirmation" in connection.errors[25][1]
    await _call(
        hass,
        connection,
        websocket_delete_room,
        {
            "id": 26,
            "type": f"{DOMAIN}/panel/delete",
            "room_id": created_id,
            "confirm": True,
        },
    )
    assert 26 not in connection.errors, connection.errors.get(26)
    assert connection.results[26] == {"deleted": True, "room_id": created_id}


@pytest.mark.asyncio
async def test_state_listing_suggestions_runtime_actions_and_diagnostics(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _subentry, manager, controller = await _loaded_workspace(hass)
    connection = _Connection()
    area = ar.async_get(hass).async_get_or_create("Kitchen")
    candidate = er.async_get(hass).async_get_or_create(
        "light",
        "test",
        "area-light",
        suggested_object_id="area_light",
        config_entry=root,
    )
    er.async_get(hass).async_update_entity(candidate.entity_id, area_id=area.id)
    hass.states.async_set(candidate.entity_id, "off", {"friendly_name": "Area lamp"})
    hass.states.async_set("light.kitchen", "on", {"brightness": 128})
    monkeypatch.setattr(
        controller,
        "async_probe_device",
        AsyncMock(return_value={"result": "success"}),
    )
    monkeypatch.setattr(
        controller,
        "async_capture_profile",
        AsyncMock(return_value=["light.kitchen"]),
    )
    monkeypatch.setattr(controller, "async_activate", AsyncMock(return_value=True))
    monkeypatch.setattr(controller, "async_turn_off", AsyncMock(return_value=True))
    monkeypatch.setattr(controller, "async_evaluate", AsyncMock())
    monkeypatch.setattr(controller, "async_stop_transition", AsyncMock())
    monkeypatch.setattr(controller, "async_set_paused", AsyncMock())

    for message_id, command, message in (
        (30, websocket_application_state, {}),
        (31, websocket_list_rooms, {}),
        (32, websocket_get_room, {"room_id": "stable-kitchen"}),
        (33, websocket_suggest_entities, {"area_id": area.id}),
        (
            34,
            websocket_probe_entity,
            {"room_id": "stable-kitchen", "entity_id": "light.kitchen"},
        ),
        (
            35,
            websocket_capture_profile,
            {
                "room_id": "stable-kitchen",
                "profile": "default",
                "turning_off": False,
            },
        ),
        (36, websocket_room_diagnostics, {"room_id": "stable-kitchen"}),
    ):
        await _call(
            hass,
            connection,
            command,
            {
                "id": message_id,
                "type": command._ws_command,
                **message,
            },
        )

    assert connection.results[30]["root_entry_id"] == root.entry_id
    assert connection.results[31][0]["room_id"] == "stable-kitchen"
    assert connection.results[32]["subentry_id"] == "sub-kitchen"
    suggestion = connection.results[33]["suggestions"][0]
    assert suggestion["entity_id"] == candidate.entity_id
    assert (suggestion["act"], suggestion["off"], suggestion["force"]) == (
        False,
        False,
        False,
    )
    assert connection.results[34] == {"result": "success"}
    assert connection.results[35]["captured_entities"] == ["light.kitchen"]
    assert connection.results[36]["room"]["room_id"] == "stable-kitchen"
    assert connection.results[36]["shared_device_commands"] == (
        manager.shared_devices.diagnostics()
    )

    for offset, action in enumerate(
        ["activate", "turn_off", "evaluate", "stop_transition", "enable", "disable"],
        start=40,
    ):
        await _call(
            hass,
            connection,
            websocket_test_action,
            {
                "id": offset,
                "type": f"{DOMAIN}/panel/test",
                "room_id": "stable-kitchen",
                "action": action,
            },
        )
        assert connection.results[offset]["test_only"] is True
    controller.async_activate.assert_awaited_once()
    controller.async_turn_off.assert_awaited_once()
    assert controller.async_set_paused.await_count == 2

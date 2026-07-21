"""Focused regressions for Hubitat Room Lighting parity behavior."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Context, Event, HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

import custom_components.room_lighting as room_integration
import custom_components.room_lighting.controller as controller_module
from custom_components.room_lighting import const
from custom_components.room_lighting.button import (
    RoomCaptureButton,
)
from custom_components.room_lighting.button import (
    async_setup_entry as async_setup_button_entry,
)
from custom_components.room_lighting.config_flow import (
    RoomLightingOptionsFlow,
    _bootstrap_from_areas,
)
from custom_components.room_lighting.controller import (
    RoomLightingController,
    RoomLightingRuntime,
)
from custom_components.room_lighting.model import normalize_config

from .conftest import MemoryStore


def _room_config(
    entities: list[str] | None = None,
    *,
    behavior: Mapping[str, Any] | None = None,
    activation: Mapping[str, Any] | None = None,
    turn_off: Mapping[str, Any] | None = None,
    advanced: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a compact, normalized room configuration."""
    entity_ids = entities or []
    return normalize_config(
        {
            "name": "Regression room",
            "controlled_entities": entity_ids,
            "device_settings": {
                entity_id: {
                    "activate": True,
                    "turn_off": True,
                    "force": False,
                    "control_as": "auto",
                    "target": {"state": "on"},
                    "off_target": {"state": "off"},
                }
                for entity_id in entity_ids
            },
            "behavior": dict(behavior or {}),
            "activation": dict(activation or {}),
            "turn_off": dict(turn_off or {}),
            "advanced": dict(advanced or {}),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("event_path", ["state_changed", "state_reported"])
@pytest.mark.parametrize(
    ("lux", "expected_action"), [(20, "activate"), (120, "turn_off")]
)
async def test_changed_and_unchanged_illuminance_reports_drive_both_thresholds(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    event_path: str,
    lux: int,
    expected_action: str,
) -> None:
    """Changed and repeated lux reports both preserve Hubitat event semantics."""
    controller = make_controller(
        _room_config(
            activation={
                "illuminance_entities": ["sensor.lux"],
                "illuminance_below": 50,
            },
            turn_off={
                "illuminance_entities": ["sensor.lux"],
                "illuminance_above": 100,
            },
        )
    )
    activate = AsyncMock(return_value=True)
    turn_off = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_activate", activate)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)

    new_state = State("sensor.lux", str(lux))
    if event_path == "state_changed":
        await controller._async_handle_state_event(
            Event(
                "state_changed",
                {
                    "entity_id": "sensor.lux",
                    "old_state": State("sensor.lux", "60"),
                    "new_state": new_state,
                },
            )
        )
    else:
        await controller._async_handle_illuminance_report(
            Event(
                "state_reported",
                {"entity_id": "sensor.lux", "new_state": new_state},
            )
        )

    expected = activate if expected_action == "activate" else turn_off
    unexpected = turn_off if expected_action == "activate" else activate
    expected.assert_awaited_once()
    assert expected.await_args.kwargs["source_kind"] == "illuminance"
    unexpected.assert_not_awaited()


@pytest.mark.asyncio
async def test_area_bootstrap_controls_only_safe_domains_and_uses_sensors_as_means(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Area discovery never treats trigger devices or generic groups as loads."""
    area_registry = ar.async_get(hass)
    await area_registry.async_load()
    area = area_registry.async_create("Parity Lab")
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    registry = er.async_get(hass)
    await registry.async_load(load_empty=True)

    def add(
        domain: str,
        object_id: str,
        state: str,
        *,
        device_class: str | None = None,
    ) -> str:
        entry = registry.async_get_or_create(
            domain,
            "regression_test",
            f"{domain}-{object_id}",
            suggested_object_id=object_id,
        )
        registry.async_update_entity(entry.entity_id, area_id=area.id)
        attributes = {"device_class": device_class} if device_class else None
        hass.states.async_set(entry.entity_id, state, attributes)
        return entry.entity_id

    controlled = {
        add("light", "lamp", "off"),
        add("switch", "plug", "off"),
        add("fan", "ceiling", "off"),
        add("cover", "blind", "closed"),
    }
    area_button = add("button", "scene", "unknown")
    area_input_button = add("input_button", "capture", "unknown")
    decoys = {
        area_button,
        area_input_button,
        add("group", "downstairs", "off"),
    }
    motion = add("binary_sensor", "motion", "off", device_class="motion")
    contact = add("binary_sensor", "door", "off", device_class="door")
    lux = add("sensor", "lux", "25", device_class="illuminance")
    irrelevant = add("sensor", "temperature", "21", device_class="temperature")

    config = normalize_config({"area_id": [area.id]})
    _bootstrap_from_areas(hass, config)

    assert set(config["controlled_entities"]) == controlled
    assert set(config["controlled_entities"]).isdisjoint(
        decoys | {motion, contact, lux, irrelevant}
    )
    assert config["activation"]["motion_entities"] == [motion]
    assert config["activation"]["contact_entities"] == [contact]
    assert config["activation"]["illuminance_entities"] == [lux]
    assert config["turn_off"]["all_motion_entities"] == [motion]
    assert config["turn_off"]["all_contact_entities"] == [contact]
    assert set(config["activation"]["button_entities"]) == {
        area_button,
        area_input_button,
    }
    assert config["turn_off"]["button_entities"] == []
    assert set(config["activation"]["button_entities"]).isdisjoint(
        config["turn_off"]["button_entities"]
    )

    controller = RoomLightingController(
        hass, SimpleNamespace(entry_id="area-bootstrap-room"), config
    )
    activate = AsyncMock(return_value=True)
    turn_off = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_activate", activate)
    monkeypatch.setattr(controller, "async_turn_off", turn_off)
    await controller._async_handle_state_event(
        Event(
            "state_changed",
            {
                "entity_id": area_button,
                "old_state": State(area_button, "unknown"),
                "new_state": State(area_button, "2026-07-20T10:00:00+00:00"),
            },
        )
    )
    activate.assert_awaited_once()
    turn_off.assert_not_awaited()


@pytest.mark.asyncio
async def test_newly_captured_button_row_matches_button_editor_schema(
    hass: HomeAssistant,
) -> None:
    """Area-captured button loads start with the editor's only valid type."""
    area_registry = ar.async_get(hass)
    await area_registry.async_load()
    area = area_registry.async_create("Button load lab")
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    registry = er.async_get(hass)
    await registry.async_load(load_empty=True)
    button = registry.async_get_or_create(
        "button",
        "button_load_test",
        "scene",
        suggested_object_id="scene",
    )
    registry.async_update_entity(button.entity_id, area_id=area.id)
    hass.states.async_set(button.entity_id, "unknown")

    config = normalize_config({"area_id": [area.id]})
    _bootstrap_from_areas(hass, config)

    # Buttons are normally proposed as means, not controlled loads. Exercise
    # the shared capture path through a manual selection to cover its row.
    from custom_components.room_lighting.config_flow import _capture_devices

    _capture_devices(hass, config, [button.entity_id])
    row = config["device_settings"][button.entity_id]
    assert row["control_as"] == "button"
    assert row["target"] == {"state": "press"}
    assert row["off_target"] == {"state": "ignore"}


@pytest.mark.asyncio
async def test_area_refresh_is_explicit_additive_and_idempotent(
    hass: HomeAssistant,
) -> None:
    """Update-style area discovery never recaptures or deletes customized rows."""
    area_registry = ar.async_get(hass)
    await area_registry.async_load()
    area = area_registry.async_create("Refresh Lab")
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    registry = er.async_get(hass)
    await registry.async_load(load_empty=True)

    def add_area_entity(
        domain: str,
        object_id: str,
        state: str,
        *,
        device_class: str | None = None,
    ) -> str:
        entry = registry.async_get_or_create(
            domain,
            "area_refresh_test",
            f"{domain}-{object_id}",
            suggested_object_id=object_id,
        )
        registry.async_update_entity(entry.entity_id, area_id=area.id)
        attributes = {"device_class": device_class} if device_class else None
        hass.states.async_set(entry.entity_id, state, attributes)
        return entry.entity_id

    existing = "light.hand_selected"
    existing_motion = "binary_sensor.hand_selected_motion"
    hass.states.async_set(existing, "on", {"brightness": 12})
    hass.states.async_set(existing_motion, "off", {"device_class": "motion"})
    discovered = add_area_entity("light", "new_lamp", "on")
    discovered_motion = add_area_entity(
        "binary_sensor", "new_motion", "off", device_class="motion"
    )

    config = _room_config(
        [existing], activation={const.CONF_MOTION_ENTITIES: [existing_motion]}
    )
    config[const.CONF_AREA_ID] = [area.id]
    config[const.CONF_DEVICE_SETTINGS][existing][const.CONF_TARGET] = {
        "state": "on",
        "brightness_pct": 77,
    }
    before_existing_row = dict(config[const.CONF_DEVICE_SETTINGS][existing])

    class TestOptionsFlow(RoomLightingOptionsFlow):
        def _finish(self) -> dict[str, Any]:
            return {"type": FlowResultType.CREATE_ENTRY, "data": self._current()}

    flow = TestOptionsFlow()
    flow.hass = hass
    flow._config = config

    menu = await flow.async_step_init()
    assert "refresh_area" in menu["menu_options"]
    confirmation = await flow.async_step_refresh_area()
    assert confirmation["type"] is FlowResultType.FORM
    refused = await flow.async_step_refresh_area({"confirm_refresh_area": False})
    assert refused["errors"] == {"base": "area_refresh_confirmation_required"}

    refreshed = await flow.async_step_refresh_area({"confirm_refresh_area": True})
    assert refreshed["type"] is FlowResultType.CREATE_ENTRY
    assert config[const.CONF_CONTROLLED_ENTITIES] == [existing, discovered]
    assert config[const.CONF_DEVICE_SETTINGS][existing] == before_existing_row
    assert config[const.CONF_DEVICE_SETTINGS][discovered][const.CONF_TARGET] == {
        "state": "on"
    }
    assert config[const.CONF_ACTIVATION][const.CONF_MOTION_ENTITIES] == [
        existing_motion,
        discovered_motion,
    ]
    assert config[const.CONF_TURN_OFF][const.CONF_ALL_MOTION_ENTITIES] == [
        discovered_motion
    ]

    snapshot = normalize_config(config)
    await flow.async_step_refresh_area({"confirm_refresh_area": True})
    assert normalize_config(config) == snapshot


@pytest.mark.asyncio
async def test_controller_tasks_are_entry_owned_cancelled_and_gated_on_stop(
    hass: HomeAssistant,
) -> None:
    """Background reducers belong to the entry and cannot outlive unload."""

    class OwningEntry:
        entry_id = "owned-task-room"

        def __init__(self) -> None:
            self.created: list[tuple[str, asyncio.Task[Any]]] = []

        def async_create_task(
            self,
            owner_hass: HomeAssistant,
            target: Coroutine[Any, Any, Any],
            name: str,
        ) -> asyncio.Task[Any]:
            task = owner_hass.async_create_task(target, name)
            self.created.append((name, task))
            return task

    entry = OwningEntry()
    controller = RoomLightingController(hass, entry, _room_config())
    store = MemoryStore()
    controller._store = store
    running = asyncio.Event()

    async def worker() -> None:
        running.set()
        await asyncio.Future()

    task = controller._create_task(worker(), "owned regression task")
    assert task is not None
    await running.wait()
    assert entry.created == [("owned regression task", task)]
    assert task in controller._tasks

    await controller.async_stop()

    assert task.cancelled()
    assert controller._tasks == set()
    assert store.saved
    assert await controller.async_activate(force=True) is False
    assert await controller.async_capture_profile() == []


@pytest.mark.asyncio
async def test_setup_registers_unload_before_start_and_platform_forwarding(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stop callback exists before setup can create entry-owned work."""
    events: list[str] = []

    class FakeController:
        def __init__(self, *_args: Any) -> None:
            self.config = {"area_id": []}
            self.name = "Setup order room"

        async def async_start(self) -> None:
            events.append("start")

        async def async_stop(self) -> None:
            events.append("stop")

    class FakeEntry:
        def __init__(self) -> None:
            self.entry_id = "setup-order-room"
            self.data: dict[str, Any] = {}
            self.options: dict[str, Any] = {}
            self.runtime_data: Any = None

        def async_on_unload(self, _callback: Callable[[], Any]) -> None:
            events.append("unload_registered")

    async def forward(_entry: Any, _platforms: Any) -> None:
        events.append("forward")

    class FakeDeviceRegistry:
        def async_get_or_create(self, **kwargs: Any) -> SimpleNamespace:
            events.append("parent_device")
            assert kwargs["config_entry_id"] == "setup-order-room"
            assert kwargs["identifiers"] == {
                (room_integration.DOMAIN, "setup-order-room")
            }
            assert kwargs["entry_type"] is dr.DeviceEntryType.SERVICE
            return SimpleNamespace(id="parent", area_id=None)

        def async_update_device(self, *_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("No area was selected")

    monkeypatch.setattr(room_integration, "RoomLightingController", FakeController)
    monkeypatch.setattr(
        room_integration.dr, "async_get", lambda _hass: FakeDeviceRegistry()
    )
    monkeypatch.setattr(
        hass,
        "config_entries",
        SimpleNamespace(async_forward_entry_setups=forward),
    )

    assert await room_integration.async_setup_entry(hass, FakeEntry()) is True
    assert events == ["unload_registered", "start", "parent_device", "forward"]


@pytest.mark.asyncio
async def test_off_preset_grace_is_measured_after_transition_completion(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preset grace holds the completed preset, not the transition interval."""
    controller = make_controller(
        _room_config(
            ["light.lamp"],
            behavior={
                "off_method": "preset",
                "off_transition_seconds": 30,
                "off_transition_interval": 2,
                "grace_seconds": 5,
            },
        )
    )
    controller.flags.activated = True
    apply_targets = AsyncMock()
    scheduled: dict[str, Any] = {}

    def capture_schedule(
        name: str,
        seconds: float,
        action: Callable[[], Any],
        source: str,
        **kwargs: Any,
    ) -> None:
        scheduled.update(
            name=name,
            seconds=seconds,
            action=action,
            source=source,
            kwargs=kwargs,
        )

    monkeypatch.setattr(controller, "_async_apply_targets", apply_targets)
    monkeypatch.setattr(controller, "_schedule", capture_schedule)

    await controller._async_execute_turn_off(
        reason="preset regression",
        transition=None,
        context=None,
        force_operation=False,
        source_kind="service",
    )

    assert apply_targets.await_args.kwargs["transition"] == 30
    assert scheduled["name"] == "grace_off"
    assert apply_targets.await_args.kwargs["post_transition_grace"] == 5
    # The mocked transition engine did not create a task, so this is the
    # non-transition fallback.  A real stepped transition schedules these
    # five seconds only from its completion callback.
    assert scheduled["seconds"] == 5
    assert scheduled["source"] == "grace"


@pytest.mark.asyncio
async def test_final_hard_off_cancels_preset_transition_before_commands(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The grace callback cannot race a lingering transition and relight loads."""
    controller = make_controller(
        _room_config(["light.lamp"], behavior={"off_method": "preset"})
    )
    controller._transition_state = {"kind": "off_preset"}
    transition_task = asyncio.create_task(asyncio.sleep(3600))
    controller._transition_task = transition_task

    async def apply_after_cancel(*args: Any, **kwargs: Any) -> None:
        assert controller._transition_task is None
        assert controller._transition_state is None
        assert args[0] == {"light.lamp": {"state": "off"}}
        assert kwargs["turning_off"] is True
        assert kwargs["transition"] == 0

    apply_targets = AsyncMock(side_effect=apply_after_cancel)
    monkeypatch.setattr(controller, "_async_apply_targets", apply_targets)

    await controller._async_final_hard_off(None)

    assert transition_task.cancelled()
    apply_targets.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transition_kind", "trigger_entity", "should_stop"),
    [
        ("scene", "input_boolean.stop_scene", True),
        ("scene", "input_boolean.stop_off_preset", False),
        ("off_preset", "input_boolean.stop_scene", False),
        ("off_preset", "input_boolean.stop_off_preset", True),
    ],
)
async def test_transition_stop_switches_are_scoped_to_their_transition_kind(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
    transition_kind: str,
    trigger_entity: str,
    should_stop: bool,
) -> None:
    """Scene and alternative-off stop inputs never cancel each other's work."""
    controller = make_controller(
        normalize_config(
            {
                "behavior": {
                    "off_transition_stop_entity": ("input_boolean.stop_off_preset")
                },
                "scene_transition": {
                    "stop_entity": "input_boolean.stop_scene",
                },
            }
        )
    )
    controller._transition_state = {"kind": transition_kind}
    stop = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_stop_transition", stop)

    await controller._async_handle_state_event(
        Event(
            "state_changed",
            {
                "entity_id": trigger_entity,
                "old_state": State(trigger_entity, "off"),
                "new_state": State(trigger_entity, "on"),
            },
        )
    )

    if should_stop:
        stop.assert_awaited_once()
    else:
        stop.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_capture_button_is_created_only_when_requested(
    hass: HomeAssistant,
    make_controller: Callable[..., RoomLightingController],
    enabled: bool,
) -> None:
    """Create Capture Device is optional like its Hubitat counterpart."""
    controller = make_controller(
        _room_config(behavior={"create_capture_device": enabled})
    )
    entry = SimpleNamespace(
        entry_id="capture-button-room",
        runtime_data=RoomLightingRuntime(controller),
    )
    added: list[Any] = []

    await async_setup_button_entry(hass, entry, added.extend)

    capture_buttons = [
        entity for entity in added if isinstance(entity, RoomCaptureButton)
    ]
    assert len(capture_buttons) == int(enabled)


@pytest.mark.asyncio
async def test_capture_trigger_invokes_active_profile_capture(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured native trigger invokes the same capture action as the button."""
    trigger = {
        "platform": "state",
        "entity_id": "input_boolean.capture",
        "to": "on",
    }
    controller = make_controller(_room_config(advanced={"capture_triggers": [trigger]}))
    capture = AsyncMock(return_value=[])
    monkeypatch.setattr(controller, "async_capture_profile", capture)
    initialized: dict[str, Any] = {}

    async def validate(_hass: Any, configs: list[dict[str, Any]]) -> Any:
        initialized["validated"] = configs
        return configs

    async def initialize(
        _hass: Any,
        _configs: Any,
        action: Callable[..., Any],
        _domain: str,
        name: str,
        _logger: Callable[..., Any],
    ) -> Callable[[], None]:
        initialized["action"] = action
        initialized["name"] = name
        return lambda: None

    monkeypatch.setattr(
        controller_module.trigger_helper, "async_validate_trigger_config", validate
    )
    monkeypatch.setattr(
        controller_module.trigger_helper, "async_initialize_triggers", initialize
    )

    await controller._async_attach_advanced_triggers()
    await initialized["action"]({}, None)

    assert initialized["validated"] == [trigger]
    assert initialized["name"] == "Regression room capture_triggers"
    capture.assert_awaited_once_with()
    assert len(controller._unsubscribers) == 1


@pytest.mark.asyncio
async def test_toggle_trigger_uses_button_source_semantics(
    make_controller: Callable[..., RoomLightingController],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native button gesture toggles instead of becoming an Activate trigger."""
    trigger = {
        "platform": "state",
        "entity_id": "input_button.toggle_room",
    }
    controller = make_controller(
        _room_config(activation={"toggle_triggers": [trigger]})
    )
    toggle = AsyncMock(return_value=True)
    monkeypatch.setattr(controller, "async_toggle", toggle)
    initialized: dict[str, Any] = {}

    async def validate(_hass: Any, configs: list[dict[str, Any]]) -> Any:
        initialized["validated"] = configs
        return configs

    async def initialize(
        _hass: Any,
        _configs: Any,
        action: Callable[..., Any],
        _domain: str,
        name: str,
        _logger: Callable[..., Any],
    ) -> Callable[[], None]:
        initialized["action"] = action
        initialized["name"] = name
        return lambda: None

    monkeypatch.setattr(
        controller_module.trigger_helper, "async_validate_trigger_config", validate
    )
    monkeypatch.setattr(
        controller_module.trigger_helper, "async_initialize_triggers", initialize
    )

    await controller._async_attach_advanced_triggers()
    context = Context()
    await initialized["action"]({}, context)

    assert initialized["validated"] == [trigger]
    assert initialized["name"] == "Regression room toggle_triggers"
    toggle.assert_awaited_once_with(
        reason="button trigger toggled the room",
        context=context,
        source_kind="button",
    )
    assert len(controller._unsubscribers) == 1

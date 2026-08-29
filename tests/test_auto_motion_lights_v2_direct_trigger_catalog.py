"""Opaque, filtered catalog contracts for direct device inputs."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.http import KEY_HASS
from multidict import MultiDict

import custom_components.auto_motion_lights.direct_trigger_catalog as catalog_module
import custom_components.auto_motion_lights.http as http_module
from custom_components.auto_motion_lights.direct_trigger_catalog import (
    DirectTriggerCatalog,
    DirectTriggerCatalogError,
    DirectTriggerChoice,
    async_build_device_trigger_catalog,
    async_build_trigger_devices,
    async_resolve_device_trigger,
    direct_trigger_reference,
)
from custom_components.auto_motion_lights.drafts import RuleDraftError
from custom_components.auto_motion_lights.http import (
    INGRESS_USER_HEADER,
    AutoMotionLightsDeviceTriggersView,
    AutoMotionLightsTriggerDevicesView,
    _async_apply_direct_input_references,
    _draft_from_body,
    _parse_device_triggers_query,
    _parse_trigger_devices_query,
)


def _lutron(device_id: str = "device-1") -> dict[str, object]:
    return {
        "platform": "device",
        "device_id": device_id,
        "domain": "lutron_caseta",
        "type": "press",
        "subtype": "on",
    }


def _zwave(device_id: str = "device-1") -> dict[str, object]:
    return {
        "platform": "device",
        "device_id": device_id,
        "domain": "zwave_js",
        "type": "event.value_notification.central_scene",
        "command_class": 91,
        "property": "scene",
        "property_key": "001",
        "endpoint": 0,
        "subtype": "Endpoint 0 Scene 001",
    }


@pytest.mark.parametrize(
    "updates",
    [
        {"device_id": "different"},
        {"platform": "event"},
        {"type": "event.notification.notification"},
        {"type": "zwave_js.value_updated.value"},
        {"service": "light.turn_on"},
        {"endpoint": True},
        {"command_class": "91"},
        {"property_key": None},
    ],
)
def test_zwave_catalog_allowlist_rejects_non_scene_or_ambiguous_shapes(
    updates: dict[str, object],
) -> None:
    trigger = {**_zwave(), **updates}

    assert catalog_module._base_allowed_trigger(trigger, device_id="device-1") is None


def test_lutron_catalog_accepts_only_exact_device_gestures() -> None:
    allowed = {**_lutron(), "metadata": {"secondary": False}}
    assert (
        catalog_module._base_allowed_trigger(allowed, device_id="device-1") == _lutron()
    )

    for rejected in (
        {**_lutron(), "type": "long_press"},
        {**_lutron(), "type": "press", "event_data": {}},
        {**_lutron(), "subtype": ""},
    ):
        assert (
            catalog_module._base_allowed_trigger(rejected, device_id="device-1") is None
        )


def test_persisted_picker_triggers_have_deterministic_opaque_references() -> None:
    lutron = direct_trigger_reference(_lutron())
    zwave = direct_trigger_reference({**_zwave(), "value": 3})

    assert lutron == {
        "device_id": "device-1",
        "source_id": catalog_module._source_id(_lutron()),
    }
    assert zwave == {
        "device_id": "device-1",
        "source_id": catalog_module._source_id({**_zwave(), "value": 3}),
    }
    assert direct_trigger_reference({**_zwave(), "value": True}) is None
    selector_shape = {**_lutron()}
    selector_shape["trigger"] = selector_shape.pop("platform")
    assert direct_trigger_reference(selector_shape) == lutron
    assert (
        direct_trigger_reference({"platform": "event", "event_type": "custom_button"})
        is None
    )


@pytest.mark.asyncio
async def test_device_catalog_expands_scene_gestures_but_exposes_only_opaque_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = SimpleNamespace(
        id="device-1",
        disabled_by=None,
        name_by_user="Kitchen remote",
        name=None,
    )
    monkeypatch.setattr(
        catalog_module.dr,
        "async_get",
        lambda _hass: SimpleNamespace(async_get=lambda _device_id: device),
    )
    monkeypatch.setattr(
        catalog_module, "_loaded_supported_domains", lambda _hass, _device: {"zwave_js"}
    )
    monkeypatch.setattr(
        catalog_module,
        "async_get_device_automations",
        AsyncMock(return_value={"device-1": [_lutron(), _zwave()]}),
    )
    monkeypatch.setattr(
        catalog_module,
        "_zwave_values",
        AsyncMock(return_value=((0, "KeyPressed"), (3, "KeyPressed2x"))),
    )

    catalog = await async_build_device_trigger_catalog(object(), "device-1")
    payload = catalog.public_payload()

    assert len(catalog.choices) == 3
    assert len({choice.source_id for choice in catalog.choices}) == 3
    assert all(choice.source_id.startswith("direct_") for choice in catalog.choices)
    assert {choice.config.get("value") for choice in catalog.choices} == {None, 0, 3}
    assert payload["catalog_revision"] == catalog.revision
    assert payload["safety"] == {
        "direct_inputs_only": True,
        "physical_state_provenance": False,
        "actions": False,
        "services": False,
    }
    assert "config" not in repr(payload)
    assert "command_class" not in repr(payload)
    assert "property_key" not in repr(payload)
    assert "device_id" not in payload["inputs"][0]


@pytest.mark.asyncio
async def test_opaque_resolution_requires_current_revision_and_revalidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = object()
    config = _lutron()
    choice = DirectTriggerChoice(
        "direct_one", "lutron_caseta_button", "Remote — On — Press", "press", config
    )
    catalog = DirectTriggerCatalog("device-1", "current-revision", (choice,))
    monkeypatch.setattr(
        catalog_module,
        "async_build_device_trigger_catalog",
        AsyncMock(return_value=catalog),
    )
    validate = AsyncMock(return_value={**config, "metadata": {}})
    monkeypatch.setattr(catalog_module, "async_validate_trigger_config", validate)

    resolved = await async_resolve_device_trigger(
        hass,
        device_id="device-1",
        source_id="direct_one",
        catalog_revision="current-revision",
    )
    assert resolved == config
    validate.assert_awaited_once_with(hass, config)

    validate.reset_mock()
    with pytest.raises(DirectTriggerCatalogError, match="changed"):
        await async_resolve_device_trigger(
            hass,
            device_id="device-1",
            source_id="direct_one",
            catalog_revision="stale",
        )
    validate.assert_not_awaited()


@pytest.mark.asyncio
async def test_trigger_device_catalog_filters_area_integration_and_trigger_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    devices = {
        "lutron": SimpleNamespace(
            id="lutron",
            disabled_by=None,
            area_id="kitchen",
            name_by_user="Kitchen Pico",
            name=None,
        ),
        "zwave": SimpleNamespace(
            id="zwave",
            disabled_by=None,
            area_id="hall",
            name_by_user="Hall paddle",
            name=None,
        ),
        "unsupported": SimpleNamespace(
            id="unsupported",
            disabled_by=None,
            area_id="kitchen",
            name_by_user="Other",
            name=None,
        ),
    }
    registry = SimpleNamespace(devices=devices)
    monkeypatch.setattr(catalog_module.dr, "async_get", lambda _hass: registry)
    monkeypatch.setattr(
        catalog_module.ar,
        "async_get",
        lambda _hass: SimpleNamespace(
            async_get_area=lambda area_id: SimpleNamespace(id=area_id)
        ),
    )
    monkeypatch.setattr(
        catalog_module,
        "_loaded_supported_domains",
        lambda _hass, device: (
            {"lutron_caseta"}
            if device.id == "lutron"
            else {"zwave_js"}
            if device.id == "zwave"
            else set()
        ),
    )
    enumerate_triggers = AsyncMock(
        return_value={
            "lutron": [_lutron("lutron")],
            "zwave": [_zwave("zwave")],
        }
    )
    monkeypatch.setattr(
        catalog_module, "async_get_device_automations", enumerate_triggers
    )

    payload = await async_build_trigger_devices(object(), area_id="kitchen", limit=10)

    assert payload["devices"] == [
        {
            "device_id": "lutron",
            "name": "Kitchen Pico",
            "area_id": "kitchen",
            "family": "lutron_caseta_button",
            "input_count": 1,
        }
    ]
    assert enumerate_triggers.await_args.args[2] == ["lutron"]


@pytest.mark.asyncio
async def test_capability_failure_is_not_downgraded_to_unfiltered_scene(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        catalog_module,
        "async_get_device_automation_platform",
        AsyncMock(side_effect=RuntimeError("driver unavailable")),
    )

    with pytest.raises(DirectTriggerCatalogError, match="capabilities"):
        await catalog_module._zwave_values(object(), _zwave())


def test_direct_trigger_catalog_queries_are_strict_and_bounded() -> None:
    assert _parse_trigger_devices_query(MultiDict()) == (None, 100)
    assert _parse_trigger_devices_query(
        MultiDict([("area_id", "kitchen"), ("limit", "25")])
    ) == ("kitchen", 25)
    assert (
        _parse_device_triggers_query(MultiDict([("device_id", "opaque-device_1")]))
        == "opaque-device_1"
    )

    invalid_device_lists = (
        MultiDict([("area_id", "")]),
        MultiDict([("area_id", "a"), ("area_id", "b")]),
        MultiDict([("limit", "0")]),
        MultiDict([("limit", "101")]),
        MultiDict([("limit", "1"), ("limit", "2")]),
        MultiDict([("token", "secret")]),
    )
    for query in invalid_device_lists:
        with pytest.raises(DirectTriggerCatalogError):
            _parse_trigger_devices_query(query)

    invalid_trigger_lists = (
        MultiDict(),
        MultiDict([("device_id", "")]),
        MultiDict([("device_id", "bad/device")]),
        MultiDict([("device_id", "a"), ("device_id", "b")]),
        MultiDict([("device_id", "a"), ("token", "secret")]),
    )
    for query in invalid_trigger_lists:
        with pytest.raises(DirectTriggerCatalogError):
            _parse_device_triggers_query(query)


@pytest.mark.asyncio
async def test_trigger_catalog_views_require_ingress_admin_and_return_no_raw_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = object()
    require_admin = AsyncMock()
    monkeypatch.setattr(http_module, "_async_require_ingress_admin", require_admin)
    build_devices = AsyncMock(
        return_value={"schema_version": 1, "devices": [], "safety": {}}
    )
    choice = DirectTriggerChoice(
        "direct_one", "lutron_caseta_button", "Remote — On — Press", "press", _lutron()
    )
    catalog = DirectTriggerCatalog("device-1", "revision", (choice,))
    build_choices = AsyncMock(return_value=catalog)
    monkeypatch.setattr(http_module, "async_build_trigger_devices", build_devices)
    monkeypatch.setattr(
        http_module, "async_build_device_trigger_catalog", build_choices
    )

    device_request = SimpleNamespace(
        app={KEY_HASS: hass},
        headers={INGRESS_USER_HEADER: "admin-user"},
        query=MultiDict([("area_id", "kitchen"), ("limit", "10")]),
    )
    device_response = await AutoMotionLightsTriggerDevicesView.get.__wrapped__(
        AutoMotionLightsTriggerDevicesView(), device_request
    )
    assert device_response.status == 200
    build_devices.assert_awaited_once_with(hass, area_id="kitchen", limit=10)

    trigger_request = SimpleNamespace(
        app={KEY_HASS: hass},
        headers={INGRESS_USER_HEADER: "admin-user"},
        query=MultiDict([("device_id", "device-1")]),
    )
    trigger_response = await AutoMotionLightsDeviceTriggersView.get.__wrapped__(
        AutoMotionLightsDeviceTriggersView(), trigger_request
    )
    payload = json.loads(trigger_response.text)
    assert trigger_response.status == 200
    assert payload["inputs"][0]["source_id"] == "direct_one"
    assert "config" not in repr(payload)
    assert "device_id" not in payload["inputs"][0]
    require_admin.assert_awaited_with(hass, "admin-user")


@pytest.mark.asyncio
async def test_rule_envelope_resolves_current_refs_and_replaces_only_picker_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generic = {"platform": "event", "event_type": "custom_button"}
    stale_picker_trigger = _lutron()
    current = {**_zwave(), "value": 0}
    source_id = catalog_module._source_id(current)
    revision = "a" * 64
    resolve = AsyncMock(return_value=current)
    monkeypatch.setattr(http_module, "async_resolve_device_trigger", resolve)
    body = {
        "draft": {
            "activation_triggers": [generic, stale_picker_trigger],
            "turn_off_triggers": [],
        },
        "direct_inputs": {
            "activation": [
                {
                    "device_id": "device-1",
                    "source_id": source_id,
                    "catalog_revision": revision,
                }
            ],
            "turn_off": [],
        },
    }

    draft = _draft_from_body(body, allow_direct_inputs=True)
    resolved = await _async_apply_direct_input_references(
        object(), draft, http_module._direct_inputs_from_body(body)
    )

    assert resolved["activation_triggers"] == [generic, current]
    assert resolved["turn_off_triggers"] == []
    resolve.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_input_references_fail_closed_on_duplicates_and_bad_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_id = "direct_" + "b" * 64
    revision = "c" * 64
    ref = {
        "device_id": "device-1",
        "source_id": source_id,
        "catalog_revision": revision,
    }
    resolve = AsyncMock(return_value=_lutron())
    monkeypatch.setattr(http_module, "async_resolve_device_trigger", resolve)

    with pytest.raises(RuleDraftError, match="activation and turn_off"):
        http_module._direct_inputs_from_body({"direct_inputs": {"activation": []}})

    with pytest.raises(RuleDraftError, match="duplicate"):
        await _async_apply_direct_input_references(
            object(),
            {"activation_triggers": [], "turn_off_triggers": []},
            {"activation": [ref, ref], "turn_off": []},
        )
    with pytest.raises(RuleDraftError, match="invalid selection"):
        await _async_apply_direct_input_references(
            object(),
            {"activation_triggers": [], "turn_off_triggers": []},
            {"activation": [{**ref, "raw_trigger": {}}], "turn_off": []},
        )

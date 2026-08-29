"""Fail-closed contracts for dormant live provenance adapters."""

from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, Event, HomeAssistant, State

import custom_components.auto_motion_lights.runtime as runtime_module
from custom_components.auto_motion_lights import const
from custom_components.auto_motion_lights.provenance import (
    EventOrigin,
    OriginClass,
    OriginConfidence,
)
from custom_components.auto_motion_lights.provenance_adapters import (
    PhysicalProof,
    ProvenanceAdapterKey,
    ProvenanceAdapterRegistry,
)
from custom_components.auto_motion_lights.runtime import AutoMotionLightsRuntime
from tests.config_entry_helpers import install_config_entries


class _FakeAdapter:
    adapter_id = "fake_physical"
    integration = "fake_platform"

    def __init__(self, proof: object = None, *, raises: bool = False) -> None:
        self.proof = proof
        self.raises = raises
        self.calls: list[Event] = []

    def physical_proof(self, event: Event) -> PhysicalProof | None:
        self.calls.append(event)
        if self.raises:
            raise RuntimeError("adapter failure")
        if callable(self.proof):
            return self.proof(event)
        return self.proof  # type: ignore[return-value]


def _event(entity_id: str = "switch.wall") -> Event:
    context = Context(user_id="user-that-must-not-be-published")
    return Event(
        "state_changed",
        {
            "entity_id": entity_id,
            "old_state": State(entity_id, "off"),
            "new_state": State(entity_id, "on"),
        },
        context=context,
    )


def _proof(event: Event, **updates: object) -> PhysicalProof:
    values: dict[str, object] = {
        "adapter_id": "fake_physical",
        "integration": "fake_platform",
        "config_entry_id": "owner-entry",
        "entity_id": "switch.wall",
        "event_context_id": event.context.id,
        "origin": OriginClass.PHYSICAL,
        "evidence_codes": ("device_event", "local_bus"),
    }
    values.update(updates)
    return PhysicalProof(**values)  # type: ignore[arg-type]


def _registered(adapter: _FakeAdapter) -> ProvenanceAdapterRegistry:
    registry = ProvenanceAdapterRegistry()
    registry.register(ProvenanceAdapterKey("fake_platform", "owner-entry"), adapter)
    return registry


def test_exact_current_event_proof_is_the_only_physical_upgrade() -> None:
    event = _event()
    adapter = _FakeAdapter(lambda current: _proof(current))

    origin = _registered(adapter).physical_origin(
        platform="fake_platform",
        config_entry_id="owner-entry",
        entity_id="switch.wall",
        event=event,
    )

    assert origin is not None
    assert origin.origin_class is OriginClass.PHYSICAL
    assert origin.confidence is OriginConfidence.EXPLICIT
    assert origin.context_id == event.context.id
    assert origin.adapter_id == "fake_physical"
    assert origin.evidence_codes == ("device_event", "local_bus")
    assert origin.evidence == ("registered adapter proof matched the current event",)


@pytest.mark.parametrize(
    "proof_update",
    [
        {"origin": OriginClass.DIGITAL},
        {"adapter_id": "different_adapter"},
        {"integration": "different_platform"},
        {"config_entry_id": "different-entry"},
        {"entity_id": "switch.different"},
        {"event_context_id": "different-context"},
        {"event_context_id": ""},
        {"evidence_codes": ["not", "a", "tuple"]},
        {"evidence_codes": ("duplicate", "duplicate")},
        {"evidence_codes": ("contains a free-form value",)},
        {"evidence_codes": ("UPPERCASE",)},
        {"evidence_codes": tuple(f"code_{item}" for item in range(9))},
        {"evidence_codes": ("x" * 65,)},
    ],
)
def test_malformed_or_mismatched_proof_fails_closed(
    proof_update: dict[str, object],
) -> None:
    event = _event()
    registry = _registered(_FakeAdapter(_proof(event, **proof_update)))

    assert (
        registry.physical_origin(
            platform="fake_platform",
            config_entry_id="owner-entry",
            entity_id="switch.wall",
            event=event,
        )
        is None
    )


def test_absence_exception_wrong_owner_and_report_all_fail_closed() -> None:
    event = _event()
    empty = ProvenanceAdapterRegistry()
    assert (
        empty.physical_origin(
            platform="fake_platform",
            config_entry_id="owner-entry",
            entity_id="switch.wall",
            event=event,
        )
        is None
    )

    adapter = _FakeAdapter(raises=True)
    registry = _registered(adapter)
    assert (
        registry.physical_origin(
            platform="wrong_platform",
            config_entry_id="owner-entry",
            entity_id="switch.wall",
            event=event,
        )
        is None
    )
    assert (
        registry.physical_origin(
            platform="fake_platform",
            config_entry_id="wrong-entry",
            entity_id="switch.wall",
            event=event,
        )
        is None
    )
    assert adapter.calls == []

    assert (
        registry.physical_origin(
            platform="fake_platform",
            config_entry_id="owner-entry",
            entity_id="switch.wall",
            event=event,
        )
        is None
    )
    report = Event("state_reported", event.data, context=event.context)
    assert (
        _registered(_FakeAdapter(_proof(event))).physical_origin(
            platform="fake_platform",
            config_entry_id="owner-entry",
            entity_id="switch.wall",
            event=report,
        )
        is None
    )


def test_non_proof_object_and_missing_current_context_fail_closed() -> None:
    event = _event()
    assert (
        _registered(_FakeAdapter({"origin": "physical"})).physical_origin(
            platform="fake_platform",
            config_entry_id="owner-entry",
            entity_id="switch.wall",
            event=event,
        )
        is None
    )
    malformed_event = SimpleNamespace(
        event_type="state_changed",
        context=SimpleNamespace(id=None),
    )
    assert (
        _registered(_FakeAdapter(_proof(event))).physical_origin(
            platform="fake_platform",
            config_entry_id="owner-entry",
            entity_id="switch.wall",
            event=malformed_event,  # type: ignore[arg-type]
        )
        is None
    )


def test_registry_rejects_ambiguous_or_unsafe_registration() -> None:
    registry = ProvenanceAdapterRegistry()
    adapter = _FakeAdapter()
    registry.register(ProvenanceAdapterKey("fake_platform", "entry"), adapter)
    with pytest.raises(ValueError, match="duplicate"):
        registry.register(ProvenanceAdapterKey("fake_platform", "entry"), adapter)
    with pytest.raises(ValueError, match="invalid"):
        ProvenanceAdapterRegistry().register(
            ProvenanceAdapterKey("Fake Platform", "entry"), adapter
        )
    with pytest.raises(ValueError, match="invalid"):
        ProvenanceAdapterRegistry().register(
            ProvenanceAdapterKey("other_platform", "entry"), adapter
        )


def _entry(config: dict[str, object]) -> ConfigEntry:
    return ConfigEntry(
        data={const.CONF_SHADOW_ONLY: True, const.CONF_COMMANDS_ENABLED: False},
        discovery_keys=MappingProxyType({}),
        domain=const.DOMAIN,
        entry_id="live-root",
        minor_version=1,
        options={},
        source="user",
        subentries_data=[
            {
                "subentry_id": "sub-room",
                "data": config,
                "subentry_type": const.SUBENTRY_TYPE_RULE,
                "title": "Room",
                "unique_id": "room",
            }
        ],
        title=const.NAME,
        unique_id=const.ROOT_UNIQUE_ID,
        version=1,
    )


@pytest.mark.asyncio
async def test_live_state_changed_uses_exact_owner_and_publishes_only_safe_proof(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch = "switch.wall"
    light = "light.room"
    hass.states.async_set(switch, "off")
    hass.states.async_set(light, "off")
    entry = _entry(
        {
            const.CONF_NAME: "Room",
            const.CONF_CONTROLLED_ENTITIES: [light],
            const.CONF_ACTIVATE_ENTITIES: [light],
            const.CONF_OFF_ENTITIES: [light],
            const.CONF_ACTIVATION_SWITCH_ON_ENTITIES: [switch],
            const.CONF_ACTIVATION_SWITCH_ON_ORIGIN: const.ORIGIN_POLICY_PHYSICAL_ONLY,
            const.CONF_TURN_OFF_DELAY: {},
        }
    )
    await install_config_entries(hass, [entry])
    owner = SimpleNamespace(platform="fake_platform", config_entry_id=entry.entry_id)
    monkeypatch.setattr(
        runtime_module.er,
        "async_get",
        lambda _hass: SimpleNamespace(
            async_get=lambda entity_id: owner if entity_id == switch else None
        ),
    )
    adapter = _FakeAdapter(
        lambda current: PhysicalProof(
            adapter_id="fake_physical",
            integration="fake_platform",
            config_entry_id=entry.entry_id,
            entity_id=switch,
            event_context_id=current.context.id,
            origin=OriginClass.PHYSICAL,
            evidence_codes=("local_bus",),
        )
    )
    adapters = ProvenanceAdapterRegistry()
    adapters.register(ProvenanceAdapterKey("fake_platform", entry.entry_id), adapter)
    runtime = AutoMotionLightsRuntime.from_entry(
        hass, entry, provenance_adapters=adapters
    )
    service_call = AsyncMock()
    monkeypatch.setattr(type(hass.services), "async_call", service_call)
    event = _event(switch)

    runtime._handle_state_changed(event)

    record = runtime.recent_records(1)[0]
    assert record["event"]["origin"] == OriginClass.PHYSICAL
    assert record["event"]["origin_confidence"] == OriginConfidence.EXPLICIT
    assert record["event"]["origin_adapter_id"] == "fake_physical"
    assert record["event"]["origin_evidence_codes"] == ["local_bus"]
    assert event.context.id not in repr(record)
    assert event.context.user_id not in repr(record)
    assert "PhysicalProof" not in repr(record)
    assert adapter.calls == [event]
    service_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_state_reported_never_calls_registered_provenance_adapter(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    lux = "sensor.lux"
    light = "light.room"
    entry = _entry(
        {
            const.CONF_NAME: "Room",
            const.CONF_CONTROLLED_ENTITIES: [light],
            const.CONF_ACTIVATE_ENTITIES: [light],
            const.CONF_OFF_ENTITIES: [light],
            const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES: [lux],
            const.CONF_ACTIVATION_ILLUMINANCE_BELOW: 50,
            const.CONF_TURN_OFF_DELAY: {},
        }
    )
    await install_config_entries(hass, [entry])
    adapter = _FakeAdapter(lambda current: _proof(current))
    adapters = ProvenanceAdapterRegistry()
    adapters.register(ProvenanceAdapterKey("fake_platform", entry.entry_id), adapter)
    entity_registry_lookup = AsyncMock()
    monkeypatch.setattr(runtime_module.er, "async_get", entity_registry_lookup)
    runtime = AutoMotionLightsRuntime.from_entry(
        hass, entry, provenance_adapters=adapters
    )

    runtime._handle_state_reported(
        Event(
            "state_reported",
            {"entity_id": lux, "new_state": State(lux, "20")},
            context=Context(),
        )
    )

    record = runtime.recent_records(1)[0]
    assert record["event"]["origin"] == OriginClass.UNKNOWN
    assert record["event"]["origin_adapter_id"] is None
    assert record["event"]["origin_evidence_codes"] == []
    assert adapter.calls == []
    entity_registry_lookup.assert_not_called()


def test_canonicalizer_rejects_stale_or_nonphysical_override() -> None:
    event = _event()
    valid = EventOrigin(
        OriginClass.PHYSICAL,
        OriginConfidence.EXPLICIT,
        event.context.id,
        None,
        None,
        adapter_id="fake_physical",
    )
    stale = replace(valid, context_id="stale-context")
    nonphysical = replace(valid, origin_class=OriginClass.DIGITAL)

    for override in (stale, nonphysical):
        canonical = runtime_module.canonical_event_from_ha(
            event, at=1.0, origin_override=override
        )
        assert canonical is not None
        assert canonical.origin.origin_class is OriginClass.UNKNOWN

"""Focused contracts for the isolated v2 test-command foundation."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Context, State

from custom_components.auto_motion_lights import const
from custom_components.auto_motion_lights.commands import (
    ArmValidationError,
    CommandCancelledError,
    CommandExecutionError,
    CommandOriginTracker,
    CommandSpec,
    ProposalTranslationError,
    SerializedCommandWorker,
    translate_operation_proposal,
)
from custom_components.auto_motion_lights.commands import (
    TestControlGate as ControlGate,
)
from custom_components.auto_motion_lights.engine import EffectKind, Operation
from custom_components.auto_motion_lights.provenance import OriginClass


def _snapshot(
    *,
    rule_id: str = "pilot",
    revision: str = "rev-1",
    name: str = "Pilot room",
    controlled: list[str] | None = None,
    activate: list[str] | None = None,
    turn_off: list[str] | None = None,
    levels: dict[str, float] | None = None,
) -> dict[str, object]:
    controlled = controlled or ["light.pilot"]
    return {
        "rule_id": rule_id,
        "revision": revision,
        "name": name,
        "config": {
            const.CONF_CONTROLLED_ENTITIES: controlled,
            const.CONF_ACTIVATE_ENTITIES: activate or list(controlled),
            const.CONF_OFF_ENTITIES: turn_off or list(controlled),
            const.CONF_ACTIVATION_LEVELS: levels or {},
        },
    }


def _lookup(states: dict[str, str]):
    return lambda entity_id: states.get(entity_id)


def _arm(
    gate: ControlGate,
    snapshot: dict[str, object],
    *,
    states: dict[str, str] | None = None,
    others=(),
):
    return gate.arm(
        snapshot,
        rule_id=str(snapshot["rule_id"]),
        revision=str(snapshot["revision"]),
        confirm_name=str(snapshot["name"]),
        confirmed=True,
        other_rule_snapshots=others,
        entity_lookup=_lookup(states or {"light.pilot": "off"}),
    )


def _proposal(operation: Operation, targets: list[str]) -> dict[str, object]:
    return {
        "kind": EffectKind.OPERATION,
        "operation": operation,
        "targets": targets,
    }


def test_gate_defaults_unarmed_and_exact_arm_request_is_required() -> None:
    snapshot = _snapshot()
    gate = ControlGate()

    assert gate.status() == {
        "armed": False,
        "rule_id": None,
        "revision": None,
        "name": None,
        "epoch": 0,
        "last_disarm_reason": "default_unarmed",
    }
    for values in (
        {"rule_id": "wrong"},
        {"revision": "stale"},
        {"confirm_name": "Wrong name"},
        {"confirmed": False},
    ):
        request = {
            "rule_id": "pilot",
            "revision": "rev-1",
            "confirm_name": "Pilot room",
            "confirmed": True,
            **values,
        }
        with pytest.raises(ArmValidationError):
            gate.arm(
                snapshot,
                **request,
                entity_lookup=_lookup({"light.pilot": "off"}),
            )
    assert gate.armed is False


def test_arm_preflight_rejects_overlap_domain_and_unavailable_entity() -> None:
    overlapping = _snapshot(rule_id="other", revision="other-rev")
    with pytest.raises(ArmValidationError, match="overlap"):
        _arm(ControlGate(), _snapshot(), others=[overlapping])

    cover = _snapshot(controlled=["cover.pilot"])
    with pytest.raises(ArmValidationError, match="Unsupported"):
        _arm(ControlGate(), cover, states={"cover.pilot": "closed"})

    with pytest.raises(ArmValidationError, match="unavailable"):
        _arm(ControlGate(), _snapshot(), states={"light.pilot": "unavailable"})


def test_one_rule_only_and_disarm_synchronously_invalidates_epoch() -> None:
    snapshot = _snapshot()
    gate = ControlGate()
    lease = _arm(gate, snapshot)

    assert gate.is_current(lease)
    assert lease.epoch == 1
    with pytest.raises(ArmValidationError, match="already armed"):
        _arm(gate, snapshot)

    disarmed_epoch = gate.disarm("operator")
    assert disarmed_epoch == 2
    assert gate.armed is False
    assert gate.is_current(lease) is False
    with pytest.raises(CommandCancelledError):
        gate.require_current(lease)


def test_gate_uses_configurable_monotonic_deadline_and_defaults_to_900_seconds() -> (
    None
):
    now = [100.0]
    snapshot = _snapshot()
    gate = ControlGate(clock=lambda: now[0], ttl=10)
    lease = _arm(gate, snapshot)

    assert lease.expires_at == 110
    now[0] = 109.999
    assert gate.is_current(lease)
    now[0] = 110
    assert gate.is_current(lease) is False
    assert gate.last_disarm_reason == "pilot_expired"
    assert gate.armed is False

    default_now = [5.0]
    default_lease = _arm(ControlGate(clock=lambda: default_now[0]), snapshot)
    assert default_lease.expires_at == 905


def test_translation_is_bounded_to_three_domains_and_two_operations() -> None:
    snapshot = _snapshot(
        controlled=["light.pilot", "switch.fan", "input_boolean.mode"],
        levels={"light.pilot": 35},
    )
    gate = ControlGate()
    lease = _arm(
        gate,
        snapshot,
        states={
            "light.pilot": "off",
            "switch.fan": "off",
            "input_boolean.mode": "off",
        },
    )

    activate = translate_operation_proposal(
        _proposal(
            Operation.ACTIVATE, list(snapshot["config"][const.CONF_ACTIVATE_ENTITIES])
        ),
        snapshot,
        lease,
    )
    assert [(item.domain, item.service) for item in activate] == [
        ("light", "turn_on"),
        ("switch", "turn_on"),
        ("input_boolean", "turn_on"),
    ]
    assert activate[0].service_data == {
        "entity_id": "light.pilot",
        "brightness_pct": 35.0,
    }
    assert (
        translate_operation_proposal(
            _proposal(Operation.TURN_OFF, ["light.pilot"]), snapshot, lease
        )[0].service
        == "turn_off"
    )

    with pytest.raises(ProposalTranslationError):
        translate_operation_proposal(
            {
                "kind": EffectKind.BLOCKED,
                "operation": Operation.ACTIVATE,
                "targets": [],
            },
            snapshot,
            lease,
        )
    with pytest.raises(ProposalTranslationError):
        translate_operation_proposal(_proposal(Operation.CONFLICT, []), snapshot, lease)
    with pytest.raises(ProposalTranslationError, match="outside"):
        translate_operation_proposal(
            _proposal(Operation.ACTIVATE, ["light.other"]), snapshot, lease
        )


def test_translation_rejects_malformed_brightness() -> None:
    snapshot = _snapshot(levels={"light.pilot": float("nan")})
    lease = _arm(ControlGate(), snapshot)
    with pytest.raises(ProposalTranslationError, match="brightness"):
        translate_operation_proposal(
            _proposal(Operation.ACTIVATE, ["light.pilot"]), snapshot, lease
        )


def test_origin_tracker_requires_exact_context_or_parent_and_expires() -> None:
    now = [0.0]
    tracker = CommandOriginTracker(clock=lambda: now[0], ttl=10)
    first_context = Context()
    first = tracker.expect("light.pilot", {"state": "on"}, first_context)

    assert tracker.is_controller_event(
        "light.pilot", context=first_context, state={"state": "off"}
    )
    assert not tracker.is_controller_event(
        "light.pilot",
        context=Context(user_id="external-user"),
        state={"state": "on"},
    )
    assert not tracker.is_controller_event(
        "light.pilot", context=None, state={"state": "on"}
    )
    assert not tracker.is_controller_event(
        "light.pilot", context=Context(), state={"state": "on"}
    )
    assert tracker.is_controller_event(
        "light.pilot",
        context=Context(parent_id=first_context.id),
        state={"state": "on"},
    )

    second_context = Context()
    tracker.expect("light.pilot", {"state": "off"}, second_context)
    third_context = Context()
    third = tracker.expect("light.pilot", {"state": "on"}, third_context)
    assert not tracker.is_controller_event(
        "light.pilot", context=None, state={"state": "off"}
    )
    assert tracker.is_controller_event(
        "light.pilot", context=second_context, state={"state": "off"}
    )
    tracker.discard("light.pilot", third)
    assert tracker.pending_count >= 1
    now[0] = 11
    assert tracker.pending_count == 0
    tracker.discard("light.pilot", first)


def test_origin_tracker_returns_controller_origin_only_for_exact_context() -> None:
    tracker = CommandOriginTracker()
    context = Context()
    tracker.expect("light.pilot", {"state": "on", "brightness_pct": 50}, context)
    report = State("light.pilot", "on", {"brightness": 128})
    origin = tracker.controller_origin("light.pilot", context=context, state=report)

    assert origin is not None
    assert origin.origin_class is OriginClass.CONTROLLER
    assert origin.is_internal is True
    assert tracker.controller_origin("light.pilot", context=None, state=report) is None

    mapping_context = Context()
    tracker.expect(
        "light.mapping", {"state": "on", "brightness_pct": 20}, mapping_context
    )
    assert tracker.is_controller_event(
        "light.mapping",
        context=Context(parent_id=mapping_context.id),
        state={"state": "on", "brightness_pct": 20},
    )


def test_origin_tracker_rejects_replaced_empty_and_external_contexts() -> None:
    tracker = CommandOriginTracker()
    tracker.expect("light.empty", {"state": "on"}, Context())

    assert not tracker.is_controller_event(
        "light.empty", context=Context(), state={"state": "on"}
    )

    tracker.expect("light.user", {"state": "on"}, Context())
    assert not tracker.is_controller_event(
        "light.user",
        context=Context(user_id="dashboard-user"),
        state={"state": "on"},
    )
    tracker.expect("light.parent", {"state": "on"}, Context())
    assert not tracker.is_controller_event(
        "light.parent",
        context=Context(parent_id="unrelated-automation"),
        state={"state": "on"},
    )


def test_exact_context_does_not_authorize_later_contextless_report() -> None:
    tracker = CommandOriginTracker()
    command_context = Context()
    tracker.expect("light.settled", {"state": "on"}, command_context)

    assert tracker.is_controller_event(
        "light.settled", context=command_context, state={"state": "on"}
    )
    assert not tracker.is_controller_event(
        "light.settled", context=None, state={"state": "on"}
    )


@pytest.mark.asyncio
async def test_worker_serializes_batches_and_attaches_tracked_contexts() -> None:
    snapshot = _snapshot(
        controlled=["light.pilot", "switch.fan"],
        levels={"light.pilot": 40},
    )
    gate = ControlGate()
    lease = _arm(
        gate,
        snapshot,
        states={"light.pilot": "off", "switch.fan": "off"},
    )
    commands = translate_operation_proposal(
        _proposal(Operation.ACTIVATE, ["light.pilot", "switch.fan"]),
        snapshot,
        lease,
    )
    calls: list[tuple[str, str, dict, Context]] = []

    async def call(domain, service, data, *, blocking, context):
        assert blocking is True
        calls.append((domain, service, data, context))

    worker = SerializedCommandWorker(gate, call)
    results = await worker.submit(lease, commands)

    assert [(row[0], row[1]) for row in calls] == [
        ("light", "turn_on"),
        ("switch", "turn_on"),
    ]
    assert [item.entity_id for item in results] == ["light.pilot", "switch.fan"]
    assert worker.origin_tracker.is_controller_event(
        "light.pilot", context=calls[0][3], state={"state": "on"}
    )
    await worker.async_close()


@pytest.mark.asyncio
async def test_worker_rejects_handbuilt_specs_that_escape_translation() -> None:
    snapshot = _snapshot()
    gate = ControlGate()
    lease = _arm(gate, snapshot)
    service = AsyncMock()
    worker = SerializedCommandWorker(gate, service)
    unsafe = CommandSpec(
        rule_id=lease.rule_id,
        epoch=lease.epoch,
        entity_id="light.pilot",
        domain="light",
        service="toggle",
        service_data={"entity_id": "light.pilot"},
        expected_target={"state": "on"},
    )

    with pytest.raises(CommandCancelledError, match="unsupported service"):
        worker.submit(lease, [unsafe])
    service.assert_not_awaited()
    await worker.async_close()


@pytest.mark.asyncio
async def test_worker_rechecks_expiry_immediately_before_service_call() -> None:
    now = [0.0]
    snapshot = _snapshot()
    gate = ControlGate(clock=lambda: now[0], ttl=1)
    lease = _arm(gate, snapshot)
    command = translate_operation_proposal(
        _proposal(Operation.ACTIVATE, ["light.pilot"]), snapshot, lease
    )
    service = AsyncMock()

    async def expire_during_preflight(_command: CommandSpec) -> bool:
        now[0] = 1
        return True

    worker = SerializedCommandWorker(
        gate, service, command_preflight=expire_during_preflight
    )

    with pytest.raises(CommandCancelledError):
        await worker.submit(lease, command)

    service.assert_not_awaited()
    assert gate.last_disarm_reason == "pilot_expired"
    assert worker.origin_tracker.pending_count == 0
    await worker.async_close()


@pytest.mark.asyncio
async def test_worker_rejects_submit_after_nominal_expiry() -> None:
    now = [0.0]
    snapshot = _snapshot()
    gate = ControlGate(clock=lambda: now[0], ttl=1)
    lease = _arm(gate, snapshot)
    command = translate_operation_proposal(
        _proposal(Operation.ACTIVATE, ["light.pilot"]), snapshot, lease
    )
    service = AsyncMock()
    worker = SerializedCommandWorker(gate, service)
    now[0] = 1

    with pytest.raises(CommandCancelledError):
        worker.submit(lease, command)

    service.assert_not_awaited()
    assert worker.origin_tracker.pending_count == 0
    await worker.async_close()


@pytest.mark.asyncio
async def test_service_failure_discards_expectation_and_auto_disarms() -> None:
    snapshot = _snapshot()
    gate = ControlGate()
    lease = _arm(gate, snapshot)
    command = translate_operation_proposal(
        _proposal(Operation.ACTIVATE, ["light.pilot"]), snapshot, lease
    )
    service = AsyncMock(side_effect=RuntimeError("device failed"))
    worker = SerializedCommandWorker(gate, service)
    worker.origin_tracker.expect("light.prior", {"state": "on"}, Context())

    with pytest.raises(CommandExecutionError, match=r"light\.pilot"):
        await worker.submit(lease, command)

    assert gate.armed is False
    assert gate.last_disarm_reason == "service_failure:light.turn_on"
    assert worker.origin_tracker.pending_count == 0
    await worker.async_close()


@pytest.mark.asyncio
async def test_quiesce_waits_for_inflight_and_cancels_queued_batch() -> None:
    snapshot = _snapshot()
    gate = ControlGate()
    lease = _arm(gate, snapshot)
    command = translate_operation_proposal(
        _proposal(Operation.ACTIVATE, ["light.pilot"]), snapshot, lease
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def call(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()

    worker = SerializedCommandWorker(gate, call)
    running = worker.submit(lease, command)
    queued = worker.submit(lease, command)
    await entered.wait()
    quiescing = asyncio.create_task(worker.quiesce("operator"))
    await asyncio.sleep(0)

    assert gate.armed is False
    assert not quiescing.done()
    release.set()
    await running
    with pytest.raises(CommandCancelledError):
        await queued
    await quiescing
    assert calls == 1
    assert worker.origin_tracker.pending_count == 0
    await worker.async_close()

"""Focused contracts for live command translation and execution."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Context, State

from custom_components.auto_motion_lights import const
from custom_components.auto_motion_lights.commands import (
    CommandCancelledError,
    CommandExecutionError,
    CommandOriginTracker,
    CommandSpec,
    ProposalTranslationError,
    SerializedCommandWorker,
    state_matches_target,
    translate_operation_proposal,
)
from custom_components.auto_motion_lights.engine import EffectKind, Operation


def _snapshot(
    *,
    rule_id: str = "hall",
    revision: str = "rev-1",
    controlled: list[str] | None = None,
    activate: list[str] | None = None,
    turn_off: list[str] | None = None,
    levels: dict[str, float] | None = None,
) -> dict[str, object]:
    outputs = controlled or ["light.hall"]
    return {
        "rule_id": rule_id,
        "revision": revision,
        "config": {
            const.CONF_CONTROLLED_ENTITIES: outputs,
            const.CONF_ACTIVATE_ENTITIES: activate or list(outputs),
            const.CONF_OFF_ENTITIES: turn_off or list(outputs),
            const.CONF_ACTIVATION_LEVELS: levels or {},
        },
    }


def _proposal(operation: Operation, targets: list[str]) -> dict[str, object]:
    return {
        "kind": EffectKind.OPERATION,
        "operation": operation,
        "targets": targets,
    }


def test_translation_supports_only_bounded_live_services() -> None:
    snapshot = _snapshot(
        controlled=["light.hall", "switch.fan", "input_boolean.mode"],
        levels={"light.hall": 35},
    )
    config = snapshot["config"]
    assert isinstance(config, dict)
    commands = translate_operation_proposal(
        _proposal(Operation.ACTIVATE, list(config[const.CONF_ACTIVATE_ENTITIES])),
        snapshot,
    )

    assert [(item.domain, item.service) for item in commands] == [
        ("light", "turn_on"),
        ("switch", "turn_on"),
        ("input_boolean", "turn_on"),
    ]
    assert commands[0].service_data["brightness_pct"] == 35
    assert commands[0].revision == "rev-1"


@pytest.mark.parametrize(
    ("proposal", "snapshot", "message"),
    [
        (_proposal(Operation.CONFLICT, []), _snapshot(), "Only activate"),
        (
            _proposal(Operation.ACTIVATE, ["light.other"]),
            _snapshot(),
            "outside the saved rule",
        ),
        (
            _proposal(Operation.ACTIVATE, ["cover.hall"]),
            _snapshot(controlled=["cover.hall"]),
            "Unsupported command domain",
        ),
        (
            _proposal(Operation.ACTIVATE, ["light.hall", "light.hall"]),
            _snapshot(),
            "duplicates",
        ),
    ],
)
def test_translation_rejects_unbounded_proposals(
    proposal: dict[str, object], snapshot: dict[str, object], message: str
) -> None:
    with pytest.raises(ProposalTranslationError, match=message):
        translate_operation_proposal(proposal, snapshot)


def test_state_target_matcher_handles_state_and_brightness() -> None:
    assert state_matches_target(State("switch.fan", "on"), {"state": "on"})
    assert state_matches_target(
        State("light.hall", "on", {"brightness": 128}),
        {"state": "on", "brightness_pct": 50},
    )
    assert not state_matches_target(
        State("light.hall", "on", {"brightness": 10}),
        {"state": "on", "brightness_pct": 50},
    )


def test_origin_tracker_requires_exact_context_or_parent() -> None:
    now = [10.0]
    tracker = CommandOriginTracker(clock=lambda: now[0], ttl=5)
    command_context = Context()
    tracker.expect("light.hall", {"state": "on"}, command_context)

    assert tracker.is_controller_event(
        "light.hall", context=command_context, state={"state": "on"}
    )
    assert tracker.is_controller_event(
        "light.hall",
        context=Context(parent_id=command_context.id),
        state={"state": "on"},
    )
    assert not tracker.is_controller_event(
        "light.other", context=command_context, state={"state": "on"}
    )
    assert not tracker.is_controller_event(
        "light.hall", context=Context(user_id="dashboard"), state={"state": "on"}
    )
    now[0] = 15.0
    assert tracker.pending_count == 0


@pytest.mark.asyncio
async def test_worker_serializes_calls_and_tracks_command_context() -> None:
    service = AsyncMock(return_value=None)
    commands = translate_operation_proposal(
        _proposal(Operation.ACTIVATE, ["light.hall"]), _snapshot()
    )
    worker = SerializedCommandWorker(service)

    result = await worker.submit(commands)

    assert len(result) == 1
    service.assert_awaited_once()
    kwargs = service.await_args.kwargs
    assert kwargs["blocking"] is True
    assert isinstance(kwargs["context"], Context)
    assert worker.origin_tracker.pending_count == 1
    await worker.async_close()
    assert worker.origin_tracker.pending_count == 0


@pytest.mark.asyncio
async def test_worker_preflight_can_skip_a_now_satisfied_target() -> None:
    service = AsyncMock(return_value=None)
    command = translate_operation_proposal(
        _proposal(Operation.ACTIVATE, ["light.hall"]), _snapshot()
    )
    worker = SerializedCommandWorker(service, command_preflight=lambda _item: False)

    assert await worker.submit(command) == ()
    service.assert_not_awaited()
    await worker.async_close()


@pytest.mark.asyncio
async def test_worker_wraps_service_failure_and_discards_expectation() -> None:
    service = AsyncMock(side_effect=RuntimeError("boom"))
    command = translate_operation_proposal(
        _proposal(Operation.ACTIVATE, ["light.hall"]), _snapshot()
    )
    worker = SerializedCommandWorker(service)

    with pytest.raises(CommandExecutionError, match="boom"):
        await worker.submit(command)
    assert worker.origin_tracker.pending_count == 0
    await worker.async_close()


@pytest.mark.asyncio
async def test_worker_close_rejects_new_work_and_cancels_queued_batches() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def service(*_args: object, **_kwargs: object) -> None:
        entered.set()
        await release.wait()

    command = translate_operation_proposal(
        _proposal(Operation.ACTIVATE, ["light.hall"]), _snapshot()
    )
    worker = SerializedCommandWorker(service)
    first = worker.submit(command)
    await entered.wait()
    second = worker.submit(command)
    worker.begin_close("test")
    with pytest.raises(CommandCancelledError):
        await second
    with pytest.raises(CommandCancelledError):
        worker.submit(command)
    release.set()
    await first
    await worker.async_close()


def test_hand_built_command_cannot_escape_bounded_schema() -> None:
    command = CommandSpec(
        rule_id="hall",
        revision="rev-1",
        entity_id="light.hall",
        domain="light",
        service="turn_on",
        service_data={"entity_id": "light.hall", "transition": 999},
        expected_target={"state": "on"},
    )

    async def run() -> None:
        worker = SerializedCommandWorker(AsyncMock())
        with pytest.raises(CommandCancelledError, match="bounded schema"):
            worker.submit((command,))
        await worker.async_close()

    asyncio.run(run())

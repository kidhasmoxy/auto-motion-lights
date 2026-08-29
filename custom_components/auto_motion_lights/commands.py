"""Bounded Home Assistant command translation and serialized execution.

The reducer remains pure: it proposes operations, while this module validates those
proposals against the saved rule before issuing ordinary Home Assistant service calls.
"""

from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from time import monotonic
from typing import Any, Final

from homeassistant.core import Context

from . import const
from .engine import EffectKind, Operation
from .provenance import EventOrigin, classify_origin

SUPPORTED_COMMAND_DOMAINS: Final = frozenset({"light", "switch", "input_boolean"})
DEFAULT_EXPECTATION_TTL: Final = 90.0


class LiveControlError(RuntimeError):
    """Base class for bounded live-control failures."""


class ProposalTranslationError(LiveControlError, ValueError):
    """A reducer proposal cannot be translated by the bounded command layer."""


class CommandCancelledError(LiveControlError):
    """A queued command was cancelled while the runtime was stopping."""


class CommandExecutionError(LiveControlError):
    """A Home Assistant service call failed."""


@dataclass(frozen=True, slots=True)
class CommandSpec:
    """One validated Home Assistant service call derived from an operation proposal."""

    rule_id: str
    revision: str
    entity_id: str
    domain: str
    service: str
    service_data: dict[str, Any]
    expected_target: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Bounded completion metadata for one serialized service call."""

    entity_id: str
    domain: str
    service: str
    expectation_sequence: int


def _entity_domain(entity_id: str) -> str:
    domain, separator, object_id = entity_id.partition(".")
    if not separator or not domain or not object_id:
        raise ProposalTranslationError(f"Invalid entity ID: {entity_id}")
    return domain


def _state_text(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        state = value.get("state")
    else:
        state = getattr(value, "state", None)
    return state if isinstance(state, str) else None


def _proposal_value(proposal: object, field: str) -> object:
    if isinstance(proposal, Mapping):
        return proposal.get(field)
    return getattr(proposal, field, None)


def _operation(value: object) -> Operation:
    try:
        operation = Operation(value)
    except (TypeError, ValueError) as err:
        raise ProposalTranslationError("Unsupported command operation") from err
    if operation not in {Operation.ACTIVATE, Operation.TURN_OFF}:
        raise ProposalTranslationError("Only activate and turn_off may command devices")
    return operation


def _brightness_pct(value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0 <= float(value) <= 100
    ):
        raise ProposalTranslationError("brightness_pct must be from 0 to 100")
    return float(value)


def translate_operation_proposal(
    proposal: object,
    snapshot: Mapping[str, Any],
) -> tuple[CommandSpec, ...]:
    """Translate one operation proposal into a bounded command batch."""

    kind = _proposal_value(proposal, "kind")
    if kind not in {EffectKind.OPERATION, EffectKind.OPERATION.value}:
        raise ProposalTranslationError("Only operation proposals may command devices")
    operation = _operation(_proposal_value(proposal, "operation"))
    rule_id = snapshot.get("rule_id")
    revision = snapshot.get("revision")
    if not isinstance(rule_id, str) or not rule_id:
        raise ProposalTranslationError("Rule snapshot has no stable rule ID")
    if not isinstance(revision, str) or not revision:
        raise ProposalTranslationError("Rule snapshot has no stable revision")
    config = snapshot.get("config")
    if not isinstance(config, Mapping):
        raise ProposalTranslationError("Proposal snapshot config must be an object")
    targets_value = _proposal_value(proposal, "targets")
    if not isinstance(targets_value, (list, tuple)) or not all(
        isinstance(item, str) and item for item in targets_value
    ):
        raise ProposalTranslationError("Proposal targets must be entity IDs")
    targets = tuple(targets_value)
    if len(targets) != len(set(targets)):
        raise ProposalTranslationError("Proposal targets must not contain duplicates")

    participant_field = (
        const.CONF_ACTIVATE_ENTITIES
        if operation is Operation.ACTIVATE
        else const.CONF_OFF_ENTITIES
    )
    participants = config.get(participant_field)
    controlled = config.get(const.CONF_CONTROLLED_ENTITIES)
    if not isinstance(participants, list) or not isinstance(controlled, list):
        raise ProposalTranslationError("Rule participants are malformed")
    if not set(targets) <= set(participants) <= set(controlled):
        raise ProposalTranslationError("Proposal target is outside the saved rule")

    activation_levels = config.get(const.CONF_ACTIVATION_LEVELS, {})
    if not isinstance(activation_levels, Mapping):
        raise ProposalTranslationError("Activation levels are malformed")
    commands: list[CommandSpec] = []
    for entity_id in targets:
        domain = _entity_domain(entity_id)
        if domain not in SUPPORTED_COMMAND_DOMAINS:
            raise ProposalTranslationError(
                f"Unsupported command domain for {entity_id}: {domain}"
            )
        service = "turn_on" if operation is Operation.ACTIVATE else "turn_off"
        service_data: dict[str, Any] = {"entity_id": entity_id}
        expected_target: dict[str, Any] = {
            "state": "on" if operation is Operation.ACTIVATE else "off"
        }
        if (
            operation is Operation.ACTIVATE
            and domain == "light"
            and entity_id in activation_levels
        ):
            level = _brightness_pct(activation_levels[entity_id])
            service_data["brightness_pct"] = level
            expected_target["brightness_pct"] = level
        commands.append(
            CommandSpec(
                rule_id=rule_id,
                revision=revision,
                entity_id=entity_id,
                domain=domain,
                service=service,
                service_data=service_data,
                expected_target=expected_target,
            )
        )
    return tuple(commands)


def _validated_command_copy(command: CommandSpec) -> CommandSpec:
    """Reject hand-built specs that bypass the bounded proposal translator."""

    if not command.rule_id or not command.revision:
        raise CommandCancelledError("Command batch has no stable rule identity")
    if command.domain not in SUPPORTED_COMMAND_DOMAINS:
        raise CommandCancelledError("Command uses an unsupported domain")
    try:
        entity_domain = _entity_domain(command.entity_id)
    except ProposalTranslationError as err:
        raise CommandCancelledError("Command has an invalid entity ID") from err
    if entity_domain != command.domain:
        raise CommandCancelledError("Command domain does not match its entity ID")
    if command.service not in {"turn_on", "turn_off"}:
        raise CommandCancelledError("Command uses an unsupported service")
    allowed_data = {"entity_id"}
    if command.domain == "light" and command.service == "turn_on":
        allowed_data.add("brightness_pct")
    if (
        set(command.service_data) - allowed_data
        or command.service_data.get("entity_id") != command.entity_id
    ):
        raise CommandCancelledError("Command service data escaped the bounded schema")
    expected_state = "on" if command.service == "turn_on" else "off"
    allowed_target = {"state"}
    if command.domain == "light" and command.service == "turn_on":
        allowed_target.add("brightness_pct")
    if (
        set(command.expected_target) - allowed_target
        or command.expected_target.get("state") != expected_state
    ):
        raise CommandCancelledError("Command expectation escaped the bounded schema")
    if "brightness_pct" in command.service_data:
        level = _brightness_pct(command.service_data["brightness_pct"])
        if command.expected_target.get("brightness_pct") != level:
            raise CommandCancelledError("Command brightness expectation does not match")
    elif "brightness_pct" in command.expected_target:
        raise CommandCancelledError(
            "Command brightness expectation has no service data"
        )
    return deepcopy(command)


@dataclass(slots=True)
class _ContextExpectation:
    sequence: int
    expires_at: float


def _context_ids(context: object | None) -> set[str]:
    if context is None:
        return set()
    return {
        item
        for item in (getattr(context, "id", None), getattr(context, "parent_id", None))
        if isinstance(item, str) and item
    }


def _state_attributes(value: object) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        if "attributes" not in value:
            return value
        attributes = value.get("attributes")
        return attributes if isinstance(attributes, Mapping) else {}
    attributes = getattr(value, "attributes", {})
    return attributes if isinstance(attributes, Mapping) else {}


def _reported_brightness_pct(value: object) -> float | None:
    attributes = _state_attributes(value)
    pct = attributes.get("brightness_pct")
    if isinstance(pct, (int, float)) and not isinstance(pct, bool):
        return float(pct) if math.isfinite(float(pct)) else None
    brightness = attributes.get("brightness")
    if isinstance(brightness, (int, float)) and not isinstance(brightness, bool):
        raw = float(brightness)
        return raw * 100 / 255 if math.isfinite(raw) and 0 <= raw <= 255 else None
    return None


def _matches_target(value: object, target: Mapping[str, Any]) -> bool:
    state = _state_text(value)
    if state != target.get("state"):
        return False
    expected_pct = target.get("brightness_pct")
    if expected_pct is None:
        return True
    reported_pct = _reported_brightness_pct(value)
    return reported_pct is not None and abs(reported_pct - float(expected_pct)) <= 2


def state_matches_target(value: object, target: Mapping[str, Any]) -> bool:
    """Expose the command tracker's conservative target matcher to adapters."""

    return _matches_target(value, target)


class CommandOriginTracker:
    """Recognize only exact, bounded command context and parent IDs."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = monotonic,
        ttl: float = DEFAULT_EXPECTATION_TTL,
    ) -> None:
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl must be a positive finite number")
        self._clock = clock
        self._ttl = float(ttl)
        self._sequence = 0
        self._contexts: dict[tuple[str, str], _ContextExpectation] = {}

    def expect(
        self, entity_id: str, target: Mapping[str, Any], context: Context
    ) -> int:
        """Register a command context before dispatch."""

        now = self._clock()
        self._cleanup(now)
        context_id = getattr(context, "id", None)
        if not isinstance(context_id, str) or not context_id:
            raise ValueError("Command context must have an ID")
        self._sequence += 1
        expires_at = now + self._ttl
        self._contexts[(entity_id, context_id)] = _ContextExpectation(
            sequence=self._sequence,
            expires_at=expires_at,
        )
        return self._sequence

    def discard(self, entity_id: str, sequence: int) -> None:
        """Remove one failed command without deleting a newer generation."""

        for key, record in tuple(self._contexts.items()):
            if key[0] == entity_id and record.sequence == sequence:
                self._contexts.pop(key, None)

    def is_controller_event(
        self,
        entity_id: str,
        *,
        context: object | None,
        state: object,
    ) -> bool:
        """Match an exact issued context ID or its propagated parent ID."""

        now = self._clock()
        self._cleanup(now)
        ids = _context_ids(context)
        for context_id in ids:
            record = self._contexts.get((entity_id, context_id))
            if record is not None:
                return True
        return False

    def controller_origin(
        self,
        entity_id: str,
        *,
        context: Context | None,
        state: object,
    ) -> EventOrigin | None:
        """Return explicit controller provenance only after an expectation match."""

        if not self.is_controller_event(entity_id, context=context, state=state):
            return None
        return classify_origin(context, internal_controller=True)

    def clear(self) -> None:
        self._contexts.clear()

    @property
    def pending_count(self) -> int:
        self._cleanup(self._clock())
        return len(self._contexts)

    def _cleanup(self, now: float) -> None:
        for key, record in tuple(self._contexts.items()):
            if record.expires_at <= now:
                self._contexts.pop(key, None)


ServiceCall = Callable[..., Awaitable[object]]
CommandPreflight = Callable[[CommandSpec], bool | Awaitable[bool]]


@dataclass(slots=True)
class _CommandBatch:
    commands: tuple[CommandSpec, ...]
    future: asyncio.Future[tuple[CommandResult, ...]]


class SerializedCommandWorker:
    """Run validated command batches in deterministic request order."""

    def __init__(
        self,
        async_call: ServiceCall,
        *,
        origin_tracker: CommandOriginTracker | None = None,
        context_factory: Callable[[], Context] = Context,
        command_preflight: CommandPreflight | None = None,
    ) -> None:
        self._async_call = async_call
        self.origin_tracker = origin_tracker or CommandOriginTracker()
        self._context_factory = context_factory
        self._command_preflight = command_preflight
        self._queue: asyncio.Queue[_CommandBatch | None] = asyncio.Queue()
        self._worker_task: asyncio.Task[None] | None = None
        self._idle = asyncio.Event()
        self._idle.set()
        self._executing = False
        self._closed = False

    def submit(
        self, commands: Sequence[CommandSpec]
    ) -> asyncio.Future[tuple[CommandResult, ...]]:
        """Synchronously enqueue one validated batch in deterministic order."""

        if self._closed:
            raise CommandCancelledError("The command worker is closed")
        batch_commands = tuple(_validated_command_copy(command) for command in commands)
        identities = {(command.rule_id, command.revision) for command in batch_commands}
        if len(identities) > 1:
            raise CommandCancelledError("Command batch spans multiple rule revisions")
        if len({command.entity_id for command in batch_commands}) != len(
            batch_commands
        ):
            raise CommandCancelledError("Command batch contains duplicate entities")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[tuple[CommandResult, ...]] = loop.create_future()
        if not batch_commands:
            future.set_result(())
            return future
        self._ensure_worker()
        self._idle.clear()
        self._queue.put_nowait(_CommandBatch(batch_commands, future))
        return future

    def begin_close(self, reason: str = "runtime_stop") -> None:
        """Reject new work and cancel batches that have not started."""

        self._closed = True
        self._cancel_pending(reason)
        if not self._executing and self._queue.empty():
            self._idle.set()

    async def wait_quiescent(self) -> None:
        """Wait for an in-flight call unless invoked by the worker itself."""

        if asyncio.current_task() is self._worker_task:
            return
        await self._idle.wait()
        self.origin_tracker.clear()

    async def async_close(self) -> None:
        """Cancel queued work, await the in-flight call, and stop the worker."""

        if self._closed and self._worker_task is None:
            return
        self.begin_close("worker_closed")
        await self.wait_quiescent()
        task = self._worker_task
        if task is not None:
            self._queue.put_nowait(None)
            await task
            self._worker_task = None

    def _ensure_worker(self) -> None:
        task = self._worker_task
        if task is None or task.done():
            self._worker_task = asyncio.create_task(
                self._run(), name="auto_motion_lights_command_worker"
            )

    def _cancel_pending(self, reason: str) -> None:
        while True:
            try:
                batch = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            if batch is None:
                self._queue.task_done()
                continue
            if not batch.future.done():
                batch.future.set_exception(
                    CommandCancelledError(f"Command batch cancelled: {reason}")
                )
            self._queue.task_done()

    async def _run(self) -> None:
        while True:
            batch = await self._queue.get()
            if batch is None:
                self._queue.task_done()
                return
            self._executing = True
            try:
                result = await self._execute(batch)
            except Exception as err:
                if not batch.future.done():
                    batch.future.set_exception(err)
            else:
                if not batch.future.done():
                    batch.future.set_result(result)
            finally:
                self._executing = False
                self._queue.task_done()
                if self._queue.empty():
                    self._idle.set()

    async def _execute(self, batch: _CommandBatch) -> tuple[CommandResult, ...]:
        results: list[CommandResult] = []
        for command in batch.commands:
            sequence: int | None = None
            try:
                if self._command_preflight is not None:
                    allowed = self._command_preflight(command)
                    if inspect.isawaitable(allowed):
                        allowed = await allowed
                    if not isinstance(allowed, bool):
                        raise TypeError("Command preflight must return a boolean")
                    if not allowed:
                        continue
                context = self._context_factory()
                sequence = self.origin_tracker.expect(
                    command.entity_id, command.expected_target, context
                )
                await self._async_call(
                    command.domain,
                    command.service,
                    deepcopy(command.service_data),
                    blocking=True,
                    context=context,
                )
            except CommandCancelledError:
                if sequence is not None:
                    self.origin_tracker.discard(command.entity_id, sequence)
                raise
            except Exception as err:
                if sequence is not None:
                    self.origin_tracker.discard(command.entity_id, sequence)
                raise CommandExecutionError(
                    f"Command failed for {command.entity_id}: "
                    f"{type(err).__name__}: {err}"
                ) from err
            results.append(
                CommandResult(
                    entity_id=command.entity_id,
                    domain=command.domain,
                    service=command.service,
                    expectation_sequence=sequence,
                )
            )
        return tuple(results)

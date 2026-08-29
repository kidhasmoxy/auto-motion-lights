"""Fail-closed primitives for the runtime's ephemeral command-pilot bridge.

The pure reducer continues to emit inert proposals. The runtime must explicitly arm
one rule, translate an accepted operation proposal, and submit it through the single
serialized worker defined here.
"""

from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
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
DEFAULT_ARM_TTL: Final = 15 * 60.0
_UNAVAILABLE_STATES: Final = frozenset({"unknown", "unavailable"})


class TestControlError(RuntimeError):
    """Base class for test-control failures."""


class ArmValidationError(TestControlError, ValueError):
    """An arm request failed a fail-closed preflight."""


class ProposalTranslationError(TestControlError, ValueError):
    """An inert reducer proposal cannot be translated by the bounded bridge."""


class CommandCancelledError(TestControlError):
    """A queued command lost its arm lease before it could start."""


class CommandExecutionError(TestControlError):
    """A Home Assistant service call failed and automatically disarmed the gate."""


@dataclass(frozen=True, slots=True)
class ArmLease:
    """One immutable capability for the currently armed rule and epoch."""

    rule_id: str
    revision: str
    name: str
    epoch: int
    expires_at: float


@dataclass(frozen=True, slots=True)
class CommandSpec:
    """One validated Home Assistant service call derived from an operation proposal."""

    rule_id: str
    epoch: int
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


def _mapping(value: object, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ArmValidationError(f"{field} must be an object")
    return value


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ArmValidationError(f"{field} must be nonempty text")
    return value


def _string_list(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        raise ArmValidationError(f"{field} must be a list of entity IDs")
    if len(value) != len(set(value)):
        raise ArmValidationError(f"{field} must not contain duplicates")
    return tuple(value)


def _entity_domain(entity_id: str) -> str:
    domain, separator, object_id = entity_id.partition(".")
    if not separator or not domain or not object_id:
        raise ArmValidationError(f"Invalid entity ID: {entity_id}")
    return domain


def _state_text(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        state = value.get("state")
    else:
        state = getattr(value, "state", None)
    return state if isinstance(state, str) else None


class TestControlGate:
    """Ephemeral one-rule command gate that always starts unarmed."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = monotonic,
        ttl: float = DEFAULT_ARM_TTL,
        expiry_callback: Callable[[str], None] | None = None,
    ) -> None:
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl must be a positive finite number")
        self._clock = clock
        self._ttl = float(ttl)
        self._expiry_callback = expiry_callback
        self._epoch = 0
        self._lease: ArmLease | None = None
        self._last_disarm_reason = "default_unarmed"

    @property
    def armed(self) -> bool:
        self._expire_if_needed()
        return self._lease is not None

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def lease(self) -> ArmLease | None:
        self._expire_if_needed()
        return self._lease

    @property
    def last_disarm_reason(self) -> str:
        return self._last_disarm_reason

    def arm(
        self,
        snapshot: Mapping[str, Any],
        *,
        rule_id: str,
        revision: str,
        confirm_name: str,
        confirmed: bool,
        other_rule_snapshots: Iterable[Mapping[str, Any]] = (),
        entity_lookup: Callable[[str], object | None],
    ) -> ArmLease:
        """Validate an exact caller snapshot and issue one new arm lease."""

        if self.armed:
            raise ArmValidationError("A test controller is already armed")
        if confirmed is not True:
            raise ArmValidationError("Explicit test-control confirmation is required")
        snapshot_rule_id = _text(snapshot.get("rule_id"), "snapshot rule_id")
        snapshot_revision = _text(snapshot.get("revision"), "snapshot revision")
        snapshot_name = _text(snapshot.get("name"), "snapshot name")
        if rule_id != snapshot_rule_id:
            raise ArmValidationError("rule_id does not match the current snapshot")
        if revision != snapshot_revision:
            raise ArmValidationError("revision does not match the current snapshot")
        if confirm_name != snapshot_name:
            raise ArmValidationError(
                "confirm_name does not exactly match the rule name"
            )

        config = _mapping(snapshot.get("config"), "snapshot config")
        controlled = _string_list(
            config.get(const.CONF_CONTROLLED_ENTITIES),
            const.CONF_CONTROLLED_ENTITIES,
        )
        if not controlled:
            raise ArmValidationError("At least one controlled entity is required")
        controlled_set = set(controlled)
        for field in (const.CONF_ACTIVATE_ENTITIES, const.CONF_OFF_ENTITIES):
            participants = set(_string_list(config.get(field), field))
            if not participants <= controlled_set:
                raise ArmValidationError(f"{field} must be controlled by this rule")

        for entity_id in controlled:
            domain = _entity_domain(entity_id)
            if domain not in SUPPORTED_COMMAND_DOMAINS:
                raise ArmValidationError(
                    f"Unsupported test-control domain for {entity_id}: {domain}"
                )
            try:
                entity = entity_lookup(entity_id)
            except Exception as err:
                raise ArmValidationError(
                    f"Could not verify availability for {entity_id}"
                ) from err
            state = _state_text(entity)
            if entity is None or state is None or state.lower() in _UNAVAILABLE_STATES:
                raise ArmValidationError(
                    f"Controlled entity is missing or unavailable: {entity_id}"
                )

        for other_snapshot in other_rule_snapshots:
            other_rule_id = other_snapshot.get("rule_id")
            if other_rule_id == snapshot_rule_id:
                continue
            other_config = _mapping(
                other_snapshot.get("config"), "other rule snapshot config"
            )
            other_controlled = set(
                _string_list(
                    other_config.get(const.CONF_CONTROLLED_ENTITIES),
                    const.CONF_CONTROLLED_ENTITIES,
                )
            )
            overlap = sorted(controlled_set & other_controlled)
            if overlap:
                raise ArmValidationError(
                    "Controlled outputs overlap another rule: " + ", ".join(overlap)
                )

        self._epoch += 1
        expires_at = self._now() + self._ttl
        self._lease = ArmLease(
            rule_id=snapshot_rule_id,
            revision=snapshot_revision,
            name=snapshot_name,
            epoch=self._epoch,
            expires_at=expires_at,
        )
        return self._lease

    def is_current(self, lease: ArmLease) -> bool:
        """Return whether a lease still names the one armed rule and epoch."""

        self._expire_if_needed()
        return self._lease == lease and lease.epoch == self._epoch

    def require_current(self, lease: ArmLease) -> None:
        if not self.is_current(lease):
            raise CommandCancelledError(
                "The test-control arm lease is no longer current"
            )

    def disarm(self, reason: str = "explicit_disarm") -> int:
        """Synchronously invalidate every outstanding lease and queued proposal."""

        self._epoch += 1
        self._lease = None
        self._last_disarm_reason = str(reason or "explicit_disarm")
        return self._epoch

    def status(self) -> dict[str, object]:
        """Return a bounded, JSON-safe view with no retained configuration."""

        self._expire_if_needed()
        lease = self._lease
        return {
            "armed": lease is not None,
            "rule_id": lease.rule_id if lease is not None else None,
            "revision": lease.revision if lease is not None else None,
            "name": lease.name if lease is not None else None,
            "epoch": self._epoch,
            "last_disarm_reason": self._last_disarm_reason,
        }

    def _now(self) -> float:
        now = float(self._clock())
        if not math.isfinite(now):
            raise RuntimeError("The arm lease monotonic clock is not finite")
        return now

    def _expire_if_needed(self) -> None:
        lease = self._lease
        if lease is None:
            return
        try:
            expired = self._now() >= lease.expires_at
        except Exception:
            expired = True
        if not expired:
            return
        reason = "pilot_expired"
        self.disarm(reason)
        if self._expiry_callback is not None:
            self._expiry_callback(reason)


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
    lease: ArmLease,
) -> tuple[CommandSpec, ...]:
    """Translate one inert operation proposal into a bounded command batch."""

    kind = _proposal_value(proposal, "kind")
    if kind not in {EffectKind.OPERATION, EffectKind.OPERATION.value}:
        raise ProposalTranslationError("Only operation proposals may command devices")
    operation = _operation(_proposal_value(proposal, "operation"))
    if (
        snapshot.get("rule_id") != lease.rule_id
        or snapshot.get("revision") != lease.revision
    ):
        raise ProposalTranslationError("Proposal snapshot does not match the arm lease")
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
        raise ProposalTranslationError("Proposal target is outside the armed rule")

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
                rule_id=lease.rule_id,
                epoch=lease.epoch,
                entity_id=entity_id,
                domain=domain,
                service=service,
                service_data=service_data,
                expected_target=expected_target,
            )
        )
    return tuple(commands)


def _validated_command_copy(command: CommandSpec, lease: ArmLease) -> CommandSpec:
    """Reject hand-built specs that bypass the bounded proposal translator."""

    if command.rule_id != lease.rule_id or command.epoch != lease.epoch:
        raise CommandCancelledError("Command batch does not match the arm lease")
    if command.domain not in SUPPORTED_COMMAND_DOMAINS:
        raise CommandCancelledError("Command uses an unsupported domain")
    try:
        entity_domain = _entity_domain(command.entity_id)
    except ArmValidationError as err:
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
    lease: ArmLease
    commands: tuple[CommandSpec, ...]
    future: asyncio.Future[tuple[CommandResult, ...]]


class SerializedCommandWorker:
    """Run command batches in request order behind one arm-aware worker."""

    def __init__(
        self,
        gate: TestControlGate,
        async_call: ServiceCall,
        *,
        origin_tracker: CommandOriginTracker | None = None,
        context_factory: Callable[[], Context] = Context,
        command_preflight: CommandPreflight | None = None,
    ) -> None:
        self.gate = gate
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
        self, lease: ArmLease, commands: Sequence[CommandSpec]
    ) -> asyncio.Future[tuple[CommandResult, ...]]:
        """Synchronously enqueue one validated batch in deterministic order."""

        if self._closed:
            raise CommandCancelledError("The command worker is closed")
        try:
            self.gate.require_current(lease)
        except CommandCancelledError:
            self.begin_quiesce(self.gate.last_disarm_reason)
            raise
        batch_commands = tuple(
            _validated_command_copy(command, lease) for command in commands
        )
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
        self._queue.put_nowait(_CommandBatch(lease, batch_commands, future))
        return future

    async def quiesce(self, reason: str = "explicit_disarm") -> None:
        """Invalidate synchronously, cancel queued work, and await an in-flight call."""

        self.begin_quiesce(reason)
        await self.wait_quiescent()

    def begin_quiesce(
        self,
        reason: str = "explicit_disarm",
        *,
        gate_already_disarmed: bool = False,
    ) -> None:
        """Synchronously invalidate work and remove all origin expectations."""

        if not gate_already_disarmed:
            self.gate.disarm(reason)
        self._cancel_pending(reason)
        self.origin_tracker.clear()
        if not self._executing and self._queue.empty():
            self._idle.set()

    async def wait_quiescent(self) -> None:
        """Wait for an in-flight call unless invoked by the worker itself."""

        if asyncio.current_task() is self._worker_task:
            return
        await self._idle.wait()
        self.origin_tracker.clear()

    async def async_close(self) -> None:
        """Quiesce and stop the worker task without leaking expectations."""

        if self._closed:
            return
        await self.quiesce("worker_closed")
        self._closed = True
        task = self._worker_task
        if task is not None:
            self._queue.put_nowait(None)
            await task
            self._worker_task = None

    def _ensure_worker(self) -> None:
        task = self._worker_task
        if task is None or task.done():
            self._worker_task = asyncio.create_task(
                self._run(), name="auto_motion_lights_test_command_worker"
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
                self.gate.require_current(batch.lease)
                if self._command_preflight is not None:
                    allowed = self._command_preflight(command)
                    if inspect.isawaitable(allowed):
                        allowed = await allowed
                    if not isinstance(allowed, bool):
                        raise TypeError("Command preflight must return a boolean")
                    self.gate.require_current(batch.lease)
                    if not allowed:
                        continue
                context = self._context_factory()
                sequence = self.origin_tracker.expect(
                    command.entity_id, command.expected_target, context
                )
                self.gate.require_current(batch.lease)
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
                self.begin_quiesce(self.gate.last_disarm_reason)
                raise
            except Exception as err:
                if sequence is not None:
                    self.origin_tracker.discard(command.entity_id, sequence)
                self.begin_quiesce(
                    f"service_failure:{command.domain}.{command.service}"
                )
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

"""Pure, virtual-clock shadow reducer for Auto Motion Lights v2."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from math import isfinite
from typing import Any

from . import const
from .model import normalize_rule
from .provenance import EventOrigin, origin_matches_policy

_UNAVAILABLE_STATES = {None, "unknown", "unavailable"}
_MANUAL_LEVEL_BLOCKED_MEANS = frozenset({"motion_inactive", "motion_stay"})


class Operation(StrEnum):
    """Logical operation selected by one canonical event."""

    NONE = "none"
    ACTIVATE = "activate"
    TURN_OFF = "turn_off"
    CONFLICT = "conflict"


class TimerName(StrEnum):
    """Stable job names used by the shadow reducer."""

    ACTIVATION_DELAY = "activation_delay"
    OFF_DELAY = "off_delay"
    ELAPSED_OFF = "elapsed_off"
    STAY_MOTION = "stay_motion"
    GRACE_OFF = "grace_off"


class ControlFlag(StrEnum):
    """Pure runtime gates controlled by explicit set events."""

    PAUSED = "paused"
    ACTIVATION_DISABLED = "activation_disabled"
    OFF_DISABLED = "off_disabled"


class EffectKind(StrEnum):
    """Kinds of inert effects proposed by a reducer transition."""

    TIMER_SCHEDULE = "timer_schedule"
    TIMER_CANCEL = "timer_cancel"
    TIMER_CONSUME = "timer_consume"
    OPERATION = "operation"
    BLOCKED = "blocked"
    STATE_RECONCILE = "state_reconcile"
    CONTROL_STATE = "control_state"
    LATCH_STATE = "latch_state"
    PROVISIONAL_POLICY = "provisional_policy"


@dataclass(frozen=True, slots=True)
class CanonicalAttributes:
    """Typed device attributes normalized before entering the reducer."""

    level_pct: float | None = None
    illuminance_lux: float | None = None


@dataclass(frozen=True, slots=True)
class CanonicalStateEvent:
    """The minimum deterministic state-event input."""

    entity_id: str
    old_state: str | None
    new_state: str | None
    origin: EventOrigin
    event_kind: str = "state_changed"
    at: float | None = None
    old_attributes: CanonicalAttributes = field(default_factory=CanonicalAttributes)
    new_attributes: CanonicalAttributes = field(default_factory=CanonicalAttributes)


@dataclass(frozen=True, slots=True)
class AdvanceClock:
    """Move a reducer's virtual clock forward and consume due jobs."""

    at: float


@dataclass(frozen=True, slots=True)
class SetControlFlag:
    """Idempotently set one pure runtime gate at a virtual instant."""

    at: float
    flag: ControlFlag
    enabled: bool
    source: str = "simulator"


@dataclass(frozen=True, slots=True)
class CanonicalDirectTrigger:
    """One matched HA event/device trigger, separate from state provenance."""

    at: float
    operation: Operation
    trigger_platform: str
    trigger_slot: int


@dataclass(frozen=True, slots=True)
class ShadowDecision:
    """A complete decision trace whose effects are always suppressed."""

    operation: Operation
    matched_means: tuple[str, ...]
    reason: str
    targets: tuple[str, ...]
    effects_suppressed: bool = True
    commands_enabled: bool = False

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["operation"] = self.operation.value
        return payload


@dataclass(frozen=True, slots=True)
class ShadowTimer:
    """One named, generation-guarded virtual timer."""

    name: TimerName
    generation: int
    deadline: float
    source: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ShadowRuntimeState:
    """Serializable state required to replay the timing slice."""

    now: float = 0.0
    entity_states: dict[str, str] = field(default_factory=dict)
    timers: dict[str, ShadowTimer] = field(default_factory=dict)
    timer_generations: dict[str, int] = field(default_factory=dict)
    logical_active: bool = False
    motion_stay_started_at: float | None = None
    paused: bool = False
    activation_disabled: bool = False
    off_disabled: bool = False
    manual_off_latched: bool = False
    manual_level_override_latched: bool = False

    def copy(self) -> ShadowRuntimeState:
        """Return an isolated reducer working copy."""

        return ShadowRuntimeState(
            now=self.now,
            entity_states=dict(self.entity_states),
            timers=deepcopy(self.timers),
            timer_generations=dict(self.timer_generations),
            logical_active=self.logical_active,
            motion_stay_started_at=self.motion_stay_started_at,
            paused=self.paused,
            activation_disabled=self.activation_disabled,
            off_disabled=self.off_disabled,
            manual_off_latched=self.manual_off_latched,
            manual_level_override_latched=self.manual_level_override_latched,
        )


@dataclass(frozen=True, slots=True)
class EffectProposal:
    """One ordered, non-executable effect emitted by the shadow reducer."""

    order: int
    kind: EffectKind
    reason: str
    timer_name: str | None = None
    generation: int | None = None
    deadline: float | None = None
    operation: Operation | None = None
    targets: tuple[str, ...] = ()
    provisional: bool = False
    control_flag: str | None = None
    old_value: bool | None = None
    new_value: bool | None = None
    source: str | None = None
    latch_name: str | None = None
    origin_class: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-safe trace row."""

        payload = asdict(self)
        payload["kind"] = self.kind.value
        payload["operation"] = self.operation.value if self.operation else None
        return payload


@dataclass(frozen=True, slots=True)
class ShadowTransition:
    """Result of reducing one state event or virtual-clock advance."""

    state: ShadowRuntimeState
    effects: tuple[EffectProposal, ...]
    decisions: tuple[ShadowDecision, ...]
    effects_suppressed: bool = True
    commands_enabled: bool = False


ReducerInput = (
    CanonicalStateEvent | CanonicalDirectTrigger | AdvanceClock | SetControlFlag
)


def duration_seconds(value: Any) -> float:
    """Convert a native duration-selector mapping to non-negative seconds."""

    if not isinstance(value, dict):
        return 0.0
    try:
        seconds = (
            float(value.get("days", 0) or 0) * 86400
            + float(value.get("hours", 0) or 0) * 3600
            + float(value.get("minutes", 0) or 0) * 60
            + float(value.get("seconds", 0) or 0)
            + float(value.get("milliseconds", 0) or 0) / 1000
        )
    except (TypeError, ValueError):
        return 0.0
    return seconds if isfinite(seconds) and seconds >= 0 else 0.0


def _edge(event: CanonicalStateEvent, target: str) -> bool:
    """Require a genuine known-state edge; same-state reports are not toggles."""

    return (
        event.old_state not in _UNAVAILABLE_STATES
        and event.new_state not in _UNAVAILABLE_STATES
        and event.old_state != event.new_state
        and event.new_state == target
    )


def _switch_match(
    config: dict[str, Any],
    event: CanonicalStateEvent,
    *,
    entities_key: str,
    policy_key: str,
    target: str,
) -> bool:
    return (
        event.entity_id in config[entities_key]
        and _edge(event, target)
        and origin_matches_policy(event.origin, config[policy_key])
    )


def _match_means(
    config: dict[str, Any], event: CanonicalStateEvent
) -> tuple[list[str], list[str]]:
    activation: list[str] = []
    turn_off: list[str] = []
    if event.entity_id in config[const.CONF_ACTIVATION_MOTION_ENTITIES] and _edge(
        event, "on"
    ):
        activation.append("motion_active")
    if event.entity_id in config[const.CONF_ACTIVATION_CONTACT_OPEN_ENTITIES] and _edge(
        event, "on"
    ):
        activation.append("contact_open")
    illuminance = event.new_attributes.illuminance_lux
    activation_threshold = config[const.CONF_ACTIVATION_ILLUMINANCE_BELOW]
    if (
        event.entity_id in config[const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES]
        and illuminance is not None
        and activation_threshold is not None
        and illuminance < activation_threshold
    ):
        activation.append("illuminance_low")
    if event.entity_id in config[const.CONF_ACTIVATION_PRESENCE_ENTITIES] and _edge(
        event, "home"
    ):
        activation.append("presence_arrival")
    if _switch_match(
        config,
        event,
        entities_key=const.CONF_ACTIVATION_SWITCH_ON_ENTITIES,
        policy_key=const.CONF_ACTIVATION_SWITCH_ON_ORIGIN,
        target="on",
    ):
        activation.append("switch_on")
    if _switch_match(
        config,
        event,
        entities_key=const.CONF_ACTIVATION_SWITCH_OFF_ENTITIES,
        policy_key=const.CONF_ACTIVATION_SWITCH_OFF_ORIGIN,
        target="off",
    ):
        activation.append("switch_off")
    if event.entity_id in config[const.CONF_TURN_OFF_MOTION_ENTITIES] and _edge(
        event, "off"
    ):
        turn_off.append("motion_inactive")
    if event.entity_id in config[const.CONF_TURN_OFF_CONTACT_CLOSED_ENTITIES] and _edge(
        event, "off"
    ):
        turn_off.append("contact_closed")
    turn_off_threshold = config[const.CONF_TURN_OFF_ILLUMINANCE_ABOVE]
    if (
        event.entity_id in config[const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES]
        and illuminance is not None
        and turn_off_threshold is not None
        and illuminance > turn_off_threshold
    ):
        turn_off.append("illuminance_high")
    if event.entity_id in config[const.CONF_TURN_OFF_PRESENCE_ENTITIES] and _edge(
        event, "not_home"
    ):
        turn_off.append("presence_departure")
    if _switch_match(
        config,
        event,
        entities_key=const.CONF_TURN_OFF_SWITCH_ON_ENTITIES,
        policy_key=const.CONF_TURN_OFF_SWITCH_ON_ORIGIN,
        target="on",
    ):
        turn_off.append("switch_on")
    if _switch_match(
        config,
        event,
        entities_key=const.CONF_TURN_OFF_SWITCH_OFF_ENTITIES,
        policy_key=const.CONF_TURN_OFF_SWITCH_OFF_ORIGIN,
        target="off",
    ):
        turn_off.append("switch_off")
    return activation, turn_off


def evaluate_shadow_rule(
    raw_config: dict[str, Any], event: CanonicalStateEvent
) -> ShadowDecision:
    """Evaluate one event without runtime state, preserving the first-slice API."""

    config = normalize_rule(raw_config)
    if event.origin.is_internal:
        return ShadowDecision(
            Operation.NONE,
            (),
            "controller and activator events cannot recursively trigger a rule",
            (),
        )
    if event.old_state in _UNAVAILABLE_STATES or event.new_state in _UNAVAILABLE_STATES:
        return ShadowDecision(
            Operation.NONE, (), "unknown or unavailable reports fail closed", ()
        )
    activation, turn_off = _match_means(config, event)
    if activation and turn_off:
        return ShadowDecision(
            Operation.CONFLICT,
            tuple(f"activate:{item}" for item in activation)
            + tuple(f"turn_off:{item}" for item in turn_off),
            "one event matched both operations; no ordering is guessed",
            (),
        )
    if activation:
        if config[const.CONF_DO_NOT_ACTIVATE]:
            return ShadowDecision(
                Operation.NONE,
                tuple(activation),
                "Activation disabled by configuration",
                (),
            )
        return ShadowDecision(
            Operation.ACTIVATE,
            tuple(activation),
            "accepted activation means",
            tuple(config[const.CONF_ACTIVATE_ENTITIES]),
        )
    if turn_off:
        return ShadowDecision(
            Operation.TURN_OFF,
            tuple(turn_off),
            "accepted turn-off means; timers require the stateful reducer",
            tuple(config[const.CONF_OFF_ENTITIES]),
        )
    return ShadowDecision(Operation.NONE, (), "no configured means matched", ())


def _effect(
    effects: list[EffectProposal], kind: EffectKind, reason: str, **values: Any
) -> None:
    effects.append(EffectProposal(len(effects), kind, reason, **values))


def _cancel_timer(
    state: ShadowRuntimeState,
    effects: list[EffectProposal],
    name: TimerName,
    reason: str,
) -> bool:
    key = name.value
    timer = state.timers.pop(key, None)
    if timer is None:
        return False
    state.timer_generations[key] = (
        max(state.timer_generations.get(key, 0), timer.generation) + 1
    )
    _effect(
        effects,
        EffectKind.TIMER_CANCEL,
        reason,
        timer_name=key,
        generation=timer.generation,
        deadline=timer.deadline,
    )
    return True


def _schedule_timer(
    state: ShadowRuntimeState,
    effects: list[EffectProposal],
    name: TimerName,
    deadline: float,
    source: str,
    *,
    payload: dict[str, Any] | None = None,
    repeated_is_provisional: bool = False,
) -> None:
    key = name.value
    if key in state.timers:
        old_generation = state.timers[key].generation
        if repeated_is_provisional:
            _effect(
                effects,
                EffectKind.PROVISIONAL_POLICY,
                "repeated delayed activation currently replaces the prior job; "
                "paired Hubitat policy is unresolved",
                timer_name=key,
                provisional=True,
            )
        _cancel_timer(state, effects, name, "named timer replaced")
        # Replacement consumes exactly one new named generation. The cancel
        # effect identifies the old generation; the schedule identifies this
        # new one, so a dequeued old callback cannot be mistaken for current.
        generation = old_generation + 1
    else:
        generation = state.timer_generations.get(key, 0) + 1
    state.timer_generations[key] = generation
    state.timers[key] = ShadowTimer(
        name, generation, deadline, source, dict(payload or {})
    )
    _effect(
        effects,
        EffectKind.TIMER_SCHEDULE,
        f"scheduled {source}",
        timer_name=key,
        generation=generation,
        deadline=deadline,
    )


def _pending_stay(state: ShadowRuntimeState) -> bool:
    return TimerName.STAY_MOTION.value in state.timers


def _blocking_motion_entities(config: dict[str, Any]) -> list[str]:
    selected = config[const.CONF_BLOCKING_MOTION_ENTITIES]
    if selected:
        return selected
    return list(
        dict.fromkeys(
            config[const.CONF_ACTIVATION_MOTION_ENTITIES]
            + config[const.CONF_ALL_MOTION_STAY_ENTITIES]
        )
    )


def _turn_off_block_reason(
    config: dict[str, Any], state: ShadowRuntimeState, source: str
) -> str | None:
    for entity_id in config[const.CONF_TURN_OFF_BLOCK_ON_ENTITIES]:
        current = state.entity_states.get(entity_id)
        if current in _UNAVAILABLE_STATES:
            return f"Turn Off blocker {entity_id} is unknown; fail closed"
        if current == "on":
            return f"Turn Off blocker {entity_id} is on"
    if (
        config[const.CONF_BLOCK_WHILE_STAYS_PENDING]
        and _pending_stay(state)
        and source != "motion_stay"
    ):
        return "a stays-based Turn Off is pending"
    if config[const.CONF_BLOCK_WHILE_MOTION_ACTIVE] and source != "motion_stay":
        for entity_id in _blocking_motion_entities(config):
            current = state.entity_states.get(entity_id)
            if current in _UNAVAILABLE_STATES:
                return f"motion blocker {entity_id} is unknown; fail closed"
            if current == "on":
                return f"motion blocker {entity_id} is active"
    return None


def _activation_gate_reason(
    config: dict[str, Any], state: ShadowRuntimeState
) -> str | None:
    if config[const.CONF_DO_NOT_ACTIVATE]:
        return "Activation disabled by configuration"
    if state.paused:
        return "Activation blocked while the rule is paused"
    if state.activation_disabled:
        return "Activation blocked by the Activation-disabled latch"
    if config[const.CONF_MANUAL_OFF_LOCKOUT] and state.manual_off_latched:
        return "Activation blocked by the manual-off lockout"
    return None


def _turn_off_gate_reason(state: ShadowRuntimeState) -> str | None:
    if state.paused:
        return "Turn Off blocked while the rule is paused"
    if state.off_disabled:
        return "Turn Off blocked by the Turn-Off-disabled latch"
    return None


def _record_local_pending_policy(
    effects: list[EffectProposal], reason: str, *, timer_name: str | None = None
) -> None:
    """Mark local-v1 pending-work behavior that lacks paired Hubitat proof."""

    _effect(
        effects,
        EffectKind.PROVISIONAL_POLICY,
        reason,
        timer_name=timer_name,
        provisional=True,
    )


def _set_runtime_latch(
    state: ShadowRuntimeState,
    effects: list[EffectProposal],
    *,
    name: str,
    enabled: bool,
    reason: str,
    event: CanonicalStateEvent | None = None,
    source: str = "state_event",
) -> bool:
    """Mutate one inert runtime latch and retain its provenance in the trace."""

    old_value = bool(getattr(state, name))
    if old_value is enabled:
        return False
    setattr(state, name, enabled)
    _effect(
        effects,
        EffectKind.LATCH_STATE,
        reason,
        latch_name=name,
        old_value=old_value,
        new_value=enabled,
        source=source,
        origin_class=event.origin.origin_class.value if event is not None else None,
    )
    return True


def _update_manual_off_latch(
    config: dict[str, Any],
    state: ShadowRuntimeState,
    effects: list[EffectProposal],
    decisions: list[ShadowDecision],
    event: CanonicalStateEvent,
) -> None:
    """Apply the locally source-proven manual-off edge contract."""

    if (
        not config[const.CONF_MANUAL_OFF_LOCKOUT]
        or event.entity_id not in config[const.CONF_CONTROLLED_ENTITIES]
        or event.origin.is_internal
        or event.old_state in _UNAVAILABLE_STATES
        or event.new_state in _UNAVAILABLE_STATES
        or event.old_state == event.new_state
    ):
        return

    # A real external transition back to on clears the lockout before the same
    # edge is evaluated as an Activation means.  Attribute-only on reports do
    # not qualify, and the detection-origin filter does not constrain reset.
    if event.new_state == "on" and event.old_state != "on":
        reason = "manual-off lockout cleared by a known external on transition"
        if _set_runtime_latch(
            state,
            effects,
            name="manual_off_latched",
            enabled=False,
            reason=reason,
            event=event,
        ):
            decisions.append(ShadowDecision(Operation.NONE, (), reason, ()))
        return

    if not state.logical_active or event.old_state != "on" or event.new_state == "on":
        return
    if not origin_matches_policy(event.origin, config[const.CONF_MANUAL_OFF_ORIGIN]):
        reason = "manual-off edge ignored by the configured event-origin policy"
        decisions.append(ShadowDecision(Operation.NONE, (), reason, ()))
        _effect(effects, EffectKind.BLOCKED, reason)
        return

    reason = (
        f"manual-off lockout latched from {event.origin.origin_class.value} control"
    )
    if _set_runtime_latch(
        state,
        effects,
        name="manual_off_latched",
        enabled=True,
        reason=reason,
        event=event,
    ):
        decisions.append(ShadowDecision(Operation.NONE, (), reason, ()))


def _known_level_pct(value: Any) -> float | None:
    """Return one finite canonical percentage without coercing malformed input."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    level = float(value)
    return level if isfinite(level) and 0 <= level <= 100 else None


def _update_manual_level_latch(
    config: dict[str, Any],
    state: ShadowRuntimeState,
    effects: list[EffectProposal],
    decisions: list[ShadowDecision],
    event: CanonicalStateEvent,
) -> None:
    """Latch a qualifying external light level change against its Act target."""

    if (
        not config.get(const.CONF_MANUAL_LEVEL_OVERRIDE, False)
        or event.entity_id not in config[const.CONF_CONTROLLED_ENTITIES]
        or event.entity_id not in config[const.CONF_ACTIVATE_ENTITIES]
        or not event.entity_id.startswith("light.")
        or not state.logical_active
        or event.origin.is_internal
        or event.old_state in _UNAVAILABLE_STATES
        or event.new_state in _UNAVAILABLE_STATES
        or event.old_state != "on"
        or event.new_state != "on"
    ):
        return
    old_level = _known_level_pct(event.old_attributes.level_pct)
    new_level = _known_level_pct(event.new_attributes.level_pct)
    if old_level is None or new_level is None or old_level == new_level:
        return
    levels = config.get(const.CONF_ACTIVATION_LEVELS, {})
    target = _known_level_pct(
        levels.get(event.entity_id) if isinstance(levels, dict) else None
    )
    if target is None:
        return
    if not origin_matches_policy(event.origin, config[const.CONF_MANUAL_LEVEL_ORIGIN]):
        reason = "manual-level change ignored by the configured event-origin policy"
        decisions.append(ShadowDecision(Operation.NONE, (), reason, ()))
        _effect(effects, EffectKind.BLOCKED, reason)
        return
    # Returning to the configured target never clears an existing override.
    # Only a qualifying change away from the Act target can set the latch.
    if abs(new_level - target) <= 2:
        return
    reason = (
        f"manual-level override latched from {event.origin.origin_class.value} control"
    )
    if _set_runtime_latch(
        state,
        effects,
        name="manual_level_override_latched",
        enabled=True,
        reason=reason,
        event=event,
    ):
        decisions.append(ShadowDecision(Operation.NONE, (), reason, ()))


def _propose_operation(
    effects: list[EffectProposal],
    decisions: list[ShadowDecision],
    operation: Operation,
    means: tuple[str, ...],
    reason: str,
    targets: tuple[str, ...],
) -> None:
    decisions.append(ShadowDecision(operation, means, reason, targets))
    _effect(effects, EffectKind.OPERATION, reason, operation=operation, targets=targets)


def _attempt_turn_off(
    config: dict[str, Any],
    state: ShadowRuntimeState,
    effects: list[EffectProposal],
    decisions: list[ShadowDecision],
    *,
    source: str,
    means: tuple[str, ...],
    allow_delay: bool = True,
) -> None:
    vacancy_targets: tuple[str, ...] | None = None
    if not state.logical_active:
        if not config[const.CONF_TURN_OFF_EVEN_IF_PARTIAL]:
            reason = "Turn Off ignored because the rule is already logically inactive"
            decisions.append(ShadowDecision(Operation.NONE, means, reason, ()))
            _effect(effects, EffectKind.BLOCKED, reason)
            return
        off_entities = config[const.CONF_OFF_ENTITIES]
        unknown = [
            entity_id
            for entity_id in off_entities
            if state.entity_states.get(entity_id) in _UNAVAILABLE_STATES
        ]
        if unknown:
            reason = (
                "vacancy cleanup failed closed because Off participant state is "
                f"unknown: {', '.join(unknown)}"
            )
            decisions.append(ShadowDecision(Operation.NONE, means, reason, ()))
            _effect(effects, EffectKind.BLOCKED, reason)
            return
        vacancy_targets = tuple(
            entity_id
            for entity_id in off_entities
            if state.entity_states.get(entity_id) == "on"
        )
        if not vacancy_targets:
            reason = "vacancy cleanup found no known-on Off participants"
            decisions.append(ShadowDecision(Operation.NONE, means, reason, ()))
            _effect(effects, EffectKind.BLOCKED, reason)
            return
    if reason := _turn_off_gate_reason(state):
        decisions.append(ShadowDecision(Operation.NONE, means, reason, ()))
        _effect(effects, EffectKind.BLOCKED, reason)
        return
    if (
        config.get(const.CONF_MANUAL_LEVEL_OVERRIDE, False)
        and state.manual_level_override_latched
        and _MANUAL_LEVEL_BLOCKED_MEANS.intersection(means)
    ):
        reason = "manual-level override prevents motion-derived Turn Off"
        _record_local_pending_policy(
            effects,
            "local v1 blocks only motion-inactive and motion-stay Turn Off "
            "means after a manual level override; paired Hubitat source scope "
            "is unresolved",
        )
        decisions.append(ShadowDecision(Operation.NONE, means, reason, ()))
        _effect(effects, EffectKind.BLOCKED, reason)
        return
    if reason := _turn_off_block_reason(config, state, source):
        decisions.append(ShadowDecision(Operation.NONE, means, reason, ()))
        _effect(effects, EffectKind.BLOCKED, reason)
        return
    # A Turn Off that passed every acceptance gate owns the pending direction.
    # Cancel delayed Activation before an off delay is scheduled so opposite
    # jobs cannot race one another.
    _cancel_timer(state, effects, TimerName.ACTIVATION_DELAY, "Turn Off accepted")
    delay = duration_seconds(config[const.CONF_TURN_OFF_DELAY]) if allow_delay else 0
    if delay > 0:
        _schedule_timer(
            state,
            effects,
            TimerName.OFF_DELAY,
            state.now + delay,
            source,
            payload={"means": list(means)},
        )
        decisions.append(
            ShadowDecision(
                Operation.NONE,
                means,
                "accepted Turn Off means; off delay scheduled",
                (),
            )
        )
        return
    # Terminal Turn Off consumes every applicable named off/elapsed job. This
    # is intentionally idempotent when the current timer was already dequeued.
    _cancel_timer(state, effects, TimerName.OFF_DELAY, "terminal Turn Off")
    _cancel_timer(state, effects, TimerName.ELAPSED_OFF, "terminal Turn Off")
    _cancel_timer(state, effects, TimerName.ACTIVATION_DELAY, "terminal Turn Off")
    _set_runtime_latch(
        state,
        effects,
        name="manual_level_override_latched",
        enabled=False,
        reason="manual-level override cleared by accepted terminal Turn Off",
        source="terminal_turn_off",
    )
    state.logical_active = False
    _propose_operation(
        effects,
        decisions,
        Operation.TURN_OFF,
        means,
        f"accepted vacancy cleanup from {source}"
        if vacancy_targets is not None
        else f"accepted Turn Off from {source}",
        vacancy_targets
        if vacancy_targets is not None
        else tuple(config[const.CONF_OFF_ENTITIES]),
    )


def _refresh_elapsed(
    config: dict[str, Any], state: ShadowRuntimeState, effects: list[EffectProposal]
) -> None:
    seconds = duration_seconds(config[const.CONF_ELAPSED_TURN_OFF])
    if seconds <= 0:
        _cancel_timer(state, effects, TimerName.ELAPSED_OFF, "elapsed disabled")
        return
    if (
        config[const.CONF_ELAPSED_FROM] == const.ELAPSED_FROM_FIRST
        and TimerName.ELAPSED_OFF.value in state.timers
    ):
        return
    _schedule_timer(
        state, effects, TimerName.ELAPSED_OFF, state.now + seconds, "elapsed"
    )


def _accept_activation(
    config: dict[str, Any],
    state: ShadowRuntimeState,
    effects: list[EffectProposal],
    decisions: list[ShadowDecision],
    means: tuple[str, ...],
) -> None:
    if reason := _activation_gate_reason(config, state):
        decisions.append(ShadowDecision(Operation.NONE, means, reason, ()))
        _effect(effects, EffectKind.BLOCKED, reason)
        return
    _cancel_timer(state, effects, TimerName.OFF_DELAY, "accepted activation")
    _cancel_timer(state, effects, TimerName.GRACE_OFF, "accepted activation")
    _cancel_timer(state, effects, TimerName.STAY_MOTION, "accepted activation")
    state.motion_stay_started_at = None
    _refresh_elapsed(config, state, effects)
    if state.logical_active:
        decisions.append(
            ShadowDecision(
                Operation.NONE,
                means,
                "accepted activation; already logically active",
                (),
            )
        )
        return
    delay = duration_seconds(config[const.CONF_ACTIVATION_DELAY])
    if delay > 0:
        _schedule_timer(
            state,
            effects,
            TimerName.ACTIVATION_DELAY,
            state.now + delay,
            "activation",
            payload={"means": list(means)},
            repeated_is_provisional=True,
        )
        decisions.append(
            ShadowDecision(
                Operation.NONE,
                means,
                "accepted activation means; activation delay scheduled",
                (),
            )
        )
        return
    state.logical_active = True
    _propose_operation(
        effects,
        decisions,
        Operation.ACTIVATE,
        means,
        "accepted activation",
        tuple(config[const.CONF_ACTIVATE_ENTITIES]),
    )


def _all_motion_inactive(config: dict[str, Any], state: ShadowRuntimeState) -> bool:
    entities = config[const.CONF_ALL_MOTION_STAY_ENTITIES]
    return bool(entities) and all(
        state.entity_states.get(item) == "off" for item in entities
    )


def _selected_motion_entities(config: dict[str, Any]) -> set[str]:
    """Return every motion entity whose truth participates in this slice."""

    return set(
        config[const.CONF_ACTIVATION_MOTION_ENTITIES]
        + config[const.CONF_TURN_OFF_MOTION_ENTITIES]
        + config[const.CONF_ALL_MOTION_STAY_ENTITIES]
        + _blocking_motion_entities(config)
    )


def _tracked_state_entities(config: dict[str, Any]) -> set[str]:
    """Return entities whose current truth is reducer safety state."""

    return (
        _selected_motion_entities(config)
        | set(config[const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES])
        | set(config[const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES])
        | set(config[const.CONF_OFF_ENTITIES])
        | set(config[const.CONF_TURN_OFF_BLOCK_ON_ENTITIES])
        | set(config[const.CONF_ALL_OFF_ENTITIES])
    )


def _record_illuminance_policy(
    config: dict[str, Any],
    effects: list[EffectProposal],
    event: CanonicalStateEvent,
) -> None:
    """Trace the strict threshold and repeated-report policy as provisional."""

    selected = event.entity_id in {
        *config[const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES],
        *config[const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES],
    }
    illuminance = event.new_attributes.illuminance_lux
    if not selected or illuminance is None:
        return
    if event.event_kind == "state_reported":
        _effect(
            effects,
            EffectKind.PROVISIONAL_POLICY,
            "each repeated illuminance report is independently evaluated; paired "
            "Hubitat repeat policy is unresolved",
            provisional=True,
        )
    thresholds = (
        config[const.CONF_ACTIVATION_ILLUMINANCE_BELOW],
        config[const.CONF_TURN_OFF_ILLUMINANCE_ABOVE],
    )
    if illuminance in {item for item in thresholds if item is not None}:
        _effect(
            effects,
            EffectKind.PROVISIONAL_POLICY,
            "illuminance equality is currently inert because thresholds use strict "
            "below/above matching; paired Hubitat equality is unresolved",
            provisional=True,
        )


def _state_value(value: str | None) -> str:
    return str(value) if value not in {None, ""} else "unknown"


def _reconcile_all_off(
    config: dict[str, Any],
    state: ShadowRuntimeState,
    effects: list[EffectProposal],
) -> bool:
    """Clear logical state at the explicit all-off boundary without commands."""

    entities = config[const.CONF_ALL_OFF_ENTITIES]
    if (
        not entities
        or TimerName.ACTIVATION_DELAY.value in state.timers
        or not all(state.entity_states.get(item) == "off" for item in entities)
    ):
        return False
    changed = (
        state.logical_active
        or state.manual_level_override_latched
        or TimerName.ELAPSED_OFF.value in state.timers
    )
    if not changed:
        return False
    state.logical_active = False
    _cancel_timer(state, effects, TimerName.ELAPSED_OFF, "all-off reconciliation")
    _set_runtime_latch(
        state,
        effects,
        name="manual_level_override_latched",
        enabled=False,
        reason="manual-level override cleared by all-off reconciliation",
        source="all_off_reconciliation",
    )
    _effect(
        effects,
        EffectKind.STATE_RECONCILE,
        "all selected all-off entities are known off",
    )
    return True


def _update_motion_stay(
    config: dict[str, Any],
    state: ShadowRuntimeState,
    effects: list[EffectProposal],
    event: CanonicalStateEvent,
) -> None:
    entities = config[const.CONF_ALL_MOTION_STAY_ENTITIES]
    if event.entity_id not in entities:
        return
    if event.new_state == "on":
        state.motion_stay_started_at = None
        _cancel_timer(
            state, effects, TimerName.STAY_MOTION, "selected motion became active"
        )
        return
    if not _all_motion_inactive(config, state):
        state.motion_stay_started_at = None
        _cancel_timer(
            state, effects, TimerName.STAY_MOTION, "not all selected motion is inactive"
        )
        return
    if state.motion_stay_started_at is None:
        state.motion_stay_started_at = state.now
    if TimerName.STAY_MOTION.value not in state.timers:
        _schedule_timer(
            state,
            effects,
            TimerName.STAY_MOTION,
            state.motion_stay_started_at
            + duration_seconds(config[const.CONF_MOTION_STAY]),
            "motion_stay",
        )


def _consume_timer(
    config: dict[str, Any],
    state: ShadowRuntimeState,
    effects: list[EffectProposal],
    decisions: list[ShadowDecision],
    timer: ShadowTimer,
) -> None:
    current = state.timers.get(timer.name.value)
    if current is None or current.generation != timer.generation:
        return
    state.timers.pop(timer.name.value, None)
    _effect(
        effects,
        EffectKind.TIMER_CONSUME,
        f"consumed {timer.source}",
        timer_name=timer.name.value,
        generation=timer.generation,
        deadline=timer.deadline,
    )
    means = tuple(str(item) for item in timer.payload.get("means", []))
    if timer.name is TimerName.ELAPSED_OFF:
        means = ("elapsed",)
    elif timer.name is TimerName.STAY_MOTION:
        means = ("motion_stay",)
    if timer.name is TimerName.ACTIVATION_DELAY:
        if reason := _activation_gate_reason(config, state):
            _record_local_pending_policy(
                effects,
                "local v1 consumes a due delayed Activation while its runtime "
                "or configuration gate is active; paired Hubitat policy is "
                "unresolved",
                timer_name=timer.name.value,
            )
            decisions.append(ShadowDecision(Operation.NONE, means, reason, ()))
            _effect(effects, EffectKind.BLOCKED, reason)
            return
        if state.logical_active:
            decisions.append(
                ShadowDecision(
                    Operation.NONE,
                    means,
                    "delayed activation completed while already logically active",
                    (),
                )
            )
            return
        state.logical_active = True
        _propose_operation(
            effects,
            decisions,
            Operation.ACTIVATE,
            means,
            "accepted delayed activation completed without rechecking its source",
            tuple(config[const.CONF_ACTIVATE_ENTITIES]),
        )
    elif timer.name in {
        TimerName.OFF_DELAY,
        TimerName.ELAPSED_OFF,
        TimerName.STAY_MOTION,
    } and (reason := _turn_off_gate_reason(state)):
        if timer.name is TimerName.STAY_MOTION:
            state.motion_stay_started_at = None
        _record_local_pending_policy(
            effects,
            "local v1 consumes a due Turn Off timer while its runtime gate is "
            "active; paired Hubitat policy is unresolved",
            timer_name=timer.name.value,
        )
        decisions.append(ShadowDecision(Operation.NONE, means, reason, ()))
        _effect(effects, EffectKind.BLOCKED, reason)
    elif timer.name is TimerName.ELAPSED_OFF:
        _attempt_turn_off(
            config, state, effects, decisions, source="elapsed", means=("elapsed",)
        )
    elif timer.name is TimerName.OFF_DELAY:
        _attempt_turn_off(
            config,
            state,
            effects,
            decisions,
            source=timer.source,
            means=means,
            allow_delay=False,
        )
    elif timer.name is TimerName.STAY_MOTION:
        state.motion_stay_started_at = None
        if not _all_motion_inactive(config, state):
            reason = (
                "motion stay reached its deadline but current state is not all inactive"
            )
            decisions.append(
                ShadowDecision(Operation.NONE, ("motion_stay",), reason, ())
            )
            _effect(effects, EffectKind.BLOCKED, reason)
            return
        _attempt_turn_off(
            config,
            state,
            effects,
            decisions,
            source="motion_stay",
            means=("motion_stay",),
        )


def _advance(
    config: dict[str, Any],
    state: ShadowRuntimeState,
    effects: list[EffectProposal],
    decisions: list[ShadowDecision],
    target: float,
) -> None:
    if not isfinite(target) or target < state.now:
        raise ValueError("virtual clock cannot move backward or become non-finite")
    provisional_deadlines: set[float] = set()
    while True:
        due = sorted(
            (timer for timer in state.timers.values() if timer.deadline <= target),
            key=lambda item: (item.deadline, item.name.value, item.generation),
        )
        if not due:
            break
        first_deadline = due[0].deadline
        same_deadline = [timer for timer in due if timer.deadline == first_deadline]
        if len(same_deadline) > 1 and first_deadline not in provisional_deadlines:
            provisional_deadlines.add(first_deadline)
            _effect(
                effects,
                EffectKind.PROVISIONAL_POLICY,
                "same-deadline timers currently reduce in stable name and generation "
                "order; paired Hubitat ordering is unresolved",
                deadline=first_deadline,
                provisional=True,
            )
        timer = due[0]
        state.now = timer.deadline
        _consume_timer(config, state, effects, decisions, timer)
    state.now = target


def _pending_for_control(
    state: ShadowRuntimeState, flag: ControlFlag
) -> tuple[str, ...]:
    if flag is ControlFlag.ACTIVATION_DISABLED:
        names = {TimerName.ACTIVATION_DELAY.value}
    elif flag is ControlFlag.OFF_DISABLED:
        names = {
            TimerName.OFF_DELAY.value,
            TimerName.ELAPSED_OFF.value,
            TimerName.STAY_MOTION.value,
            TimerName.GRACE_OFF.value,
        }
    else:
        names = {item.value for item in TimerName}
    return tuple(sorted(set(state.timers) & names))


def reduce_shadow_rule(
    raw_config: dict[str, Any], runtime: ShadowRuntimeState, reducer_input: ReducerInput
) -> ShadowTransition:
    """Reduce one input against an isolated virtual clock and propose effects."""

    config = normalize_rule(raw_config)
    state = runtime.copy()
    effects: list[EffectProposal] = []
    decisions: list[ShadowDecision] = []
    if isinstance(reducer_input, AdvanceClock):
        _advance(config, state, effects, decisions, reducer_input.at)
        return ShadowTransition(state, tuple(effects), tuple(decisions))
    if isinstance(reducer_input, SetControlFlag):
        if any(timer.deadline == reducer_input.at for timer in state.timers.values()):
            _effect(
                effects,
                EffectKind.PROVISIONAL_POLICY,
                "timer deadlines currently reduce before control changes at the "
                "same virtual instant; paired Hubitat ordering is unresolved",
                provisional=True,
            )
        _advance(config, state, effects, decisions, reducer_input.at)
        old_value = bool(getattr(state, reducer_input.flag.value))
        new_value = bool(reducer_input.enabled)
        setattr(state, reducer_input.flag.value, new_value)
        _effect(
            effects,
            EffectKind.CONTROL_STATE,
            f"set {reducer_input.flag.value} to {new_value}",
            control_flag=reducer_input.flag.value,
            old_value=old_value,
            new_value=new_value,
            source=reducer_input.source,
        )
        pending = _pending_for_control(state, reducer_input.flag)
        if new_value and not old_value and pending:
            _record_local_pending_policy(
                effects,
                "local v1 preserves pending named timers when a runtime gate is "
                "enabled; paired Hubitat policy is unresolved",
            )
        return ShadowTransition(state, tuple(effects), tuple(decisions))
    if isinstance(reducer_input, CanonicalDirectTrigger):
        if any(timer.deadline == reducer_input.at for timer in state.timers.values()):
            _effect(
                effects,
                EffectKind.PROVISIONAL_POLICY,
                "timer deadlines currently reduce before direct triggers at the "
                "same virtual instant; paired Hubitat ordering is unresolved",
                provisional=True,
            )
        _advance(config, state, effects, decisions, reducer_input.at)
        if (
            reducer_input.operation not in {Operation.ACTIVATE, Operation.TURN_OFF}
            or reducer_input.trigger_platform not in {"device", "event"}
            or isinstance(reducer_input.trigger_slot, bool)
            or reducer_input.trigger_slot < 0
        ):
            decisions.append(
                ShadowDecision(
                    Operation.NONE,
                    (),
                    "malformed or unsupported direct trigger failed closed",
                    (),
                )
            )
            return ShadowTransition(state, tuple(effects), tuple(decisions))
        means = ("direct_trigger",)
        if reducer_input.operation is Operation.ACTIVATE:
            _accept_activation(config, state, effects, decisions, means)
        else:
            _attempt_turn_off(
                config,
                state,
                effects,
                decisions,
                source="direct_trigger",
                means=means,
            )
        _advance(config, state, effects, decisions, state.now)
        return ShadowTransition(state, tuple(effects), tuple(decisions))
    event = reducer_input
    event_at = state.now if event.at is None else event.at
    if any(timer.deadline == event_at for timer in state.timers.values()):
        _effect(
            effects,
            EffectKind.PROVISIONAL_POLICY,
            "timer deadlines currently reduce before external events at the same "
            "virtual instant; paired Hubitat ordering is unresolved",
            provisional=True,
        )
    _advance(config, state, effects, decisions, event_at)
    # Manual-control state is derived from the pre-reconciliation logical room
    # state.  This lets a physical final-light-off edge latch the lockout even
    # when that same report subsequently satisfies explicit all-off truth.
    _update_manual_off_latch(config, state, effects, decisions, event)
    _update_manual_level_latch(config, state, effects, decisions, event)
    # All-off indicator reports are state reconciliation, including reports
    # caused by this controller. Record them before recursion suppression so
    # logical state follows device truth without recursively running a means.
    reconciled = False
    if event.entity_id in config[const.CONF_ALL_OFF_ENTITIES]:
        state.entity_states[event.entity_id] = _state_value(event.new_state)
        reconciled = _reconcile_all_off(config, state, effects)
    if event.origin.is_internal:
        decisions.append(
            ShadowDecision(
                Operation.NONE,
                (),
                "controller and activator events cannot recursively trigger a rule",
                (),
            )
        )
        return ShadowTransition(state, tuple(effects), tuple(decisions))
    if reconciled:
        decisions.append(
            ShadowDecision(
                Operation.NONE,
                (),
                "all-off state reconciled without a device operation",
                (),
            )
        )
        return ShadowTransition(state, tuple(effects), tuple(decisions))
    if event.old_state in _UNAVAILABLE_STATES or event.new_state in _UNAVAILABLE_STATES:
        if event.entity_id in _tracked_state_entities(config):
            state.entity_states[event.entity_id] = _state_value(event.new_state)
            if event.entity_id in config[const.CONF_ALL_MOTION_STAY_ENTITIES]:
                if event.new_state in _UNAVAILABLE_STATES:
                    state.motion_stay_started_at = None
                    _cancel_timer(
                        state,
                        effects,
                        TimerName.STAY_MOTION,
                        "selected motion became unknown or unavailable; fail closed",
                    )
                else:
                    # A known recovery updates aggregation, but the unavailable
                    # edge itself never qualifies as an Activation/Turn Off edge.
                    _update_motion_stay(config, state, effects, event)
        decisions.append(
            ShadowDecision(
                Operation.NONE, (), "unknown or unavailable reports fail closed", ()
            )
        )
        return ShadowTransition(state, tuple(effects), tuple(decisions))
    state.entity_states[event.entity_id] = str(event.new_state)
    _update_motion_stay(config, state, effects, event)
    _record_illuminance_policy(config, effects, event)
    activation, turn_off = _match_means(config, event)
    if activation and turn_off:
        _propose_operation(
            effects,
            decisions,
            Operation.CONFLICT,
            tuple(f"activate:{item}" for item in activation)
            + tuple(f"turn_off:{item}" for item in turn_off),
            "one event matched both operations; no ordering is guessed",
            (),
        )
    elif activation:
        _accept_activation(config, state, effects, decisions, tuple(activation))
    elif turn_off:
        _attempt_turn_off(
            config, state, effects, decisions, source=turn_off[0], means=tuple(turn_off)
        )
    elif not effects or all(
        effect.kind is EffectKind.PROVISIONAL_POLICY for effect in effects
    ):
        decisions.append(
            ShadowDecision(Operation.NONE, (), "no configured means matched", ())
        )
    _advance(config, state, effects, decisions, state.now)
    return ShadowTransition(state, tuple(effects), tuple(decisions))

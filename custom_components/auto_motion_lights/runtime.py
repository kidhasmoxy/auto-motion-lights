"""Live shadow runtime for the v2 reducer, including autonomous deadlines."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from math import isfinite
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.exceptions import UnsupportedStorageVersionError
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    trigger as trigger_helper,
)
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.helpers.storage import Store

from . import const
from .commands import (
    ArmValidationError,
    CommandCancelledError,
    CommandSpec,
    SerializedCommandWorker,
    TestControlGate,
    state_matches_target,
    translate_operation_proposal,
)
from .direct_triggers import (
    DirectTriggerConfigError,
    validate_direct_trigger_config,
)
from .engine import (
    AdvanceClock,
    CanonicalAttributes,
    CanonicalDirectTrigger,
    CanonicalStateEvent,
    Operation,
    ReducerInput,
    ShadowRuntimeState,
    ShadowTimer,
    ShadowTransition,
    TimerName,
    reduce_shadow_rule,
)
from .model import normalize_rule
from .provenance import EventOrigin, OriginClass, OriginConfidence, classify_origin
from .provenance_adapters import ProvenanceAdapterRegistry

_HISTORY_LIMIT: Final = 100
_RUNTIME_SCHEMA: Final = 1
_STORE_VERSION: Final = 1
_SAVE_DELAY: Final = 5
_BACKWARD_CLOCK_TOLERANCE: Final = timedelta(minutes=5)
_RESTORE_STATUS_LIMIT: Final = 100
_PILOT_TTL_SECONDS: Final = 15 * 60
_PILOT_ERROR_LIMIT: Final = 256
_PILOT_COUNT_LIMIT: Final = 1_000_000_000
_KNOWN_TIMER_MEANS: Final = frozenset(
    {
        "contact_closed",
        "contact_open",
        "direct_trigger",
        "elapsed",
        "illuminance_high",
        "illuminance_low",
        "motion_active",
        "motion_inactive",
        "motion_stay",
        "presence_arrival",
        "presence_departure",
        "switch_off",
        "switch_on",
    }
)
_KNOWN_TIMER_SOURCES: Final = _KNOWN_TIMER_MEANS | {
    "activation",
    "grace",
    "motion_stay",
}
_ACTIVATION_TIMER_MEANS: Final = frozenset(
    {
        "motion_active",
        "contact_open",
        "direct_trigger",
        "illuminance_low",
        "presence_arrival",
        "switch_on",
        "switch_off",
    }
)
_OFF_TIMER_MEANS: Final = frozenset(
    {
        "motion_inactive",
        "motion_stay",
        "contact_closed",
        "direct_trigger",
        "elapsed",
        "illuminance_high",
        "presence_departure",
        "switch_on",
        "switch_off",
    }
)
_TIMER_MODE: Final = "autonomous_shadow"
_LIMITATIONS: Final[tuple[str, ...]] = (
    "Reducer effects remain inert; only one explicitly armed, 15-minute pilot "
    "bridge can translate supported operations into device service calls.",
    "Selected logical state, manual latches, and named timers survive a clean "
    "reload; event history and live control gates do not.",
    "Unmatched Home Assistant events remain Unknown and are never guessed to be "
    "physical or internal; controller provenance requires an exact pending "
    "command context or parent ID.",
    "Generic user and parent contexts are retained only as derived causality "
    "hints; dashboard, automation, voice, and physical sources require "
    "adapter-specific evidence.",
    "The provenance-adapter registry is dormant; no production platform adapter "
    "or time-correlated physical inference is installed.",
    "Only static Home Assistant event/device direct triggers are live; state, "
    "time, sun, numeric-state, templated, and action-shaped configurations fail "
    "closed.",
    "Direct triggers never establish physical state provenance and are never "
    "time-correlated with later entity changes.",
    "Selected illuminance thresholds are strict and equality/repeated-report "
    "policy remains provisional.",
)


def _config_revision(config: Mapping[str, object]) -> str:
    """Match the rule API's stable normalized-configuration revision."""

    encoded = json.dumps(
        config, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()
    return sha256(encoded).hexdigest()


def _parse_utc(value: object) -> datetime | None:
    """Parse a timezone-aware ISO timestamp and normalize it to UTC."""

    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _strict_timer_payload(value: object) -> dict[str, Any] | None:
    """Accept only the reducer's bounded, non-executable means payload."""

    if not isinstance(value, Mapping) or set(value) - {"means"}:
        return None
    means = value.get("means", [])
    if not isinstance(means, list) or len(means) > 32:
        return None
    if not all(isinstance(item, str) and item in _KNOWN_TIMER_MEANS for item in means):
        return None
    return {"means": list(means)} if means else {}


def _timer_contract_valid(
    name: TimerName, source: str, payload: Mapping[str, object]
) -> bool:
    """Require one restored job to match the reducer's producer contract."""

    raw_means = payload.get("means", [])
    means = raw_means if isinstance(raw_means, list) else []
    unique = len(means) == len(set(means))
    if name is TimerName.ACTIVATION_DELAY:
        return (
            source == "activation"
            and bool(means)
            and unique
            and all(item in _ACTIVATION_TIMER_MEANS for item in means)
        )
    if name is TimerName.OFF_DELAY:
        return (
            bool(means)
            and unique
            and all(item in _OFF_TIMER_MEANS for item in means)
            and source == means[0]
        )
    if name is TimerName.ELAPSED_OFF:
        return source == "elapsed" and not means
    if name is TimerName.STAY_MOTION:
        return source == "motion_stay" and not means
    return False


@dataclass(frozen=True, slots=True)
class ShadowRule:
    """One normalized rule definition that cannot dispatch device commands."""

    subentry_id: str
    rule_id: str
    config: dict[str, object]


@dataclass(slots=True)
class LiveShadowClock:
    """Nondecreasing reducer time relative to one runtime load."""

    monotonic: Callable[[], float]
    origin: float
    last: float = 0.0

    @classmethod
    def from_hass(cls, hass: HomeAssistant) -> LiveShadowClock:
        """Bind reducer time to Home Assistant's event-loop monotonic clock."""

        monotonic = hass.loop.time
        return cls(monotonic, monotonic())

    def now(self) -> float:
        """Return finite, nondecreasing seconds since this runtime loaded."""

        current = float(self.monotonic()) - self.origin
        if not isfinite(current):
            current = self.last
        self.last = max(self.last, current, 0.0)
        return self.last


@dataclass(frozen=True, slots=True)
class ShadowTransitionRecord:
    """One bounded, JSON-safe observation of a live reducer transition."""

    sequence: int
    event_id: str
    observed_at: str
    reducer_at: float
    rule_id: str
    rule_name: str
    event: dict[str, Any]
    decisions: tuple[dict[str, Any], ...]
    effects: tuple[dict[str, Any], ...]
    runtime_state: dict[str, Any]
    due_lateness: tuple[dict[str, Any], ...]
    timer_mode: str = _TIMER_MODE
    autonomous_timers: bool = True
    effects_suppressed: bool = True
    commands_enabled: bool = False

    def as_dict(self) -> dict[str, Any]:
        """Return an isolated payload safe for HTTP and diagnostics callers."""

        return deepcopy(asdict(self))


def _canonical_level_pct(state: State | None) -> float | None:
    """Normalize Home Assistant light brightness to a strict percentage."""

    if state is None or not state.entity_id.startswith("light."):
        return None
    value = state.attributes.get("brightness")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    brightness = float(value)
    if not isfinite(brightness) or not 0 <= brightness <= 255:
        return None
    return brightness * 100 / 255


def _canonical_illuminance_lux(state: State | None) -> float | None:
    """Normalize one finite, nonnegative illuminance sensor report."""

    if state is None or not state.entity_id.startswith("sensor."):
        return None
    try:
        illuminance = float(state.state)
    except (TypeError, ValueError):
        return None
    if not isfinite(illuminance) or illuminance < 0:
        return None
    return illuminance


def canonical_attributes_from_state(state: State | None) -> CanonicalAttributes:
    """Convert one Home Assistant state into reducer-owned attributes."""

    return CanonicalAttributes(
        level_pct=_canonical_level_pct(state),
        illuminance_lux=_canonical_illuminance_lux(state),
    )


def canonical_event_from_ha(
    event: Event, *, at: float, origin_override: EventOrigin | None = None
) -> CanonicalStateEvent | None:
    """Convert one changed/reported state without inferring physical provenance."""

    if event.event_type not in {"state_changed", "state_reported"}:
        return None
    entity_id = event.data.get("entity_id")
    new = event.data.get("new_state")
    old = event.data.get("old_state")
    if not isinstance(entity_id, str):
        return None
    if old is not None and not isinstance(old, State):
        return None
    if new is not None and not isinstance(new, State):
        return None
    if event.event_type == "state_reported":
        if new is None:
            return None
        old = new
    if (old is not None and old.entity_id != entity_id) or (
        new is not None and new.entity_id != entity_id
    ):
        return None
    old_attributes = canonical_attributes_from_state(old)
    new_attributes = canonical_attributes_from_state(new)
    event_kind = str(event.event_type)
    if (
        event.event_type == "state_changed"
        and old is not None
        and new is not None
        and old.state == "on"
        and new.state == "on"
        and old_attributes.level_pct is not None
        and new_attributes.level_pct is not None
        and old_attributes.level_pct != new_attributes.level_pct
    ):
        event_kind = "level_changed"
    # The Event owns the causality for this delivery. A State object may be retained
    # across reports (and a malformed synthetic event can disagree), so its context
    # must never override the current event's provenance hint.
    context = event.context
    origin = classify_origin(context)
    if context.user_id is not None:
        origin = EventOrigin(
            OriginClass.UNKNOWN,
            OriginConfidence.DERIVED,
            context.id,
            context.parent_id,
            context.user_id,
            evidence=("user context observed; source not proven",),
        )
    elif context.parent_id is not None:
        origin = EventOrigin(
            OriginClass.UNKNOWN,
            OriginConfidence.DERIVED,
            context.id,
            context.parent_id,
            context.user_id,
            evidence=("parent context observed; source not proven",),
        )
    if origin_override is not None:
        physical_override = (
            event.event_type == "state_changed"
            and origin_override.origin_class is OriginClass.PHYSICAL
            and origin_override.confidence is OriginConfidence.EXPLICIT
            and origin_override.adapter_id is not None
            and origin_override.context_id == event.context.id
        )
        controller_override = (
            event.event_type in {"state_changed", "state_reported"}
            and origin_override.origin_class is OriginClass.CONTROLLER
            and origin_override.confidence is OriginConfidence.EXPLICIT
            and origin_override.context_id == event.context.id
        )
        if physical_override or controller_override:
            origin = origin_override
    return CanonicalStateEvent(
        entity_id=entity_id,
        old_state=old.state if old is not None else None,
        new_state=new.state if new is not None else None,
        origin=origin,
        event_kind=event_kind,
        at=at,
        old_attributes=old_attributes,
        new_attributes=new_attributes,
    )


def live_input_entities(config: Mapping[str, object]) -> tuple[str, ...]:
    """Return the implemented live inputs for one normalized rule."""

    fields = (
        const.CONF_CONTROLLED_ENTITIES,
        const.CONF_ACTIVATION_MOTION_ENTITIES,
        const.CONF_ACTIVATION_CONTACT_OPEN_ENTITIES,
        const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES,
        const.CONF_ACTIVATION_PRESENCE_ENTITIES,
        const.CONF_ACTIVATION_SWITCH_ON_ENTITIES,
        const.CONF_ACTIVATION_SWITCH_OFF_ENTITIES,
        const.CONF_TURN_OFF_MOTION_ENTITIES,
        const.CONF_TURN_OFF_CONTACT_CLOSED_ENTITIES,
        const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES,
        const.CONF_TURN_OFF_PRESENCE_ENTITIES,
        const.CONF_TURN_OFF_SWITCH_ON_ENTITIES,
        const.CONF_TURN_OFF_SWITCH_OFF_ENTITIES,
        const.CONF_ALL_MOTION_STAY_ENTITIES,
        const.CONF_BLOCKING_MOTION_ENTITIES,
        const.CONF_TURN_OFF_BLOCK_ON_ENTITIES,
        const.CONF_ALL_OFF_ENTITIES,
    )
    entities: set[str] = set()
    for field in fields:
        value = config.get(field, [])
        if isinstance(value, list):
            entities.update(item for item in value if isinstance(item, str))
    return tuple(sorted(entities))


def live_report_entities(config: Mapping[str, object]) -> tuple[str, ...]:
    """Return illuminance inputs and outputs with meaningful unchanged reports."""

    entities: set[str] = set()
    for field in (
        const.CONF_CONTROLLED_ENTITIES,
        const.CONF_ACTIVATION_ILLUMINANCE_ENTITIES,
        const.CONF_TURN_OFF_ILLUMINANCE_ENTITIES,
    ):
        value = config.get(field, [])
        if isinstance(value, list):
            entities.update(item for item in value if isinstance(item, str))
    return tuple(sorted(entities))


def _state_value(state: State | None) -> str:
    return state.state if state is not None else "unknown"


def _compact_runtime_state(state: ShadowRuntimeState) -> dict[str, Any]:
    """Summarize state without duplicating the entire tracked-entity map."""

    return {
        "now": state.now,
        "logical_active": state.logical_active,
        "paused": state.paused,
        "activation_disabled": state.activation_disabled,
        "off_disabled": state.off_disabled,
        "manual_off_latched": state.manual_off_latched,
        "manual_level_override_latched": state.manual_level_override_latched,
        "motion_stay_started_at": state.motion_stay_started_at,
        "tracked_entity_count": len(state.entity_states),
        "pending_timers": [
            {
                "name": timer.name.value,
                "generation": timer.generation,
                "deadline": timer.deadline,
                "source": timer.source,
            }
            for timer in sorted(
                state.timers.values(),
                key=lambda item: (item.deadline, item.name.value, item.generation),
            )
        ],
    }


def _event_payload(event: CanonicalStateEvent) -> dict[str, Any]:
    origin_label = event.origin.origin_class.value
    if "user context observed; source not proven" in event.origin.evidence:
        origin_label = "user context (derived; source not proven)"
    elif "parent context observed; source not proven" in event.origin.evidence:
        origin_label = "parent context (derived; source not proven)"
    return {
        "input_kind": "state_event",
        "at": event.at,
        "entity_id": event.entity_id,
        "old_state": event.old_state,
        "new_state": event.new_state,
        "event_kind": event.event_kind,
        "old_level_pct": event.old_attributes.level_pct,
        "new_level_pct": event.new_attributes.level_pct,
        "old_illuminance_lux": event.old_attributes.illuminance_lux,
        "new_illuminance_lux": event.new_attributes.illuminance_lux,
        "origin": event.origin.origin_class.value,
        "origin_label": origin_label,
        "origin_confidence": event.origin.confidence.value,
        "origin_evidence": list(event.origin.evidence),
        "origin_adapter_id": event.origin.adapter_id,
        "origin_evidence_codes": list(event.origin.evidence_codes),
    }


def _timer_payload(
    *, timer_name: str, generation: int, deadline: float
) -> dict[str, Any]:
    """Return a redacted canonical trace for one internal timer wake-up."""

    return {
        "input_kind": "timer_tick",
        "at": deadline,
        "entity_id": None,
        "old_state": None,
        "new_state": None,
        "event_kind": "timer_tick",
        "old_level_pct": None,
        "new_level_pct": None,
        "origin": "controller",
        "origin_confidence": "explicit",
        "origin_evidence": ["Auto Motion Lights shadow timer callback"],
        "timer_name": timer_name,
        "generation": generation,
        "deadline": deadline,
    }


def _due_lateness(
    transition: ShadowTransition, reducer_at: float
) -> tuple[dict[str, Any], ...]:
    rows: list[dict[str, Any]] = []
    for effect in transition.effects:
        if effect.kind.value != "timer_consume" or effect.deadline is None:
            continue
        rows.append(
            {
                "timer_name": effect.timer_name,
                "deadline": effect.deadline,
                "observed_late_by": max(0.0, reducer_at - effect.deadline),
            }
        )
    return tuple(rows)


class LiveShadowRule:
    """Mutable live state and bounded observations for one immutable rule."""

    def __init__(
        self,
        rule: ShadowRule,
        initial_state: ShadowRuntimeState,
        *,
        history_limit: int = _HISTORY_LIMIT,
    ) -> None:
        self.rule = rule
        self.state = initial_state
        self._records: deque[ShadowTransitionRecord] = deque(maxlen=history_limit)
        self._history_limit = history_limit
        self._total_records = 0
        self._dropped_records = 0
        self._observers: set[Callable[[], None]] = set()
        self._stopped = False
        self.error_count = 0
        self.last_error: str | None = None

    @property
    def subentry_id(self) -> str:
        return self.rule.subentry_id

    @property
    def rule_id(self) -> str:
        return self.rule.rule_id

    @property
    def config(self) -> dict[str, object]:
        return self.rule.config

    @property
    def last_record(self) -> ShadowTransitionRecord | None:
        return self._records[-1] if self._records else None

    def add_observer(self, observer: Callable[[], None]) -> Callable[[], None]:
        """Subscribe a status entity to state changes."""

        if self._stopped:
            return lambda: None
        self._observers.add(observer)

        def remove() -> None:
            self._observers.discard(observer)

        return remove

    def reduce(
        self,
        reducer_input: ReducerInput,
        *,
        sequence: int,
        event_id: str,
        observed_at: str,
        input_payload: dict[str, Any] | None = None,
    ) -> ShadowTransitionRecord | None:
        """Reduce and retain one input without executing any proposed effect."""

        if self._stopped:
            return None
        transition = reduce_shadow_rule(self.config, self.state, reducer_input)
        if not transition.effects_suppressed or transition.commands_enabled:
            raise RuntimeError("shadow reducer crossed its effect-suppression boundary")
        self.state = transition.state
        record = ShadowTransitionRecord(
            sequence=sequence,
            event_id=event_id,
            observed_at=observed_at,
            reducer_at=self.state.now,
            rule_id=self.rule_id,
            rule_name=str(self.config[const.CONF_NAME]),
            event=(
                _event_payload(reducer_input)
                if isinstance(reducer_input, CanonicalStateEvent)
                else deepcopy(input_payload or {"input_kind": "clock_advance"})
            ),
            decisions=tuple(item.as_dict() for item in transition.decisions),
            effects=tuple(item.as_dict() for item in transition.effects),
            runtime_state=_compact_runtime_state(self.state),
            due_lateness=_due_lateness(transition, self.state.now),
        )
        if len(self._records) == self._history_limit:
            self._dropped_records += 1
        self._records.append(record)
        self._total_records += 1
        for observer in tuple(self._observers):
            try:
                observer()
            except Exception:
                continue
        return record

    def record_error(self, err: Exception) -> None:
        """Retain one isolated reducer failure and refresh status observers."""

        self.error_count += 1
        self.last_error = f"{type(err).__name__}: {err}"
        for observer in tuple(self._observers):
            try:
                observer()
            except Exception:
                continue

    def cold_reset(self, state: ShadowRuntimeState) -> None:
        """Replace live state after an explicit pilot arm and refresh observers."""

        if self._stopped:
            raise RuntimeError("Cannot reset a stopped shadow rule")
        self.state = state
        for observer in tuple(self._observers):
            try:
                observer()
            except Exception:
                continue

    def recent_records(self, limit: int) -> list[dict[str, Any]]:
        """Return newest retained records in chronological order."""

        if limit <= 0:
            return []
        return [item.as_dict() for item in list(self._records)[-limit:]]

    def summary_payload(self) -> dict[str, Any]:
        """Return a bounded rule status payload for sensors and HTTP."""

        return {
            "rule_id": self.rule_id,
            "rule_name": str(self.config[const.CONF_NAME]),
            "timer_mode": _TIMER_MODE,
            "autonomous_timers": True,
            "history_limit": self._history_limit,
            "total_records": self._total_records,
            "retained_records": len(self._records),
            "dropped_records": self._dropped_records,
            "runtime_state": _compact_runtime_state(self.state),
            "last_sequence": self.last_record.sequence if self.last_record else None,
            "last_event_id": self.last_record.event_id if self.last_record else None,
            "last_observed_at": (
                self.last_record.observed_at if self.last_record else None
            ),
            "error_count": self.error_count,
            "last_error": self.last_error,
            "safety": {
                "reducer_effects_suppressed": True,
                "reducer_commands_enabled": False,
            },
        }

    def stop(self) -> None:
        """Idempotently prevent any future live reduction."""

        if self._stopped:
            return
        self._stopped = True
        self._observers.clear()


class AutoMotionLightsRuntime:
    """Indexed listener, deadline scheduler, and per-rule shadow state owner."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        rules: dict[str, LiveShadowRule],
        *,
        clock: LiveShadowClock | None = None,
        wall_now: Callable[[], datetime] | None = None,
        store: Store[dict[str, Any]] | None = None,
        provenance_adapters: ProvenanceAdapterRegistry | None = None,
        pilot_ttl_seconds: float = _PILOT_TTL_SECONDS,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.rules = rules
        self.clock = clock or LiveShadowClock.from_hass(hass)
        self._wall_now = wall_now or (lambda: datetime.now(UTC))
        self._store = store
        self._provenance_adapters = provenance_adapters or ProvenanceAdapterRegistry()
        self._persistence_read_only = False
        self._restore_status: dict[str, Any] = {
            "outcome": "cold_no_store",
            "runtime_schema": _RUNTIME_SCHEMA,
            "saved_at": None,
            "backward_clock_detected": False,
            "rules": [],
            "dropped_rule_statuses": 0,
        }
        self._entity_index = self._build_entity_index()
        self._report_index = self._build_report_index()
        self._unsubscribe_state: Callable[[], None] | None = None
        self._unsubscribe_report: Callable[[], None] | None = None
        self._unsubscribe_triggers: list[Callable[[], None]] = []
        self._triggers_started = False
        self._next_sequence = 0
        self._next_event = 0
        self._next_direct_trigger = 0
        self._next_timer = 0
        self._next_timer_token = 0
        self._scheduled: dict[str, _ScheduledDeadline] = {}
        self._pilot_ttl_seconds = float(pilot_ttl_seconds)
        self._pilot_gate = TestControlGate(
            clock=self.clock.monotonic,
            ttl=self._pilot_ttl_seconds,
            expiry_callback=self._pilot_gate_expired,
        )
        self._pilot_worker = SerializedCommandWorker(
            self._pilot_gate,
            self._async_call_service,
            command_preflight=self._pilot_command_preflight,
        )
        self._pilot_expiry_cancel: Callable[[], None] | None = None
        self._pilot_arm_sequence: int | None = None
        self._pilot_armed_at: datetime | None = None
        self._pilot_expires_at: datetime | None = None
        self._pilot_command_count = 0
        self._pilot_last_command_at: datetime | None = None
        self._pilot_last_error: str | None = None
        self._pilot_last_error_at: datetime | None = None
        self._pilot_observers: set[Callable[[], None]] = set()
        self._stopped = False

    @classmethod
    def from_entry(
        cls,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        clock: LiveShadowClock | None = None,
        wall_now: Callable[[], datetime] | None = None,
        store: Store[dict[str, Any]] | None = None,
        provenance_adapters: ProvenanceAdapterRegistry | None = None,
        pilot_ttl_seconds: float = _PILOT_TTL_SECONDS,
    ) -> AutoMotionLightsRuntime:
        """Build cold per-rule state and seed current entity truth."""

        definitions: list[ShadowRule] = []
        for subentry in entry.subentries.values():
            if subentry.subentry_type == const.SUBENTRY_TYPE_RULE:
                definitions.append(shadow_rule_from_subentry(subentry))
        definitions.sort(key=lambda item: item.rule_id)
        rules: dict[str, LiveShadowRule] = {}
        for rule in definitions:
            entities = live_input_entities(rule.config)
            initial_state = ShadowRuntimeState(
                entity_states={
                    entity_id: _state_value(hass.states.get(entity_id))
                    for entity_id in entities
                }
            )
            rules[rule.rule_id] = LiveShadowRule(rule, initial_state)
        return cls(
            hass,
            entry.entry_id,
            rules,
            clock=clock,
            wall_now=wall_now,
            store=store,
            provenance_adapters=provenance_adapters,
            pilot_ttl_seconds=pilot_ttl_seconds,
        )

    @classmethod
    async def async_from_entry(
        cls,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        clock: LiveShadowClock | None = None,
        wall_now: Callable[[], datetime] | None = None,
        store: Store[dict[str, Any]] | None = None,
        provenance_adapters: ProvenanceAdapterRegistry | None = None,
        pilot_ttl_seconds: float = _PILOT_TTL_SECONDS,
    ) -> AutoMotionLightsRuntime:
        """Build a runtime, then restore its private atomic checkpoint."""

        runtime_store = store or Store(
            hass,
            _STORE_VERSION,
            f"{const.DOMAIN}.{entry.entry_id}.runtime",
            private=True,
            atomic_writes=True,
        )
        runtime = cls.from_entry(
            hass,
            entry,
            clock=clock,
            wall_now=wall_now,
            store=runtime_store,
            provenance_adapters=provenance_adapters,
            pilot_ttl_seconds=pilot_ttl_seconds,
        )
        try:
            stored = await runtime_store.async_load()
        except UnsupportedStorageVersionError as err:
            runtime._persistence_read_only = True
            runtime._restore_status["outcome"] = "cold_future_store_version_read_only"
            runtime._restore_status["error_type"] = type(err).__name__
            return runtime
        except Exception as err:
            runtime._persistence_read_only = True
            runtime._restore_status["outcome"] = "cold_load_error_read_only"
            runtime._restore_status["error_type"] = type(err).__name__
            return runtime
        runtime._reseed_entity_truth()
        runtime._restore(stored)
        return runtime

    def _pilot_snapshot(self, rule: LiveShadowRule) -> dict[str, object]:
        """Return the exact current rule snapshot accepted by the arm gate."""

        return {
            "rule_id": rule.rule_id,
            "revision": _config_revision(rule.config),
            "name": str(rule.config[const.CONF_NAME]),
            "config": rule.config,
        }

    def pilot_status(self) -> dict[str, object]:
        """Return bounded ephemeral pilot status without executable state."""

        status = self._pilot_gate.status()
        status.update(
            {
                "ttl_seconds": self._pilot_ttl_seconds,
                "armed_at": (
                    self._pilot_armed_at.isoformat()
                    if self._pilot_gate.armed and self._pilot_armed_at is not None
                    else None
                ),
                "expires_at": (
                    self._pilot_expires_at.isoformat()
                    if self._pilot_gate.armed and self._pilot_expires_at is not None
                    else None
                ),
                "command_count": self._pilot_command_count,
                "last_command_at": (
                    self._pilot_last_command_at.isoformat()
                    if self._pilot_last_command_at is not None
                    else None
                ),
                "last_error": self._pilot_last_error,
                "last_error_at": (
                    self._pilot_last_error_at.isoformat()
                    if self._pilot_last_error_at is not None
                    else None
                ),
                "pending_origin_expectations": (
                    self._pilot_worker.origin_tracker.pending_count
                ),
            }
        )
        return status

    def add_pilot_observer(self, observer: Callable[[], None]) -> Callable[[], None]:
        """Subscribe a status entity to command-pilot state changes."""

        if self._stopped:
            return lambda: None
        self._pilot_observers.add(observer)

        def remove() -> None:
            self._pilot_observers.discard(observer)

        return remove

    def _notify_pilot_observers(self) -> None:
        for observer in tuple(self._pilot_observers):
            try:
                observer()
            except Exception:
                continue

    def arm_pilot(
        self,
        rule_id: str,
        expected_revision: str,
        confirm_name: str,
        confirmed: bool,
    ) -> dict[str, object]:
        """Cold-reset and arm exactly one current rule for at most 15 minutes."""

        if self._stopped:
            raise ArmValidationError("The runtime is stopped")
        rule = self.rules.get(rule_id)
        if rule is None:
            raise ArmValidationError("Unknown pilot rule")
        snapshot = self._pilot_snapshot(rule)
        other_snapshots = [
            self._pilot_snapshot(other)
            for other in self.rules.values()
            if other.rule_id != rule_id
        ]
        lease = self._pilot_gate.arm(
            snapshot,
            rule_id=rule_id,
            revision=expected_revision,
            confirm_name=confirm_name,
            confirmed=confirmed,
            other_rule_snapshots=other_snapshots,
            entity_lookup=self.hass.states.get,
        )
        existing = self._scheduled.pop(rule_id, None)
        if existing is not None:
            existing.cancel()
        reducer_now = self.clock.now()
        rule.cold_reset(
            ShadowRuntimeState(
                now=reducer_now,
                entity_states={
                    entity_id: _state_value(self.hass.states.get(entity_id))
                    for entity_id in live_input_entities(rule.config)
                },
            )
        )
        self._pilot_arm_sequence = self._next_sequence
        armed_at = self._wall_now().astimezone(UTC)
        self._pilot_armed_at = armed_at
        self._pilot_expires_at = armed_at + timedelta(seconds=self._pilot_ttl_seconds)
        self._pilot_command_count = 0
        self._pilot_last_command_at = None
        self._pilot_last_error = None
        self._pilot_last_error_at = None

        @callback
        def expire_pilot(_scheduled_at: datetime) -> None:
            if not self._pilot_gate.is_current(lease):
                return
            self._pilot_expiry_cancel = None
            self._automatic_disarm_pilot("pilot_expired")

        try:
            self._pilot_expiry_cancel = async_call_later(
                self.hass, self._pilot_ttl_seconds, expire_pilot
            )
        except Exception as err:
            self._automatic_disarm_pilot("pilot_expiry_schedule_failed")
            self._record_pilot_error(err)
            raise ArmValidationError("Pilot expiry could not be scheduled") from err
        self._request_save()
        if not self._pilot_gate.is_current(lease):
            raise ArmValidationError("Pilot arm lease was invalidated during setup")
        self._notify_pilot_observers()
        return self.pilot_status()

    async def async_disarm_pilot(
        self, reason: str = "explicit_disarm"
    ) -> dict[str, object]:
        """Invalidate, then await queued and in-flight command quiescence."""

        self._cancel_pilot_expiry()
        self._pilot_arm_sequence = None
        self._pilot_armed_at = None
        self._pilot_expires_at = None
        self._pilot_worker.begin_quiesce(reason)
        self._notify_pilot_observers()
        await self._pilot_worker.wait_quiescent()
        return self.pilot_status()

    async def _async_call_service(self, *args: object, **kwargs: object) -> object:
        """Resolve the live service registry only when the worker issues a call."""

        return await self.hass.services.async_call(*args, **kwargs)

    def _pilot_command_preflight(self, command: CommandSpec) -> bool:
        """Recheck availability and skip an already-set non-force target."""

        rule = self.rules.get(command.rule_id)
        if rule is None:
            raise RuntimeError("Armed rule disappeared before command dispatch")
        current = self.hass.states.get(command.entity_id)
        if current is None or current.state in {"unknown", "unavailable"}:
            raise RuntimeError(
                f"Command target became unavailable: {command.entity_id}"
            )
        force_entities = rule.config.get(const.CONF_FORCE_ENTITIES, [])
        forced = (
            isinstance(force_entities, list) and command.entity_id in force_entities
        )
        return forced or not state_matches_target(current, command.expected_target)

    def _submit_pilot_operations(
        self, rule: LiveShadowRule, record: ShadowTransitionRecord | None
    ) -> None:
        """Queue only post-arm operation proposals from the selected rule."""

        lease = self._pilot_gate.lease
        if (
            record is None
            or lease is None
            or rule.rule_id != lease.rule_id
            or self._pilot_arm_sequence is None
            or record.sequence <= self._pilot_arm_sequence
        ):
            return
        snapshot = self._pilot_snapshot(rule)
        for effect in record.effects:
            if effect.get("kind") != "operation":
                continue
            try:
                commands = translate_operation_proposal(effect, snapshot, lease)
                future = self._pilot_worker.submit(lease, commands)
            except CommandCancelledError:
                return
            except Exception as err:
                self._record_pilot_error(err)
                self._automatic_disarm_pilot("pilot_proposal_rejected")
                return
            future.add_done_callback(self._pilot_batch_done)

    def _pilot_batch_done(self, future: asyncio.Future[tuple[object, ...]]) -> None:
        """Consume every worker result and retain only bounded pilot diagnostics."""

        try:
            results = future.result()
        except CommandCancelledError:
            return
        except Exception as err:
            self._record_pilot_error(err)
            self._automatic_disarm_pilot(
                self._pilot_gate.last_disarm_reason,
                gate_already_disarmed=True,
            )
            return
        if not results:
            return
        self._pilot_command_count = min(
            _PILOT_COUNT_LIMIT, self._pilot_command_count + len(results)
        )
        self._pilot_last_command_at = self._wall_now().astimezone(UTC)
        self._notify_pilot_observers()

    def _record_pilot_error(self, err: BaseException) -> None:
        text = f"{type(err).__name__}: {err}"
        self._pilot_last_error = text[:_PILOT_ERROR_LIMIT]
        self._pilot_last_error_at = self._wall_now().astimezone(UTC)
        self._notify_pilot_observers()

    def _cancel_pilot_expiry(self) -> None:
        cancel = self._pilot_expiry_cancel
        self._pilot_expiry_cancel = None
        if cancel is not None:
            try:
                cancel()
            except Exception:
                pass

    def _pilot_gate_expired(self, reason: str) -> None:
        """Finish a monotonic gate expiry even when its timer callback was delayed."""

        self._automatic_disarm_pilot(reason, gate_already_disarmed=True)

    def _automatic_disarm_pilot(
        self, reason: str, *, gate_already_disarmed: bool = False
    ) -> None:
        """Quiesce an automatic disarm and await idle in the background."""

        self._cancel_pilot_expiry()
        self._pilot_worker.begin_quiesce(
            reason, gate_already_disarmed=gate_already_disarmed
        )
        self._pilot_arm_sequence = None
        self._pilot_armed_at = None
        self._pilot_expires_at = None
        self._notify_pilot_observers()
        task = self.hass.async_create_task(
            self._pilot_worker.wait_quiescent(),
            f"auto_motion_lights pilot quiesce: {reason}",
        )
        task.add_done_callback(self._pilot_quiesce_done)

    def _pilot_quiesce_done(self, task: asyncio.Task[None]) -> None:
        try:
            task.result()
        except Exception as err:
            self._record_pilot_error(err)

    def _reseed_entity_truth(self) -> None:
        """Refresh tracked truth after storage I/O and immediately before restore."""

        for rule in self.rules.values():
            rule.state.entity_states = {
                entity_id: _state_value(self.hass.states.get(entity_id))
                for entity_id in live_input_entities(rule.config)
            }

    @property
    def restore_status(self) -> dict[str, Any]:
        """Return a bounded, isolated summary of checkpoint restoration."""

        return deepcopy(self._restore_status)

    def _set_rule_restore_statuses(self, rows: list[dict[str, Any]]) -> None:
        self._restore_status["rules"] = rows[:_RESTORE_STATUS_LIMIT]
        self._restore_status["dropped_rule_statuses"] = max(
            0, len(rows) - _RESTORE_STATUS_LIMIT
        )

    def _restore(self, stored: object) -> None:
        """Restore matching rules independently from one strict checkpoint."""

        if stored is None:
            self._restore_status["outcome"] = "cold_no_checkpoint"
            return
        if not isinstance(stored, Mapping):
            self._restore_status["outcome"] = "cold_malformed_checkpoint"
            return
        schema = stored.get("runtime_schema")
        if isinstance(schema, int) and not isinstance(schema, bool) and schema > 1:
            self._persistence_read_only = True
            self._restore_status.update(
                {
                    "outcome": "cold_future_schema_read_only",
                    "runtime_schema": schema,
                }
            )
            return
        if (
            isinstance(schema, bool)
            or not isinstance(schema, int)
            or schema != _RUNTIME_SCHEMA
        ):
            self._restore_status["outcome"] = "cold_malformed_checkpoint"
            return
        saved_at = _parse_utc(stored.get("saved_at"))
        raw_rules = stored.get("rules")
        if saved_at is None or not isinstance(raw_rules, list):
            self._restore_status["outcome"] = "cold_malformed_checkpoint"
            return
        now_wall = self._wall_now().astimezone(UTC)
        reducer_now = self.clock.now()
        backward = now_wall < saved_at - _BACKWARD_CLOCK_TOLERANCE
        self._restore_status.update(
            {
                "outcome": "restored",
                "runtime_schema": _RUNTIME_SCHEMA,
                "saved_at": saved_at.isoformat(),
                "backward_clock_detected": backward,
            }
        )
        candidates = [item for item in raw_rules[:1000] if isinstance(item, Mapping)]
        statuses: list[dict[str, Any]] = []
        for rule in sorted(self.rules.values(), key=lambda item: item.rule_id):
            matches = [
                item
                for item in candidates
                if item.get("rule_id") == rule.rule_id
                and item.get("subentry_id") == rule.subentry_id
            ]
            if len(matches) != 1:
                statuses.append(
                    {
                        "rule_id": rule.rule_id,
                        "status": "cold_identity_mismatch"
                        if matches
                        else "cold_not_found",
                        "restored_timers": 0,
                    }
                )
                continue
            raw = matches[0]
            if raw.get("config_revision") != _config_revision(rule.config):
                statuses.append(
                    {
                        "rule_id": rule.rule_id,
                        "status": "cold_revision_mismatch",
                        "restored_timers": 0,
                    }
                )
                continue
            result = self._restore_rule(rule, raw, now_wall, reducer_now, backward)
            statuses.append(result)
        self._set_rule_restore_statuses(statuses)

    def _restore_rule(
        self,
        rule: LiveShadowRule,
        raw: Mapping[str, object],
        now_wall: datetime,
        reducer_now: float,
        backward: bool,
    ) -> dict[str, Any]:
        """Restore one exact-match rule or leave that rule entirely cold."""

        booleans = (
            raw.get("logical_active"),
            raw.get("manual_off_latched"),
            raw.get("manual_level_override_latched"),
        )
        if not all(isinstance(value, bool) for value in booleans):
            return {
                "rule_id": rule.rule_id,
                "status": "cold_malformed_rule",
                "restored_timers": 0,
            }
        generations = self._restore_generations(raw.get("timer_generations"))
        if generations is None:
            return {
                "rule_id": rule.rule_id,
                "status": "cold_malformed_rule",
                "restored_timers": 0,
            }
        restored_timers: dict[str, ShadowTimer] = {}
        stay_start: float | None = None
        discard_reason: str | None = None
        if backward:
            discard_reason = "backward_clock"
        else:
            restored = self._restore_timers(raw.get("timers"), reducer_now, now_wall)
            if restored is None:
                return {
                    "rule_id": rule.rule_id,
                    "status": "cold_malformed_rule",
                    "restored_timers": 0,
                }
            restored_timers = restored
            stay_absolute = raw.get("motion_stay_started_at")
            if stay_absolute is not None:
                parsed_stay = _parse_utc(stay_absolute)
                if parsed_stay is None:
                    return {
                        "rule_id": rule.rule_id,
                        "status": "cold_malformed_rule",
                        "restored_timers": 0,
                    }
                if parsed_stay > now_wall:
                    discard_reason = "future_stay_start"
                    restored_timers.pop(TimerName.STAY_MOTION.value, None)
                else:
                    stay_start = reducer_now + (parsed_stay - now_wall).total_seconds()
            for name, timer in restored_timers.items():
                stored_generation = generations.get(name, 0)
                if stored_generation > timer.generation:
                    return {
                        "rule_id": rule.rule_id,
                        "status": "cold_malformed_rule",
                        "restored_timers": 0,
                    }
                generations[name] = timer.generation
        stay_entities = rule.config[const.CONF_ALL_MOTION_STAY_ENTITIES]
        stay_truth = bool(stay_entities) and all(
            rule.state.entity_states.get(entity_id) == "off"
            for entity_id in stay_entities
        )
        if not stay_truth:
            stay_start = None
            restored_timers.pop(TimerName.STAY_MOTION.value, None)
            raw_timers = raw.get("timers")
            if isinstance(raw_timers, list) and any(
                isinstance(item, Mapping)
                and item.get("name") == TimerName.STAY_MOTION.value
                for item in raw_timers
            ):
                discard_reason = discard_reason or "stay_motion_not_all_inactive"
        logical_active = bool(booleans[0])
        all_off_entities = rule.config[const.CONF_ALL_OFF_ENTITIES]
        all_off_reconciled = (
            bool(all_off_entities)
            and TimerName.ACTIVATION_DELAY.value not in restored_timers
            and all(
                rule.state.entity_states.get(entity_id) == "off"
                for entity_id in all_off_entities
            )
        )
        if all_off_reconciled:
            logical_active = False
            restored_timers.pop(TimerName.ELAPSED_OFF.value, None)
        rule.state.now = reducer_now
        rule.state.logical_active = logical_active
        rule.state.manual_off_latched = bool(booleans[1])
        rule.state.manual_level_override_latched = (
            bool(booleans[2]) and not all_off_reconciled
        )
        rule.state.timer_generations = generations
        rule.state.timers = restored_timers
        rule.state.motion_stay_started_at = stay_start
        rule.state.paused = False
        rule.state.activation_disabled = False
        rule.state.off_disabled = False
        return {
            "rule_id": rule.rule_id,
            "status": "restored_without_timers" if backward else "restored",
            "restored_timers": len(restored_timers),
            "timer_discard_reason": discard_reason,
            "logical_active_reconciled_off": bool(booleans[0]) and not logical_active,
        }

    @staticmethod
    def _restore_generations(value: object) -> dict[str, int] | None:
        if not isinstance(value, Mapping) or len(value) > len(TimerName):
            return None
        allowed = {item.value for item in TimerName}
        result: dict[str, int] = {}
        for name, generation in value.items():
            if (
                not isinstance(name, str)
                or name not in allowed
                or isinstance(generation, bool)
                or not isinstance(generation, int)
                or not 0 <= generation <= 1_000_000_000
            ):
                return None
            result[name] = generation
        return result

    @staticmethod
    def _restore_timers(
        value: object, reducer_now: float, now_wall: datetime
    ) -> dict[str, ShadowTimer] | None:
        if not isinstance(value, list) or len(value) > len(TimerName):
            return None
        result: dict[str, ShadowTimer] = {}
        for raw in value:
            if not isinstance(raw, Mapping) or set(raw) != {
                "name",
                "generation",
                "deadline",
                "source",
                "payload",
            }:
                return None
            try:
                name = TimerName(raw.get("name"))
            except (TypeError, ValueError):
                return None
            generation = raw.get("generation")
            deadline = _parse_utc(raw.get("deadline"))
            source = raw.get("source")
            payload = _strict_timer_payload(raw.get("payload"))
            if (
                name.value in result
                or isinstance(generation, bool)
                or not isinstance(generation, int)
                or not 1 <= generation <= 1_000_000_000
                or deadline is None
                or not isinstance(source, str)
                or source not in _KNOWN_TIMER_SOURCES
                or payload is None
                or not _timer_contract_valid(name, source, payload)
            ):
                return None
            relative_deadline = reducer_now + max(
                0.0, (deadline - now_wall).total_seconds()
            )
            result[name.value] = ShadowTimer(
                name, generation, relative_deadline, source, payload
            )
        return result

    def _storage_payload(self) -> dict[str, Any]:
        """Serialize only the allowlisted continuity state."""

        saved_at = self._wall_now().astimezone(UTC)
        reducer_now = self.clock.now()
        rows: list[dict[str, Any]] = []
        allowed_names = {item.value for item in TimerName}
        for rule in sorted(self.rules.values(), key=lambda item: item.rule_id):
            timers: list[dict[str, Any]] = []
            for timer in sorted(
                rule.state.timers.values(),
                key=lambda item: (item.deadline, item.name.value, item.generation),
            ):
                payload = _strict_timer_payload(timer.payload)
                if payload is None or not _timer_contract_valid(
                    timer.name, timer.source, payload
                ):
                    continue
                timers.append(
                    {
                        "name": timer.name.value,
                        "generation": timer.generation,
                        "deadline": (
                            saved_at + timedelta(seconds=timer.deadline - reducer_now)
                        ).isoformat(),
                        "source": timer.source,
                        "payload": payload,
                    }
                )
            stay_start = rule.state.motion_stay_started_at
            rows.append(
                {
                    "subentry_id": rule.subentry_id,
                    "rule_id": rule.rule_id,
                    "config_revision": _config_revision(rule.config),
                    "logical_active": rule.state.logical_active,
                    "manual_off_latched": rule.state.manual_off_latched,
                    "manual_level_override_latched": (
                        rule.state.manual_level_override_latched
                    ),
                    "timer_generations": {
                        name: generation
                        for name, generation in sorted(
                            rule.state.timer_generations.items()
                        )
                        if name in allowed_names
                        and isinstance(generation, int)
                        and not isinstance(generation, bool)
                    },
                    "motion_stay_started_at": (
                        saved_at + timedelta(seconds=stay_start - reducer_now)
                    ).isoformat()
                    if stay_start is not None
                    else None,
                    "timers": timers,
                }
            )
        return {
            "runtime_schema": _RUNTIME_SCHEMA,
            "saved_at": saved_at.isoformat(),
            "rules": rows,
        }

    def _request_save(self) -> None:
        """Coalesce a checkpoint after one successful live transition."""

        if self._store is None or self._persistence_read_only or self._stopped:
            return
        self._store.async_delay_save(self._storage_payload, delay=_SAVE_DELAY)

    async def async_flush(self) -> None:
        """Explicitly commit final state after a successful platform unload."""

        if self._store is None or self._persistence_read_only:
            return
        await self._store.async_save(self._storage_payload())

    @property
    def limitations(self) -> list[str]:
        return list(_LIMITATIONS)

    @property
    def tracked_entities(self) -> tuple[str, ...]:
        return tuple(self._entity_index)

    def _build_entity_index(self) -> dict[str, tuple[LiveShadowRule, ...]]:
        index: dict[str, list[LiveShadowRule]] = {}
        for rule in self.rules.values():
            for entity_id in live_input_entities(rule.config):
                index.setdefault(entity_id, []).append(rule)
        return {
            entity_id: tuple(sorted(owners, key=lambda item: item.rule_id))
            for entity_id, owners in sorted(index.items())
        }

    def _build_report_index(self) -> dict[str, tuple[LiveShadowRule, ...]]:
        report_entities: set[str] = set()
        for rule in self.rules.values():
            report_entities.update(live_report_entities(rule.config))
        index: dict[str, list[LiveShadowRule]] = {}
        for rule in self.rules.values():
            for entity_id in set(live_input_entities(rule.config)) & report_entities:
                index.setdefault(entity_id, []).append(rule)
        return {
            entity_id: tuple(sorted(owners, key=lambda item: item.rule_id))
            for entity_id, owners in sorted(index.items())
        }

    def start(self) -> None:
        """Register exactly one listener for the implemented entity union."""

        if self._stopped or self._unsubscribe_state is not None:
            return
        for rule in self.rules.values():
            try:
                self._reschedule_rule(rule)
            except Exception as err:
                rule.record_error(err)
        if not self._entity_index:
            self._unsubscribe_state = lambda: None
            return
        self._unsubscribe_state = async_track_state_change_event(
            self.hass,
            list(self._entity_index),
            self._handle_state_changed,
        )
        if self._report_index:
            self._unsubscribe_report = async_track_state_report_event(
                self.hass,
                list(self._report_index),
                self._handle_state_reported,
            )

    async def async_start(self) -> None:
        """Start state listeners and the constrained direct-trigger subset."""

        self.start()
        if self._stopped or self._triggers_started:
            return
        self._triggers_started = True
        for rule in self.rules.values():
            for operation, field in (
                (Operation.ACTIVATE, const.CONF_ACTIVATION_TRIGGERS),
                (Operation.TURN_OFF, const.CONF_TURN_OFF_TRIGGERS),
            ):
                configured = rule.config.get(field, [])
                if not isinstance(configured, list):
                    continue
                seen: set[str] = set()
                for slot, raw_trigger in enumerate(configured):
                    try:
                        canonical = validate_direct_trigger_config(raw_trigger)
                    except DirectTriggerConfigError:
                        canonical = raw_trigger
                    else:
                        identity = json.dumps(
                            canonical, sort_keys=True, separators=(",", ":")
                        )
                        if identity in seen:
                            continue
                        seen.add(identity)
                    await self._async_attach_direct_trigger(
                        rule, operation, slot, canonical
                    )

    async def _async_attach_direct_trigger(
        self,
        rule: LiveShadowRule,
        operation: Operation,
        slot: int,
        raw_trigger: object,
    ) -> None:
        """Validate and attach one event/device trigger without an action surface."""

        try:
            trigger = validate_direct_trigger_config(raw_trigger)
            validated = await trigger_helper.async_validate_trigger_config(
                self.hass, [trigger]
            )
            if (
                len(validated) != 1
                or not isinstance(validated[0], Mapping)
                or validated[0].get("platform") != trigger["platform"]
            ):
                raise DirectTriggerConfigError("trigger validation returned no result")
        except Exception:
            rule.record_error(
                DirectTriggerConfigError(
                    f"{operation.value} direct trigger slot {slot} rejected"
                )
            )
            return

        trigger_platform = str(trigger["platform"])

        async def matched(_variables: dict[str, Any], _context: object = None) -> None:
            self._handle_direct_trigger(rule.rule_id, operation, trigger_platform, slot)

        def log_trigger(level: int, _message: str, *args: object) -> None:
            if level >= logging.ERROR:
                rule.record_error(
                    RuntimeError(
                        f"{operation.value} direct trigger slot {slot} attach failed"
                    )
                )

        try:
            remove = await trigger_helper.async_initialize_triggers(
                self.hass,
                validated,
                matched,
                const.DOMAIN,
                f"{rule.rule_id} {operation.value} direct trigger {slot}",
                log_trigger,
            )
        except Exception:
            rule.record_error(
                RuntimeError(
                    f"{operation.value} direct trigger slot {slot} attach failed"
                )
            )
            return
        if remove is None:
            return
        if self._stopped:
            remove()
            return
        self._unsubscribe_triggers.append(remove)

    @callback
    def _handle_direct_trigger(
        self,
        rule_id: str,
        operation: Operation,
        trigger_platform: str,
        trigger_slot: int,
    ) -> None:
        """Reduce one matched trigger without retaining variables or context."""

        if self._stopped or (rule := self.rules.get(rule_id)) is None:
            return
        reducer_at = self.clock.now()
        self._next_sequence += 1
        self._next_direct_trigger += 1
        try:
            record = rule.reduce(
                CanonicalDirectTrigger(
                    at=reducer_at,
                    operation=operation,
                    trigger_platform=trigger_platform,
                    trigger_slot=trigger_slot,
                ),
                sequence=self._next_sequence,
                event_id=(
                    f"{self.entry_id}:direct-trigger:{self._next_direct_trigger}"
                ),
                observed_at=self._wall_now().astimezone(UTC).isoformat(),
                input_payload={
                    "input_kind": "direct_trigger",
                    "entity_id": None,
                    "event_kind": "direct_trigger",
                    "trigger_role": operation.value,
                    "trigger_platform": trigger_platform,
                    "trigger_slot": trigger_slot,
                    "origin": None,
                    "origin_confidence": None,
                    "state_provenance_established": False,
                },
            )
            self._submit_pilot_operations(rule, record)
            self._reschedule_rule(rule)
            self._request_save()
        except Exception as err:
            rule.record_error(err)

    @callback
    def _handle_state_changed(self, event: Event) -> None:
        """Synchronously dispatch one canonical event to interested rules."""

        if self._stopped:
            return
        entity_id = event.data.get("entity_id")
        if not isinstance(entity_id, str):
            return
        owners = self._entity_index.get(entity_id, ())
        if not owners:
            return
        self._dispatch_state_event(event, owners)

    @callback
    def _handle_state_reported(self, event: Event) -> None:
        """Dispatch only selected unchanged-report inputs."""

        if self._stopped:
            return
        entity_id = event.data.get("entity_id")
        if not isinstance(entity_id, str):
            return
        owners = self._report_index.get(entity_id, ())
        if not owners:
            return
        self._dispatch_state_event(event, owners)

    def _dispatch_state_event(
        self, event: Event, owners: tuple[LiveShadowRule, ...]
    ) -> None:
        """Canonicalize and reduce one changed or repeated state report."""

        reducer_at = self.clock.now()
        # A platform adapter's exact physical proof wins. Exact controller
        # contexts do not satisfy a physical adapter, so this ordering cannot
        # relabel our own command.
        origin_override = self._physical_adapter_origin(event)
        if origin_override is None:
            origin_override = self._controller_command_origin(event)
        canonical = canonical_event_from_ha(
            event,
            at=reducer_at,
            origin_override=origin_override,
        )
        if canonical is None:
            return
        self._next_event += 1
        event_id = f"{self.entry_id}:event:{self._next_event}"
        observed_at = self._wall_now().astimezone(UTC).isoformat()
        for rule in owners:
            self._next_sequence += 1
            try:
                record = rule.reduce(
                    canonical,
                    sequence=self._next_sequence,
                    event_id=event_id,
                    observed_at=observed_at,
                )
                self._submit_pilot_operations(rule, record)
                self._reschedule_rule(rule)
                self._request_save()
            except Exception as err:
                rule.record_error(err)

    def _controller_command_origin(self, event: Event) -> EventOrigin | None:
        """Recognize one worker report before consulting physical adapters."""

        if event.event_type not in {"state_changed", "state_reported"}:
            return None
        entity_id = event.data.get("entity_id")
        state = event.data.get("new_state")
        if not isinstance(entity_id, str) or not isinstance(state, State):
            return None
        return self._pilot_worker.origin_tracker.controller_origin(
            entity_id,
            context=event.context,
            state=state,
        )

    def _physical_adapter_origin(self, event: Event) -> EventOrigin | None:
        """Resolve an exact entity owner and validate a current-event proof."""

        if event.event_type != "state_changed":
            return None
        entity_id = event.data.get("entity_id")
        if not isinstance(entity_id, str):
            return None
        try:
            registry_entry = er.async_get(self.hass).async_get(entity_id)
        except Exception:
            return None
        if registry_entry is None:
            return None
        return self._provenance_adapters.physical_origin(
            platform=registry_entry.platform,
            config_entry_id=registry_entry.config_entry_id,
            entity_id=entity_id,
            event=event,
        )

    def _reschedule_rule(self, rule: LiveShadowRule) -> None:
        """Keep exactly one generation-guarded wake-up for one rule."""

        existing = self._scheduled.get(rule.rule_id)
        timers = sorted(
            rule.state.timers.values(),
            key=lambda item: (item.deadline, item.name.value, item.generation),
        )
        if not timers:
            if existing is not None:
                self._scheduled.pop(rule.rule_id, None)
                existing.cancel()
            return
        timer = timers[0]
        identity = (timer.name.value, timer.generation, timer.deadline)
        if existing is not None and existing.identity == identity:
            return
        if existing is not None:
            self._scheduled.pop(rule.rule_id, None)
            existing.cancel()
        self._next_timer_token += 1
        scheduled = _ScheduledDeadline(
            timer_name=timer.name.value,
            generation=timer.generation,
            deadline=timer.deadline,
            token=self._next_timer_token,
            cancel=lambda: None,
        )
        self._scheduled[rule.rule_id] = scheduled
        delay = max(0.0, timer.deadline - self.clock.now())

        @callback
        def deadline_callback(_scheduled_at: datetime) -> None:
            self._handle_timer_deadline(rule.rule_id, scheduled)

        try:
            scheduled.cancel = async_call_later(self.hass, delay, deadline_callback)
        except Exception:
            if self._scheduled.get(rule.rule_id) is scheduled:
                self._scheduled.pop(rule.rule_id, None)
            raise

    @callback
    def _handle_timer_deadline(
        self, rule_id: str, scheduled: _ScheduledDeadline
    ) -> None:
        """Advance one rule after validating a captured timer generation."""

        if self._stopped or self._scheduled.get(rule_id) is not scheduled:
            return
        rule = self.rules.get(rule_id)
        if rule is None:
            return
        timer = rule.state.timers.get(scheduled.timer_name)
        if (
            timer is None
            or (
                timer.name.value,
                timer.generation,
                timer.deadline,
            )
            != scheduled.identity
        ):
            return
        self._scheduled.pop(rule_id, None)
        self.clock.last = max(self.clock.last, scheduled.deadline)
        self._next_sequence += 1
        self._next_timer += 1
        try:
            record = rule.reduce(
                AdvanceClock(max(self.clock.now(), scheduled.deadline)),
                sequence=self._next_sequence,
                event_id=f"{self.entry_id}:timer:{self._next_timer}",
                observed_at=self._wall_now().astimezone(UTC).isoformat(),
                input_payload=_timer_payload(
                    timer_name=scheduled.timer_name,
                    generation=scheduled.generation,
                    deadline=scheduled.deadline,
                ),
            )
            self._submit_pilot_operations(rule, record)
            self._reschedule_rule(rule)
            self._request_save()
        except Exception as err:
            rule.record_error(err)

    def recent_records(
        self, limit: int, rule_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return bounded records for one rule or the whole runtime."""

        if limit <= 0:
            return []
        bounded = min(limit, _HISTORY_LIMIT)
        if rule_id is not None:
            rule = self.rules.get(rule_id)
            return rule.recent_records(bounded) if rule is not None else []
        records = [
            record
            for rule in self.rules.values()
            for record in rule.recent_records(_HISTORY_LIMIT)
        ]
        records.sort(key=lambda item: int(item["sequence"]))
        return records[-bounded:]

    def summary_payload(self, rule_id: str | None = None) -> dict[str, Any]:
        """Return live runtime status and explicit safety limitations."""

        selected = (
            [self.rules[rule_id]]
            if rule_id is not None and rule_id in self.rules
            else []
            if rule_id is not None
            else list(self.rules.values())
        )
        pilot_control = self.pilot_status()
        pilot_armed = bool(pilot_control.get("armed"))
        return {
            "timer_mode": _TIMER_MODE,
            "autonomous_timers": True,
            "history_limit_per_rule": _HISTORY_LIMIT,
            "tracked_entities": list(self.tracked_entities),
            "rules": [rule.summary_payload() for rule in selected],
            "restore_status": self.restore_status,
            "limitations": self.limitations,
            "pilot_control": pilot_control,
            "safety": {
                "reducer_effects_suppressed": True,
                "commands_enabled": pilot_armed,
                "command_pilot_armed": pilot_armed,
            },
        }

    def stop(self) -> None:
        """Synchronously disarm, unsubscribe, and freeze every rule runtime."""

        if self._stopped:
            return
        self._cancel_pilot_expiry()
        self._pilot_worker.begin_quiesce("runtime_stop")
        self._pilot_arm_sequence = None
        self._pilot_armed_at = None
        self._pilot_expires_at = None
        self._notify_pilot_observers()
        self._stopped = True
        if self._unsubscribe_state is not None:
            try:
                self._unsubscribe_state()
            except Exception:
                pass
            self._unsubscribe_state = None
        if self._unsubscribe_report is not None:
            try:
                self._unsubscribe_report()
            except Exception:
                pass
            self._unsubscribe_report = None
        for remove in self._unsubscribe_triggers:
            try:
                remove()
            except Exception:
                continue
        self._unsubscribe_triggers.clear()
        for scheduled in tuple(self._scheduled.values()):
            scheduled.cancel()
        self._scheduled.clear()
        for rule in self.rules.values():
            rule.stop()
        self._pilot_observers.clear()

    async def async_stop(self) -> None:
        """Stop immediately, then wait until command execution is fully quiescent."""

        self.stop()
        await self._pilot_worker.async_close()


@dataclass(slots=True)
class _ScheduledDeadline:
    """One cancellable HA wake-up owned by exactly one rule."""

    timer_name: str
    generation: int
    deadline: float
    token: int
    cancel: Callable[[], None]

    @property
    def identity(self) -> tuple[str, int, float]:
        return (self.timer_name, self.generation, self.deadline)


def shadow_rule_from_subentry(subentry: ConfigSubentry) -> ShadowRule:
    """Read and normalize one rule subentry."""

    rule_id = str(
        subentry.unique_id
        or subentry.data.get(const.CONF_RULE_ID)
        or subentry.subentry_id
    )
    config = normalize_rule(subentry.data)
    config[const.CONF_RULE_ID] = rule_id
    return ShadowRule(subentry.subentry_id, rule_id, config)


def find_rule(entry: ConfigEntry, rule_id: str) -> ShadowRule | None:
    """Find one normalized rule without requiring the runtime to be loaded."""

    for subentry in entry.subentries.values():
        if subentry.subentry_type != const.SUBENTRY_TYPE_RULE:
            continue
        rule = shadow_rule_from_subentry(subentry)
        if rule.rule_id == rule_id:
            return rule
    return None

"""Event-driven Room Lighting controller."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from time import monotonic
from typing import Any

from homeassistant.components.cover import CoverEntityFeature
from homeassistant.components.fan import FanEntityFeature
from homeassistant.components.light import ColorMode, LightEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import condition as condition_helper
from homeassistant.helpers import trigger as trigger_helper
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_sunrise,
    async_track_sunset,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BRIGHTNESS_PCT_ENTITY,
    CONF_COLOR_TEMP_KELVIN_ENTITY,
    CONF_PERIOD_START_EVENT,
    CONF_PERIOD_START_OFFSET,
    DOMAIN,
    PROFILE_MODE_INACTIVE,
    PROFILE_TRANSITION_SOURCE,
    ROOM_STORAGE_KEY_PREFIX,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
)
from .model import (
    RuntimeFlags,
    capture_target,
    default_off_target,
    domain_of,
    is_on_state,
    normalize_config,
    resolve_profile,
    settings_for_entity,
    states_match_target,
    target_for_entity,
)

_LOGGER = logging.getLogger(__name__)

CancelCallback = Callable[[], None]
AsyncAction = Callable[[], Coroutine[Any, Any, None]]

_COMMAND_TRACKER_DATA_KEY = "command_origin_tracker"
_COMMAND_CONTEXT_TTL_SECONDS = 90.0
_RECOGNIZED_STATE_TTL_SECONDS = 90.0


@dataclass(slots=True)
class _CommandExpectation:
    """Latest contextless report expected for one commanded entity."""

    owner: int
    sequence: int
    target: dict[str, Any]
    start_target: dict[str, Any] | None
    expires_at: float
    transition_deadline: float | None


@dataclass(slots=True)
class _CommandContextRecord:
    """Entity-scoped command context bound to one command generation."""

    sequence: int
    expires_at: float


class _SharedCommandOriginTracker:
    """Recognize Room Lighting reports across every controller in one HA core."""

    def __init__(self) -> None:
        self._sequence = 0
        self._latest_by_entity: dict[str, int] = {}
        self._expectations: dict[str, _CommandExpectation] = {}
        self._contexts: dict[tuple[str, str], _CommandContextRecord] = {}
        self._recognized_states: dict[int, tuple[State, float]] = {}

    def expect(
        self,
        *,
        owner: int,
        entity_id: str,
        target: Mapping[str, Any],
        start_target: Mapping[str, Any] | None,
        context: Context,
        transition_seconds: float,
        target_matchable: bool,
    ) -> int:
        """Register one command, superseding every older command for the entity."""
        now = monotonic()
        self._cleanup(now)
        self._sequence += 1
        sequence = self._sequence
        self._latest_by_entity[entity_id] = sequence
        lifetime = max(
            _COMMAND_CONTEXT_TTL_SECONDS,
            max(0.0, transition_seconds) + 10.0,
        )
        self._contexts[(entity_id, context.id)] = _CommandContextRecord(
            sequence=sequence,
            expires_at=now + lifetime,
        )
        self._expectations.pop(entity_id, None)
        if target_matchable:
            self._expectations[entity_id] = _CommandExpectation(
                owner=owner,
                sequence=sequence,
                target=dict(target),
                start_target=(dict(start_target) if start_target is not None else None),
                expires_at=now + lifetime,
                transition_deadline=(
                    now + transition_seconds if transition_seconds > 0 else None
                ),
            )
        return sequence

    def discard(self, *, owner: int, entity_id: str, sequence: int) -> None:
        """Discard one failed command without disturbing a newer generation."""
        expectation = self._expectations.get(entity_id)
        if (
            expectation is not None
            and expectation.owner == owner
            and expectation.sequence == sequence
        ):
            self._expectations.pop(entity_id, None)
        for key, record in tuple(self._contexts.items()):
            if key[0] == entity_id and record.sequence == sequence:
                self._contexts.pop(key, None)
        if self._latest_by_entity.get(entity_id) == sequence:
            self._latest_by_entity.pop(entity_id, None)

    def remove_owner(self, owner: int) -> None:
        """Remove only unmatched fallback expectations owned by one controller."""
        for entity_id, expectation in tuple(self._expectations.items()):
            if expectation.owner == owner:
                self._expectations.pop(entity_id, None)

    def is_internal(self, state: State) -> bool:
        """Return whether this exact report came from a known room command."""
        now = monotonic()
        self._cleanup(now)
        cached = self._recognized_states.get(id(state))
        if cached is not None and cached[0] is state:
            return True

        entity_id = state.entity_id
        latest = self._latest_by_entity.get(entity_id)
        context_ids = {state.context.id, state.context.parent_id}
        for context_id in context_ids - {None}:
            record = self._contexts.get((entity_id, context_id))
            if record is not None:
                # Exact, unexpired provenance remains authoritative even when
                # another room has since issued a newer command for the same
                # entity.  Latest-wins applies only to contextless fallbacks.
                self._consume_if_settled(entity_id, record.sequence, state)
                self._cache_recognized(state, now)
                return True

        expectation = self._expectations.get(entity_id)
        if expectation is None or expectation.sequence != latest:
            return False
        if states_match_target(state, expectation.target):
            self._expectations.pop(entity_id, None)
            self._cache_recognized(state, now)
            return True
        if self._matches_native_fade(state, expectation, now):
            self._cache_recognized(state, now)
            return True
        return False

    def _consume_if_settled(
        self, entity_id: str, sequence: int | None, state: State
    ) -> None:
        """Consume the contextless fallback once the latest target is reported."""
        expectation = self._expectations.get(entity_id)
        if (
            expectation is not None
            and expectation.sequence == sequence
            and states_match_target(state, expectation.target)
        ):
            self._expectations.pop(entity_id, None)

    def _cache_recognized(self, state: State, now: float) -> None:
        """Share one recognition verdict among every listener of the same State."""
        self._recognized_states[id(state)] = (
            state,
            now + _RECOGNIZED_STATE_TTL_SECONDS,
        )

    @staticmethod
    def _matches_native_fade(
        state: State, expectation: _CommandExpectation, now: float
    ) -> bool:
        """Recognize conservative numeric reports along a native light fade path."""
        if (
            expectation.transition_deadline is None
            or now > expectation.transition_deadline
            or expectation.start_target is None
            or domain_of(state.entity_id) != "light"
            or state.state in {"unknown", "unavailable"}
        ):
            return False

        start = dict(expectation.start_target)
        end = dict(expectation.target)
        current = capture_target(state)
        if end.get("state", "on") == "off":
            start_brightness = _finite_tracker_number(start.get("brightness_pct"))
            if start.get("state") != "on" or start_brightness is None:
                return False
            end = {"state": "on", "brightness_pct": 0.0}
        elif end.get("state", "on") == "on":
            if start.get("state") == "off" and "brightness_pct" in end:
                start = {**start, "state": "on", "brightness_pct": 0.0}
            elif start.get("state") != "on":
                return False
        else:
            return False
        if current.get("state") != "on":
            return False

        scalar_tolerances = {
            "brightness_pct": 2.0,
            "color_temp_kelvin": 25.0,
            "percentage": 1.0,
        }
        sequence_tolerances = {
            "rgb_color": 4.0,
            "hs_color": 4.0,
            "xy_color": 0.01,
        }
        compared = False
        for key, tolerance in scalar_tolerances.items():
            if key not in end:
                continue
            compared = True
            if not _tracker_value_between(
                current.get(key), start.get(key), end.get(key), tolerance
            ):
                return False
        for key, tolerance in sequence_tolerances.items():
            if key not in end:
                continue
            compared = True
            current_value = current.get(key)
            start_value = start.get(key)
            end_value = end.get(key)
            if not (
                isinstance(current_value, (list, tuple))
                and isinstance(start_value, (list, tuple))
                and isinstance(end_value, (list, tuple))
                and len(current_value) == len(start_value) == len(end_value)
                and all(
                    _tracker_value_between(actual, first, last, tolerance)
                    for actual, first, last in zip(
                        current_value, start_value, end_value, strict=True
                    )
                )
            ):
                return False
        if "effect" in end and current.get("effect") != end["effect"]:
            return False
        return compared

    def _cleanup(self, now: float) -> None:
        """Bound retained command, context, and shared-event records."""
        for entity_id, expectation in tuple(self._expectations.items()):
            if expectation.expires_at <= now:
                self._expectations.pop(entity_id, None)
        for key, record in tuple(self._contexts.items()):
            if record.expires_at <= now:
                self._contexts.pop(key, None)
        for key, (_state, expiry) in tuple(self._recognized_states.items()):
            if expiry <= now:
                self._recognized_states.pop(key, None)
        active_sequences = {record.sequence for record in self._contexts.values()}
        active_sequences.update(
            expectation.sequence for expectation in self._expectations.values()
        )
        for entity_id, sequence in tuple(self._latest_by_entity.items()):
            if sequence not in active_sequences:
                self._latest_by_entity.pop(entity_id, None)


def _finite_tracker_number(value: Any) -> float | None:
    """Return a finite tracker value without accepting booleans."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def _tracker_value_between(value: Any, start: Any, end: Any, tolerance: float) -> bool:
    """Return whether a numeric report remains on a bounded fade path."""
    number = _finite_tracker_number(value)
    first = _finite_tracker_number(start)
    last = _finite_tracker_number(end)
    return (
        number is not None
        and first is not None
        and last is not None
        and min(first, last) - tolerance <= number <= max(first, last) + tolerance
    )


@dataclass(slots=True)
class RoomLightingRuntime:
    """Runtime data stored on a config entry."""

    controller: RoomLightingController


class RoomLightingController:
    """Coordinate one independently configured Room Lights instance."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        raw_config: Mapping[str, Any],
        *,
        room_id: str | None = None,
        command_tracker: _SharedCommandOriginTracker | None = None,
        command_coordinator: Any = None,
        config_updated: Callable[[Mapping[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        """Initialize the controller without subscribing or doing I/O."""
        self.hass = hass
        self.entry = entry
        self.room_id = room_id or entry.entry_id
        self.config = normalize_config(raw_config)
        self._config_updated = config_updated
        self._command_coordinator = command_coordinator
        self.flags = RuntimeFlags()

        self._lock = asyncio.Lock()
        self._listeners: set[Callable[[], None]] = set()
        self._unsubscribers: list[CancelCallback] = []
        self._timers: dict[str, CancelCallback] = {}
        self._deadlines: dict[str, datetime] = {}
        self._timer_sources: dict[str, str] = {}
        self._timer_payloads: dict[str, dict[str, Any]] = {}
        self._timer_generations: dict[str, int] = {}
        self._running_timer_actions: set[tuple[str, int]] = set()
        self._timer_execution: ContextVar[tuple[str, int] | None] = ContextVar(
            f"{DOMAIN}_{self.room_id}_timer_execution", default=None
        )
        self._transition_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._transition_state: dict[str, Any] | None = None
        self._device_errors: dict[str, str] = {}
        self._device_probes: dict[str, dict[str, Any]] = {}
        self._dynamic_target_status: dict[str, dict[str, Any]] = {}
        self._last_group_transport: dict[str, Any] = {
            "operation": None,
            "path": "not_run",
            "reason": "No command operation has run since startup",
            "member_count": 0,
            "group_member_count": 0,
            "individual_member_count": 0,
            "membership_basis": None,
        }
        self._last_group_origin_targets: dict[str, dict[str, Any]] = {}
        self._activation_checker: Any = None
        self._off_checker: Any = None
        domain_data = hass.data.setdefault(DOMAIN, {})
        tracker = command_tracker or domain_data.get(_COMMAND_TRACKER_DATA_KEY)
        if not isinstance(tracker, _SharedCommandOriginTracker):
            tracker = _SharedCommandOriginTracker()
        domain_data[_COMMAND_TRACKER_DATA_KEY] = tracker
        self._command_tracker = tracker
        self._command_owner = id(self)
        self._prior_snapshot: dict[str, dict[str, Any]] = {}
        self._preexisting_on: set[str] = set()
        self._stay_started_at: dict[str, datetime] = {}
        self._started = False
        self._stopping = False

        self._store: Store[dict[str, Any]] = Store(
            hass,
            STORAGE_VERSION,
            (
                f"{ROOM_STORAGE_KEY_PREFIX}.{self.room_id}"
                if room_id is not None
                else f"{STORAGE_KEY_PREFIX}.{entry.entry_id}"
            ),
        )

    @property
    def name(self) -> str:
        """Return the configured room name."""
        return self.config["name"]

    @property
    def active_profile(self) -> str:
        """Return the currently selected profile key."""
        return self.flags.active_profile

    @property
    def activator_effects(self) -> list[str]:
        """Return effects explicitly reported by compatible Act-enabled lights."""
        effects: set[str] = set()
        for entity_id in self.config["controlled_entities"]:
            if (
                domain_of(entity_id) != "light"
                or not self._settings_for(entity_id).get("activate", True)
                or not self._light_supports_attribute(entity_id, "effect")
            ):
                continue
            state = self.hass.states.get(entity_id)
            effect_list = state.attributes.get("effect_list") if state else None
            if isinstance(effect_list, (list, tuple, set)):
                effects.update(
                    str(effect)
                    for effect in effect_list
                    if isinstance(effect, str) and effect
                )
        return sorted(effects)

    def _settings_for(
        self, entity_id: str, profile_key: str | None = None
    ) -> dict[str, Any]:
        """Resolve one profile's device-control row, defaulting to the active one."""
        return settings_for_entity(
            self.config, profile_key or self.active_profile, entity_id
        )

    def _profile_has_activation_devices(self, profile_key: str | None = None) -> bool:
        """Return whether a profile has at least one participating Act row."""
        selected = profile_key or self.active_profile
        return any(
            settings_for_entity(self.config, selected, entity_id).get("activate", True)
            for entity_id in self.config["controlled_entities"]
        )

    def _config_signature(self) -> str:
        """Bind resumable command streams to the exact normalized configuration."""
        encoded = json.dumps(
            self.config,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _valid_dynamic_number(
        value: Any, minimum: float, maximum: float
    ) -> float | None:
        """Return a finite in-range numeric value, excluding booleans."""
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not isfinite(number) or not minimum <= number <= maximum:
            return None
        return number

    @classmethod
    def _valid_numeric_sequence(
        cls,
        value: Any,
        *,
        length: int,
        minimum: float,
        maximum: float,
    ) -> list[float] | None:
        """Return a fixed-length finite numeric sequence within bounds."""
        if not isinstance(value, (list, tuple)) or len(value) != length:
            return None
        numbers = [cls._valid_dynamic_number(part, minimum, maximum) for part in value]
        if any(number is None for number in numbers):
            return None
        return [number for number in numbers if number is not None]

    def _record_invalid_target(self, entity_id: str, detail: str) -> None:
        """Expose an invalid target and fail closed without moving the device."""
        message = f"Invalid target: {detail}"
        self._device_errors[entity_id] = message
        _LOGGER.warning("Ignoring %s for %s in %s", message, entity_id, self.name)
        self._notify_and_save()

    def _resolve_dynamic_target(
        self, entity_id: str, raw_target: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Resolve numeric Activation-target entities with fixed fallbacks."""
        target = dict(raw_target)
        diagnostics: dict[str, Any] = {}
        specifications = (
            (
                CONF_BRIGHTNESS_PCT_ENTITY,
                "brightness_pct",
                0.0,
                100.0,
                False,
            ),
            (
                CONF_COLOR_TEMP_KELVIN_ENTITY,
                "color_temp_kelvin",
                1000.0,
                12000.0,
                True,
            ),
        )
        for reference_key, attribute, minimum, maximum, integer_value in specifications:
            reference = target.pop(reference_key, None)
            if not isinstance(reference, str) or not (reference := reference.strip()):
                continue

            fallback = self._valid_dynamic_number(
                target.get(attribute), minimum, maximum
            )
            if fallback is None:
                target.pop(attribute, None)
            else:
                target[attribute] = round(fallback) if integer_value else fallback

            source_state = self.hass.states.get(reference)
            failure_status: str | None = None
            detail: str
            if source_state is None:
                failure_status = "missing"
                detail = "Referenced entity does not exist"
            elif source_state.state in {"unknown", "unavailable"}:
                failure_status = source_state.state
                detail = f"Referenced entity is {source_state.state}"
            else:
                resolved = self._valid_dynamic_number(
                    source_state.state, minimum, maximum
                )
                if resolved is None:
                    try:
                        parsed = float(source_state.state)
                    except (TypeError, ValueError):
                        failure_status = "non_numeric"
                        detail = "Referenced entity state is not numeric"
                    else:
                        failure_status = (
                            "non_numeric" if not isfinite(parsed) else "out_of_range"
                        )
                        detail = (
                            "Referenced entity state is not finite"
                            if failure_status == "non_numeric"
                            else (
                                "Referenced value must be between "
                                f"{minimum:g} and {maximum:g}"
                            )
                        )
                else:
                    value: float | int = round(resolved) if integer_value else resolved
                    target[attribute] = value
                    diagnostics[attribute] = {
                        "source_entity": reference,
                        "source": "entity",
                        "status": "resolved",
                        "value": value,
                        "detail": "Current entity state supplied the Activation target",
                    }
                    continue

            if fallback is None:
                source = "omitted"
                value = None
                detail = f"{detail}; no valid fixed fallback is configured"
            else:
                source = "fixed_fallback"
                value = round(fallback) if integer_value else fallback
                detail = f"{detail}; using the fixed fallback"
            diagnostics[attribute] = {
                "source_entity": reference,
                "source": source,
                "status": failure_status,
                "value": value,
                "detail": detail,
            }

        if diagnostics:
            self._dynamic_target_status[entity_id] = diagnostics
        else:
            self._dynamic_target_status.pop(entity_id, None)
        return target

    def _activation_target_for_entity(
        self, profile_key: str, entity_id: str
    ) -> dict[str, Any]:
        """Resolve one profile target, including live numeric references."""
        return self._resolve_dynamic_target(
            entity_id,
            target_for_entity(
                self.config,
                profile_key,
                entity_id,
                turning_off=False,
            ),
        )

    def _dynamic_target_entities(self) -> set[str]:
        """Return every numeric entity referenced by a base or profile target."""
        references: set[str] = set()
        targets: list[Any] = [
            row.get("target")
            for row in self.config.get("device_settings", {}).values()
            if isinstance(row, Mapping)
        ]
        for profile in self.config.get("profiles", {}).values():
            if isinstance(profile, Mapping):
                targets.extend((profile.get("activation_targets") or {}).values())
        for target in targets:
            if not isinstance(target, Mapping):
                continue
            for key in (
                CONF_BRIGHTNESS_PCT_ENTITY,
                CONF_COLOR_TEMP_KELVIN_ENTITY,
            ):
                if isinstance(reference := target.get(key), str) and reference:
                    references.add(reference)
        return references

    @property
    def is_active(self) -> bool:
        """Return the configured activator/indicator state."""
        indicator = self.config["behavior"].get("indicator", "last_command")
        if indicator == "last_command":
            # The default Hubitat indicator follows the last command sent to
            # the activator device, independently of ordinary room Activation.
            return self.flags.activator_active

        entity_ids = self.config["behavior"].get("indicator_entities") or [
            entity_id
            for entity_id in self.config["controlled_entities"]
            if self._settings_for(entity_id).get("activate", True)
        ]
        if not entity_ids:
            return self.flags.activated
        states = [self.hass.states.get(entity_id) for entity_id in entity_ids]
        if indicator == "all_on":
            return all(is_on_state(state) for state in states)
        if indicator == "any_on":
            return any(is_on_state(state) for state in states)
        if indicator == "all_set":
            return all(
                states_match_target(
                    state,
                    self._coerce_target_for_control_type(
                        entity_id,
                        self._activation_target_for_entity(
                            self.active_profile, entity_id
                        ),
                    ),
                )
                for entity_id, state in zip(entity_ids, states, strict=False)
            )
        return self.flags.activated

    @property
    def pending_stays(self) -> bool:
        """Return whether a motion/contact stays timer is pending."""
        return any(
            self._timer_is_pending(name)
            for name in ("stay_motion", "stay_contact", "stay_both")
        )

    def _stays_pending_for_blocker(self) -> bool:
        """Return pending stays other than the callback currently completing."""
        execution = self._timer_execution.get()
        completing_name = None
        if (
            execution is not None
            and execution[0] in {"stay_motion", "stay_contact", "stay_both"}
            and self._timer_generations.get(execution[0]) == execution[1]
        ):
            completing_name = execution[0]
        return any(
            name != completing_name and self._timer_is_pending(name)
            for name in ("stay_motion", "stay_contact", "stay_both")
        )

    @property
    def status(self) -> dict[str, Any]:
        """Return diagnostics-safe runtime state."""
        running_timers = {
            name
            for name, generation in self._running_timer_actions
            if self._timer_generations.get(name) == generation
        }
        return {
            **self.flags.as_dict(),
            "indicator_active": self.is_active,
            "pending_timers": sorted(set(self._timers) | running_timers),
            "deadlines": {
                name: deadline.isoformat() for name, deadline in self._deadlines.items()
            },
            "prior_snapshot_entities": sorted(self._prior_snapshot),
            "preexisting_on_entities": sorted(self._preexisting_on),
            "stay_started_at": {
                kind: started_at.isoformat()
                for kind, started_at in self._stay_started_at.items()
            },
            "active_transition": self._transition_state,
            "device_errors": dict(self._device_errors),
            "device_probes": {
                entity_id: dict(result)
                for entity_id, result in self._device_probes.items()
            },
            "dynamic_targets": {
                entity_id: {
                    attribute: dict(result) for attribute, result in attributes.items()
                }
                for entity_id, attributes in self._dynamic_target_status.items()
            },
            "device_no_report": sorted(
                entity_id
                for entity_id, result in self._device_probes.items()
                if result.get("result") == "no_report"
            ),
            "group_transport": {
                "configured_entity": self.config["behavior"].get("zigbee_group_entity"),
                "last_operation": self._last_group_transport["operation"],
                "last_path": self._last_group_transport["path"],
                "last_reason": self._last_group_transport["reason"],
                "last_fallback_reason": (
                    self._last_group_transport["reason"]
                    if self._last_group_transport["path"] == "members"
                    else None
                ),
                "last_member_count": self._last_group_transport["member_count"],
                "last_group_member_count": self._last_group_transport[
                    "group_member_count"
                ],
                "last_individual_member_count": self._last_group_transport[
                    "individual_member_count"
                ],
                "last_membership_basis": self._last_group_transport["membership_basis"],
                "transport_scope": "Home Assistant entity service call only",
                "radio_multicast_verified": False,
                "radio_membership_verified": False,
                "acknowledgements_verified": False,
                "retry_policy_verified": False,
            },
            "listener_count": len(self._unsubscribers),
        }

    async def async_start(self) -> None:
        """Restore state, compile conditions, and attach listeners."""
        if self._started:
            return
        self._stopping = False
        stored = await self._store.async_load()
        runtime_revision = self.config.get("import_metadata", {}).get(
            "runtime_revision"
        )
        if stored and stored.get("runtime_revision") != runtime_revision:
            # A reviewed Hubitat import replacement is a new automation, even
            # when it reuses the same config-entry storage key. Never inherit
            # pause/disable latches, snapshots, timers, or transitions from the
            # entry it replaced.
            stored = None
        if stored:
            self.flags = RuntimeFlags.from_dict(stored.get("flags"))
            self._prior_snapshot = dict(stored.get("prior_snapshot") or {})
            self._preexisting_on = set(stored.get("preexisting_on") or [])
            self._stay_started_at = {
                str(kind): started_at
                for kind, value in (stored.get("stay_started_at") or {}).items()
                if kind in {"motion", "contact"}
                and (started_at := dt_util.parse_datetime(str(value))) is not None
            }
            self._device_errors = dict(stored.get("device_errors") or {})
            controlled_entities = set(self.config["controlled_entities"])
            self._device_probes = {
                str(entity_id): dict(result)
                for entity_id, result in (stored.get("device_probes") or {}).items()
                if entity_id in controlled_entities and isinstance(result, Mapping)
            }
        elif self.config.get("import_metadata", {}).get("initially_paused", False):
            # Hubitat creates imported Room Lights instances paused so that the
            # legacy source and its replacement cannot both automate the room.
            self.flags.paused = True
            self.flags.last_reason = "Imported configuration starts paused"

        if not (
            self.config["behavior"].get("manual_off_lockout", False)
            or self.config["activation_blockers"].get("manual_off", False)
        ):
            self.flags.manual_off_latched = False
        if not self.config["behavior"].get("manual_level_override", False):
            self.flags.level_override_latched = False

        self.flags.active_profile = self._resolve_profile()
        await self._async_prepare_conditions()
        await self._async_attach_advanced_triggers()
        self._attach_state_listener()
        self._attach_time_listeners()
        self._started = True
        if stored:
            self._restore_timers(stored.get("timers") or {})
            self._restore_transition(stored.get("transition"))
        self._reconcile_all_off()
        self._update_stays_timers()
        self._notify()

    async def async_stop(self) -> None:
        """Remove all subscriptions, timers, tasks, and condition resources."""
        if self._stopping:
            return
        self._stopping = True
        self._started = False
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        # Wait for an in-flight operation to finish, then save absolute
        # deadlines before cancellation clears them. Queued reducers see the
        # stopping gate and cannot mutate the room after this point.
        async with self._lock:
            await self._async_save_state()
            for name in list(self._timers):
                self._cancel_timer(name)
            await self._cancel_transition(preserve=True)
        self._command_tracker.remove_owner(self._command_owner)
        for checkers in (self._activation_checker, self._off_checker):
            for checker in checkers or []:
                if hasattr(checker, "async_unload"):
                    checker.async_unload()
        self._activation_checker = None
        self._off_checker = None
        remaining = [task for task in self._tasks if task is not asyncio.current_task()]
        for task in remaining:
            task.cancel()
        if remaining:
            await asyncio.gather(*remaining, return_exceptions=True)

    @callback
    def add_listener(self, listener: Callable[[], None]) -> CancelCallback:
        """Subscribe an entity to controller state changes."""
        self._listeners.add(listener)

        @callback
        def remove_listener() -> None:
            self._listeners.discard(listener)

        return remove_listener

    async def async_activate(
        self,
        *,
        reason: str = "manual activation",
        force: bool = False,
        transition: float | None = None,
        context: Context | None = None,
        source_entity: str | None = None,
        source_kind: str = "service",
        variables: dict[str, Any] | None = None,
        command_target: Mapping[str, Any] | None = None,
    ) -> bool:
        """Request normal or forced Activation."""
        async with self._lock:
            return await self._async_activate_locked(
                reason=reason,
                force=force,
                transition=transition,
                context=context,
                source_entity=source_entity,
                source_kind=source_kind,
                variables=variables,
                command_target=command_target,
            )

    async def _async_activate_locked(
        self,
        *,
        reason: str,
        force: bool,
        transition: float | None,
        context: Context | None,
        source_entity: str | None,
        source_kind: str,
        variables: dict[str, Any] | None,
        command_target: Mapping[str, Any] | None,
    ) -> bool:
        """Run the Activation pipeline while holding the operation lock."""
        if self._stopping or not self._timer_execution_is_current():
            return False
        activation = self.config["activation"]
        behavior = self.config["behavior"]

        if source_kind == "activator":
            self.flags.activator_active = True
            self._record_activator_command(command_target)
            self._notify_and_save()

        if activation.get("do_not_activate") and not force:
            self._record_noop(reason, "Activation disabled by configuration")
            return False

        resolved_profile = self._resolve_profile()
        self.flags.active_profile = resolved_profile
        if resolved_profile == PROFILE_MODE_INACTIVE:
            self._record_noop(
                reason,
                "The current mode has no configured Room Lighting profile",
            )
            return False

        ignore_conditions = force or (
            source_kind == "activator"
            and behavior.get("activator_ignore_activation_conditions", False)
        )
        manual_off_is_condition = self.config["activation_blockers"].get(
            "manual_off", False
        )
        ignore_manual_off = bool(
            ignore_conditions
            and manual_off_is_condition
            and not behavior.get("manual_off_lockout", False)
        )
        if not self.flags.activation_allowed(
            force=force, ignore_manual_off=ignore_manual_off
        ):
            self._record_noop(reason, "Activation blocked by a runtime latch")
            return False
        if not ignore_conditions:
            if guided_reason := self._guided_blocker_reason(turning_off=False):
                self._record_noop(
                    reason, f"Activation blocker is active: {guided_reason}"
                )
                return False
            if not self._blockers_allow(self._activation_checker, variables):
                self._record_noop(reason, "Activation conditions were false")
                return False

        # A qualifying Activation event refreshes elapsed-from-last timing and
        # cancels accepted pending Turn Off work even when scene commands are
        # skipped below because the room is already logically active.
        self._refresh_elapsed_timer(context)
        self._cancel_timer("off_delay")
        self._cancel_timer("grace_off")
        self._cancel_pending_stays()

        already_active = self.flags.activated
        partially_unset = not self._all_activation_targets_set()
        direct_activator_command = bool(
            source_kind == "activator"
            and command_target is not None
            and (
                command_target.get("state", "on") != "on"
                or set(command_target) - {"state"}
            )
        )
        if (
            already_active
            and not force
            and not direct_activator_command
            and not (
                behavior.get("activate_even_if_partial", False) and partially_unset
            )
        ):
            self._record_noop(reason, "Already Activated")
            return False

        await self._cancel_transition()

        delay = (
            self._valid_dynamic_number(
                behavior.get("activation_delay", 0) or 0, 0, float("inf")
            )
            or 0.0
        )
        if delay > 0 and not force:
            self._schedule(
                "activation_delay",
                delay,
                lambda: self._async_delayed_activation(
                    reason,
                    transition,
                    context,
                    source_entity,
                    command_target,
                    source_kind,
                ),
                source_kind,
                payload={
                    "reason": reason,
                    "transition": transition,
                    "source_entity": source_entity,
                    "command_target": dict(command_target or {}),
                    "source_kind": source_kind,
                },
            )
            self.flags.last_reason = f"{reason}; Activation delayed"
            self._notify_and_save()
            return True

        await self._async_execute_activation(
            reason=reason,
            transition=transition,
            context=context,
            source_entity=source_entity,
            genuine_transition=not already_active,
            force_operation=force,
            bypass_runtime_latches=force,
            command_target=command_target,
        )
        return True

    async def _async_delayed_activation(
        self,
        reason: str,
        transition: float | None,
        context: Context | None,
        source_entity: str | None,
        command_target: Mapping[str, Any] | None,
        source_kind: str = "restored",
    ) -> None:
        """Execute an Activation already accepted before its delay."""
        async with self._lock:
            if self._stopping or not self._timer_execution_is_current():
                return
            if self.config["activation"].get("do_not_activate", False):
                self._record_noop(
                    reason,
                    "Delayed Activation disabled by current configuration",
                )
                return
            # Pause and explicit Activation-disable events must suppress a
            # delayed command that becomes due after the event was accepted.
            # The original source state and ordinary conditions are not
            # re-evaluated: Delay Activation is still an accepted-event delay,
            # not a stays-active requirement.
            ignore_manual_off = bool(
                source_kind == "activator"
                and self.config["behavior"].get(
                    "activator_ignore_activation_conditions", False
                )
                and self.config["activation_blockers"].get("manual_off", False)
                and not self.config["behavior"].get("manual_off_lockout", False)
            )
            if not self.flags.activation_allowed(ignore_manual_off=ignore_manual_off):
                self._record_noop(
                    reason, "Delayed Activation disabled by a runtime latch"
                )
                return
            await self._async_execute_activation(
                reason=f"{reason}; delayed",
                transition=transition,
                context=context,
                source_entity=source_entity,
                genuine_transition=not self.flags.activated,
                force_operation=False,
                command_target=command_target,
            )

    async def _async_execute_activation(
        self,
        *,
        reason: str,
        transition: float | None,
        context: Context | None,
        source_entity: str | None,
        genuine_transition: bool,
        force_operation: bool,
        adjustment: bool = False,
        command_target: Mapping[str, Any] | None = None,
        bypass_runtime_latches: bool = False,
    ) -> None:
        """Capture state and issue Activation commands."""
        self._cancel_timer("activation_delay")
        if genuine_transition and not adjustment:
            self._prior_snapshot = {}
            self._preexisting_on = set()
            for entity_id in self.config["controlled_entities"]:
                # Hubitat does not capture stateless button devices.  Keeping a
                # synthetic ``press`` target here would make Restore press the
                # button a second time during Turn Off.
                if domain_of(entity_id) in {"button", "input_button"}:
                    continue
                state = self.hass.states.get(entity_id)
                if state is None or state.state in {"unknown", "unavailable"}:
                    continue
                self._prior_snapshot[entity_id] = capture_target(state)
                if is_on_state(state):
                    self._preexisting_on.add(entity_id)

        self.flags.active_profile = self._resolve_profile()
        self.flags.activated = True
        self.flags.last_command = "activate"
        self.flags.last_reason = reason

        entity_ids = [
            entity_id
            for entity_id in self.config["controlled_entities"]
            if self._settings_for(entity_id).get("activate", True)
        ]
        triggering_entity_only = False
        if (
            self.config["behavior"].get("activate_only_triggering_switch", False)
            and source_entity in self.config["controlled_entities"]
            and domain_of(source_entity or "") in {"switch", "light", "input_boolean"}
        ):
            triggering_entity_only = True
            entity_ids = (
                [source_entity]
                if self._settings_for(source_entity).get("activate", True)
                else []
            )

        targets: dict[str, dict[str, Any]] = {}
        for entity_id in entity_ids:
            configured = self._activation_target_for_entity(
                self.active_profile, entity_id
            )
            target = self._activator_target_for_entity(
                entity_id, configured, command_target
            )
            if target is not None:
                targets[entity_id] = target
        scene_transition = self.config.get("scene_transition") or {}
        transition_source = self.config.get("profiles", {}).get(
            PROFILE_TRANSITION_SOURCE
        )
        transition_source_targets = (
            transition_source.get("activation_targets")
            if isinstance(transition_source, Mapping)
            else None
        )
        transition_stateful_sources = (
            {
                entity_id
                for entity_id in entity_ids
                if domain_of(entity_id) not in {"button", "input_button"}
                and isinstance(transition_source_targets.get(entity_id), Mapping)
                and transition_source_targets[entity_id].get("state", "on")
                not in {"ignore", "press"}
            }
            if isinstance(transition_source_targets, Mapping)
            else set()
        )
        uses_configured_table = command_target is None or (
            command_target.get("state", "on") == "on"
            and len(command_target) == 1
            and not self.config["behavior"].get("activator_group_on", False)
        )
        use_scene_transition = (
            scene_transition.get("enabled", False)
            and isinstance(transition_source_targets, Mapping)
            and bool(transition_stateful_sources)
            and not adjustment
            and uses_configured_table
        )
        if use_scene_transition:
            destination_profile = self.active_profile
            source_targets = {
                entity_id: dict(transition_source_targets[entity_id])
                for entity_id in entity_ids
                if isinstance(transition_source_targets.get(entity_id), Mapping)
            }
            targets = {
                entity_id: self._activation_target_for_entity(
                    destination_profile, entity_id
                )
                for entity_id in entity_ids
            }
            self._group_transport_targets(
                targets,
                operation="activate",
                semantic_fallback=(
                    "Profile-to-profile scene transitions require member commands"
                ),
            )
            await self._async_apply_targets(
                targets,
                turning_off=False,
                transition=float(scene_transition.get("duration", 0) or 0),
                context=context,
                force_operation=force_operation,
                software_transition=True,
                transition_starts=source_targets,
                transition_interval=float(scene_transition.get("interval", 5) or 5),
                transition_kind="scene",
                bypass_runtime_latches=bypass_runtime_latches,
                settings_profile=destination_profile,
            )
        else:
            group_fallback: str | None = None
            behavior = self.config["behavior"]
            is_activator_command = command_target is not None
            if not is_activator_command:
                group_fallback = "Group transport applies only to activator commands"
            elif adjustment:
                group_fallback = "Profile adjustments require member commands"
            elif triggering_entity_only:
                group_fallback = (
                    "Activate-only-triggering-device requires a member command"
                )
            if transition is not None:
                effective_transition = float(transition)
            elif behavior.get("use_transition_for_activation", False):
                effective_transition = float(behavior.get("transition_seconds", 0) or 0)
            else:
                effective_transition = float(behavior.get("fade_seconds", 0) or 0)
            if is_activator_command and effective_transition > 0:
                group_fallback = "Activation transitions require member commands"
            targets, group_selected = self._group_transport_targets(
                targets,
                operation="activate",
                semantic_fallback=group_fallback,
            )
            direct_activator_command = is_activator_command and bool(
                (command_target or {}).get("state", "on") != "on"
                or set(command_target or {}) - {"state"}
                or behavior.get("activator_group_on", False)
            )
            configured_group_command = is_activator_command and bool(
                behavior.get("zigbee_group_entity")
            )
            await self._async_apply_targets(
                targets,
                turning_off=False,
                transition=transition,
                context=context,
                force_operation=(
                    force_operation
                    or adjustment
                    or group_selected
                    or direct_activator_command
                    or configured_group_command
                ),
                bypass_runtime_latches=bypass_runtime_latches,
                group_origin_targets=(
                    self._last_group_origin_targets if group_selected else None
                ),
            )
        self._notify_and_save()

    def _activator_target_for_entity(
        self,
        entity_id: str,
        configured: Mapping[str, Any],
        command_target: Mapping[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Apply an activator command override to one Act-enabled device."""
        if command_target is None:
            return dict(configured)
        desired = command_target.get("state", "on")
        if (
            desired == "on"
            and len(command_target) == 1
            and not self.config["behavior"].get("activator_group_on", False)
        ):
            # Default activator-on applies the captured table like a scene.
            return dict(configured)

        domain = domain_of(entity_id)
        if desired == "off":
            return default_off_target(entity_id)

        if "position" in command_target or "tilt_position" in command_target:
            if domain != "cover":
                return None
            if "tilt_position" in command_target and "position" not in command_target:
                if not self._cover_supports(
                    entity_id, CoverEntityFeature.SET_TILT_POSITION
                ):
                    return None
                return {
                    "state": "tilt",
                    "tilt_position": command_target["tilt_position"],
                }
            if not self._cover_supports(entity_id, CoverEntityFeature.SET_POSITION):
                return None
            target = {
                "state": "position",
                "position": command_target["position"],
            }
            if "tilt_position" in command_target and self._cover_supports(
                entity_id, CoverEntityFeature.SET_TILT_POSITION
            ):
                target["tilt_position"] = command_target["tilt_position"]
            return target

        color_attributes = (
            "color_temp_kelvin",
            "rgb_color",
            "hs_color",
            "xy_color",
            "effect",
        )
        if any(attribute in command_target for attribute in color_attributes):
            if domain != "light":
                return None
            target = {"state": "on"}
            if "brightness_pct" in command_target and self._light_supports_brightness(
                entity_id
            ):
                target["brightness_pct"] = command_target["brightness_pct"]
            for attribute in color_attributes:
                if attribute in command_target and self._light_supports_attribute(
                    entity_id, attribute
                ):
                    target[attribute] = command_target[attribute]
            return target if len(target) > 1 else None

        if "brightness_pct" in command_target:
            level = command_target["brightness_pct"]
            if domain == "light":
                if self._settings_for(entity_id).get("control_as") == "switch":
                    return {"state": "on"}
                if self._light_supports_brightness(entity_id):
                    return {"state": "on", "brightness_pct": level}
            if (
                domain == "fan"
                and self._settings_for(entity_id).get("control_as", "auto") != "switch"
                and self._fan_supports_percentage(entity_id)
            ):
                return {"state": "on", "percentage": level}
            if domain == "cover" and self._cover_supports(
                entity_id, CoverEntityFeature.SET_POSITION
            ):
                return {"state": "position", "position": level}
            return None

        if desired == "open":
            return (
                {"state": "open"}
                if domain == "cover"
                and self._cover_supports(entity_id, CoverEntityFeature.OPEN)
                else None
            )
        if domain == "light":
            return {"state": "on"}
        if domain == "fan":
            return {"state": "on"}
        if domain == "cover":
            return (
                {"state": "open"}
                if self._cover_supports(entity_id, CoverEntityFeature.OPEN)
                else None
            )
        if domain in {"button", "input_button"}:
            return {"state": "press"}
        return {"state": "on"}

    def _cover_supports(self, entity_id: str, feature: CoverEntityFeature) -> bool:
        """Return whether a cover exposes a positional Activator capability."""
        state = self.hass.states.get(entity_id)
        if (
            state is None
            or state.state in {"unknown", "unavailable"}
            or "supported_features" not in state.attributes
        ):
            return False
        try:
            supported = int(state.attributes["supported_features"])
        except (TypeError, ValueError):
            return False
        return bool(supported & feature)

    def _fan_supports_percentage(self, entity_id: str) -> bool:
        """Return whether a fan explicitly reports variable-speed support."""
        state = self.hass.states.get(entity_id)
        if (
            state is None
            or state.state in {"unknown", "unavailable"}
            or "supported_features" not in state.attributes
        ):
            return False
        try:
            supported = int(state.attributes["supported_features"])
        except (TypeError, ValueError):
            return False
        return bool(supported & FanEntityFeature.SET_SPEED)

    def _light_supports_brightness(self, entity_id: str) -> bool:
        """Return whether an Act-enabled light accepts level commands."""
        state = self.hass.states.get(entity_id)
        if (
            state is None
            or state.state in {"unknown", "unavailable"}
            or "supported_color_modes" not in state.attributes
        ):
            return False
        modes_value = state.attributes["supported_color_modes"]
        if not isinstance(modes_value, (list, tuple, set)):
            return False
        modes = {str(mode) for mode in modes_value}
        return bool(modes - {str(ColorMode.ONOFF), "unknown"})

    def _light_supports_attribute(self, entity_id: str, attribute: str) -> bool:
        """Filter direct Activator color/effect commands by light capability."""
        control_as = self._settings_for(entity_id).get("control_as", "auto")
        if control_as == "switch":
            return False
        state = self.hass.states.get(entity_id)
        if state is None or state.state in {"unknown", "unavailable"}:
            return False
        if attribute == "effect":
            if control_as not in {"auto", "rgb"}:
                return False
            if "supported_features" not in state.attributes:
                return False
            try:
                supported = int(state.attributes["supported_features"])
            except (TypeError, ValueError):
                return False
            return bool(supported & LightEntityFeature.EFFECT)
        modes_value = state.attributes.get("supported_color_modes")
        if modes_value is None:
            return False
        if not isinstance(modes_value, (list, tuple, set)):
            return False
        modes = {str(mode) for mode in modes_value}
        if attribute == "color_temp_kelvin":
            return (
                control_as in {"auto", "color_temp"}
                and str(ColorMode.COLOR_TEMP) in modes
            )
        color_modes = {
            str(ColorMode.HS),
            str(ColorMode.RGB),
            str(ColorMode.RGBW),
            str(ColorMode.RGBWW),
            str(ColorMode.XY),
        }
        return control_as in {"auto", "rgb"} and bool(modes & color_modes)

    def _record_activator_command(
        self, command_target: Mapping[str, Any] | None
    ) -> None:
        """Persist attributes last commanded through the activator entity."""
        if not command_target:
            return
        if "brightness_pct" in command_target:
            self.flags.activator_brightness = round(
                float(command_target["brightness_pct"]) * 255 / 100
            )
        if "position" in command_target:
            self.flags.activator_position = max(
                0, min(100, round(float(command_target["position"])))
            )
        elif command_target.get("state") == "open":
            self.flags.activator_position = 100
        if "tilt_position" in command_target:
            self.flags.activator_tilt_position = max(
                0, min(100, round(float(command_target["tilt_position"])))
            )
        color_commands = [
            ("color_temp_kelvin", "color_temp"),
            ("rgb_color", "rgb"),
            ("hs_color", "hs"),
            ("xy_color", "xy"),
        ]
        selected_color = next(
            (
                (attribute, mode)
                for attribute, mode in reversed(color_commands)
                if attribute in command_target
            ),
            None,
        )
        if selected_color is not None:
            attribute, mode = selected_color
            self.flags.activator_color_mode = mode
            self.flags.activator_color_temp_kelvin = None
            self.flags.activator_rgb_color = None
            self.flags.activator_hs_color = None
            self.flags.activator_xy_color = None
            value = command_target[attribute]
            if attribute == "color_temp_kelvin":
                self.flags.activator_color_temp_kelvin = int(value)
            elif attribute == "rgb_color":
                self.flags.activator_rgb_color = [int(part) for part in value]
            elif attribute == "hs_color":
                self.flags.activator_hs_color = [float(part) for part in value]
            else:
                self.flags.activator_xy_color = [float(part) for part in value]
        if "effect" in command_target:
            self.flags.activator_effect = str(command_target["effect"])

    def _group_transport_targets(
        self,
        targets: Mapping[str, Mapping[str, Any]],
        *,
        operation: str,
        semantic_fallback: str | None = None,
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Use one configured group entity for an equivalent activator command.

        This selects a Home Assistant entity-service transport. It deliberately
        makes no assertion about Zigbee addressing, membership, acknowledgements,
        or retries beneath that entity.
        """
        member_targets = {
            entity_id: dict(target) for entity_id, target in targets.items()
        }
        group_entity = self.config["behavior"].get("zigbee_group_entity")

        def members(reason: str) -> tuple[dict[str, dict[str, Any]], bool]:
            self._last_group_origin_targets = {}
            self._last_group_transport = {
                "operation": operation,
                "path": "members",
                "reason": reason,
                "member_count": len(member_targets),
                "group_member_count": 0,
                "individual_member_count": len(member_targets),
                "membership_basis": None,
            }
            return member_targets, False

        if not group_entity:
            return members("No Home Assistant group transport entity is configured")
        if semantic_fallback is not None:
            return members(semantic_fallback)
        if not member_targets:
            return members("No participating member commands were requested")

        controlled_entities = set(self.config["controlled_entities"])
        if str(group_entity) in controlled_entities:
            return members("The transport entity cannot also be a controlled member")
        if domain_of(str(group_entity)) not in {"light", "group"}:
            return members("The configured transport entity is not a light or group")

        group_state = self.hass.states.get(str(group_entity))
        if group_state is None or group_state.state in {"unknown", "unavailable"}:
            return members("The configured group transport entity is unavailable")

        raw_reported_members = group_state.attributes.get("entity_id")
        reported_members = (
            {str(entity_id) for entity_id in raw_reported_members}
            if isinstance(raw_reported_members, (list, tuple, set))
            else set()
        )
        declared_members = {
            str(entity_id)
            for entity_id in self.config["behavior"].get("zigbee_group_members", [])
        }
        if reported_members:
            if declared_members and declared_members != reported_members:
                return members(
                    "Declared group members do not match the group entity's "
                    "reported members"
                )
            group_members = reported_members
            membership_basis = "reported_entity_ids"
        elif declared_members:
            group_members = declared_members
            membership_basis = "user_declared_entity_ids"
        else:
            return members(
                "Group membership is not exposed; configure confirmed group members"
            )

        extra_members = group_members - controlled_entities
        if extra_members:
            return members(
                "Group membership includes non-controlled entities: "
                + ", ".join(sorted(extra_members))
            )
        if any(domain_of(entity_id) != "light" for entity_id in group_members):
            return members("Only controlled light entities may be group members")
        excluded_members = group_members - set(member_targets)
        if excluded_members:
            participation = "Act" if operation == "activate" else "Off"
            return members(
                f"Group membership includes {participation}-excluded entities: "
                + ", ".join(sorted(excluded_members))
            )
        if not group_members:
            return members("The confirmed group membership is empty")

        coerced_targets = {
            entity_id: self._coerce_target_for_control_type(entity_id, target)
            for entity_id, target in member_targets.items()
            if entity_id in group_members
        }
        first_target = next(iter(coerced_targets.values()))
        if any(target != first_target for target in coerced_targets.values()):
            return members(
                "Distinct member targets or control-as coercions require "
                "member commands"
            )
        if first_target.get("state") not in {"on", "off"}:
            return members("The requested target is not representable by a light group")
        if domain_of(str(group_entity)) == "group" and set(first_target) != {"state"}:
            return members(
                "A generic Home Assistant group cannot preserve light attributes"
            )
        if domain_of(str(group_entity)) == "light":
            supported_modes = {
                str(mode)
                for mode in group_state.attributes.get("supported_color_modes", [])
            }
            if "brightness_pct" in first_target and not supported_modes.difference(
                {"onoff", "unknown"}
            ):
                return members("The group light does not report brightness support")
            mode_requirements = {
                "color_temp_kelvin": "color_temp",
                "rgb_color": "rgb",
                "hs_color": "hs",
                "xy_color": "xy",
            }
            for attribute, required_mode in mode_requirements.items():
                if attribute in first_target and required_mode not in supported_modes:
                    return members(
                        f"The group light does not report {required_mode} support"
                    )
            if "effect" in first_target:
                supported_features = int(
                    group_state.attributes.get("supported_features", 0) or 0
                )
                if not supported_features & LightEntityFeature.EFFECT:
                    return members("The group light does not report effect support")
                effect_list = group_state.attributes.get("effect_list")
                if (
                    isinstance(effect_list, (list, tuple, set))
                    and effect_list
                    and first_target["effect"] not in effect_list
                ):
                    return members(
                        "The requested effect is not reported by the group light"
                    )

        individual_targets = {
            entity_id: target
            for entity_id, target in member_targets.items()
            if entity_id not in group_members
        }
        path = "hybrid" if individual_targets else "group"

        self._last_group_transport = {
            "operation": operation,
            "path": path,
            "reason": (
                "Confirmed group members have one equivalent target; one Home "
                "Assistant group-entity service call was selected"
            ),
            "member_count": len(member_targets),
            "group_member_count": len(group_members),
            "individual_member_count": len(individual_targets),
            "membership_basis": membership_basis,
        }
        # Member entities can report a group command with either the group
        # service context or no context at all.  Retain their effective targets
        # so the command tracker can safely recognize both forms.
        self._last_group_origin_targets = {
            entity_id: dict(coerced_targets[entity_id]) for entity_id in group_members
        }
        return {
            str(group_entity): dict(first_target),
            **individual_targets,
        }, True

    def _coerce_target_for_control_type(
        self,
        entity_id: str,
        raw_target: Mapping[str, Any],
        profile_key: str | None = None,
    ) -> dict[str, Any]:
        """Match Hubitat's per-device Type column."""
        target = dict(raw_target)
        control_as = self._settings_for(entity_id, profile_key).get(
            "control_as", "auto"
        )
        if target.get("state") not in {"on", "position", "tilt"}:
            return target
        domain = domain_of(entity_id)
        if domain == "light":
            if control_as == "switch":
                return {"state": target.get("state", "on")}
            allowed = {"state", "brightness_pct"}
            if control_as in {"auto", "rgb"}:
                allowed.add("effect")
            if control_as in {"auto", "color_temp"}:
                allowed.add("color_temp_kelvin")
            if control_as in {"auto", "rgb"}:
                allowed.update({"rgb_color", "hs_color", "xy_color"})
            result = {key: value for key, value in target.items() if key in allowed}
            if any(key in result for key in ("rgb_color", "hs_color", "xy_color")):
                result.pop("color_temp_kelvin", None)
            return result
        if domain == "fan" and control_as == "switch":
            return {"state": target.get("state", "on")}
        if domain == "cover":
            if control_as == "shade":
                if target.get("state") == "tilt":
                    # Old or externally edited configurations may contain an
                    # impossible Type/target pair. Fail closed instead of
                    # dereferencing a removed tilt value or moving the shade.
                    return {"state": "ignore"}
                target.pop("tilt_position", None)
            elif control_as == "blind" and target.get("state") == "position":
                if "tilt_position" in target and "position" not in target:
                    target["state"] = "tilt"
            return target
        return target

    async def async_turn_off(
        self,
        *,
        reason: str = "manual Turn Off",
        force: bool = False,
        transition: float | None = None,
        context: Context | None = None,
        source_kind: str = "service",
        variables: dict[str, Any] | None = None,
    ) -> bool:
        """Request a normal or forced Room Lighting Turn Off."""
        async with self._lock:
            return await self._async_turn_off_locked(
                reason=reason,
                force=force,
                transition=transition,
                context=context,
                source_kind=source_kind,
                variables=variables,
            )

    async def _async_turn_off_locked(
        self,
        *,
        reason: str,
        force: bool,
        transition: float | None,
        context: Context | None,
        source_kind: str,
        variables: dict[str, Any] | None,
    ) -> bool:
        """Run the Turn Off pipeline while holding the operation lock."""
        if self._stopping or not self._timer_execution_is_current():
            return False
        turn_off = self.config["turn_off"]
        behavior = self.config["behavior"]
        if source_kind == "activator":
            self.flags.activator_active = False
            self.flags.activator_position = 0
            self._notify_and_save()
        if turn_off.get("do_not_turn_off") and not force:
            self._record_noop(reason, "Turn Off disabled by configuration")
            return False
        if (
            not self.flags.activated
            and not behavior.get("turn_off_even_if_partial", False)
            and not force
        ):
            self._record_noop(reason, "Already Turned Off")
            return False
        if not self.flags.off_allowed(force=force):
            self._record_noop(reason, "Turn Off disabled by a runtime latch")
            return False
        if (
            self.flags.level_override_latched
            and source_kind in {"motion_any", "motion_stay", "combined_stay"}
            and not force
        ):
            self._record_noop(reason, "Manual level override prevents motion Turn Off")
            return False
        if (
            behavior.get("block_while_stays_pending", False)
            and self.pending_stays
            and source_kind not in {"motion_stay", "contact_stay", "combined_stay"}
            and not force
        ):
            self._record_noop(reason, "A stays-based Turn Off is pending")
            return False

        ignore_conditions = force or (
            source_kind == "activator"
            and behavior.get("activator_ignore_off_conditions", False)
        )
        if not ignore_conditions:
            if guided_reason := self._guided_blocker_reason(turning_off=True):
                self._record_noop(
                    reason, f"Turn Off blocker is active: {guided_reason}"
                )
                return False
            if not self._blockers_allow(self._off_checker, variables):
                self._record_noop(reason, "Turn Off conditions were false")
                return False

        delay = (
            self._valid_dynamic_number(
                behavior.get("off_delay", 0) or 0, 0, float("inf")
            )
            or 0.0
        )
        self._cancel_timer("activation_delay")
        if delay > 0 and not force:
            self._schedule(
                "off_delay",
                delay,
                lambda: self._async_delayed_turn_off(
                    reason,
                    transition,
                    context,
                    source_kind,
                ),
                source_kind,
                payload={
                    "reason": reason,
                    "transition": transition,
                    "source_kind": source_kind,
                },
            )
            self.flags.last_reason = f"{reason}; Turn Off delayed"
            self._notify_and_save()
            return True

        await self._async_execute_turn_off(
            reason=reason,
            transition=transition,
            context=context,
            force_operation=force,
            source_kind=source_kind,
            bypass_runtime_latches=force,
        )
        return True

    async def _async_delayed_turn_off(
        self,
        reason: str,
        transition: float | None,
        context: Context | None,
        source_kind: str,
    ) -> None:
        """Re-evaluate a delayed Turn Off at its deadline."""
        async with self._lock:
            if self._stopping or not self._timer_execution_is_current():
                return
            if self.config["turn_off"].get("do_not_turn_off", False):
                self._record_noop(
                    reason,
                    "Delayed Turn Off disabled by current configuration",
                )
                return
            if not self.flags.off_allowed():
                self._record_noop(
                    reason, "Delayed Turn Off disabled by a runtime latch"
                )
                return
            behavior = self.config["behavior"]
            if not self.flags.activated and not behavior.get(
                "turn_off_even_if_partial", False
            ):
                self._record_noop(reason, "Already Turned Off at delay deadline")
                return
            if (
                behavior.get("block_while_stays_pending", False)
                and self.pending_stays
                and source_kind not in {"motion_stay", "contact_stay", "combined_stay"}
            ):
                self._record_noop(
                    reason,
                    "A stays-based Turn Off is pending at delay deadline",
                )
                return
            if self.flags.level_override_latched and source_kind in {
                "motion_any",
                "motion_stay",
                "combined_stay",
            }:
                self._record_noop(
                    reason, "Manual level override prevents motion Turn Off"
                )
                return
            if guided_reason := self._guided_blocker_reason(turning_off=True):
                self._record_noop(
                    reason,
                    f"Turn Off blocker is active at deadline: {guided_reason}",
                )
                return
            if not self._blockers_allow(self._off_checker, None):
                self._record_noop(reason, "Turn Off conditions were false at deadline")
                return
            await self._async_execute_turn_off(
                reason=f"{reason}; delayed",
                transition=transition,
                context=context,
                force_operation=False,
                source_kind=source_kind,
            )

    async def _async_execute_turn_off(
        self,
        *,
        reason: str,
        transition: float | None,
        context: Context | None,
        force_operation: bool,
        source_kind: str,
        bypass_runtime_latches: bool = False,
    ) -> None:
        """Apply the selected normal, restore, or preset Turn Off method."""
        self._cancel_timer("off_delay")
        self._cancel_timer("elapsed_off")
        self._cancel_timer("activation_delay")
        await self._cancel_transition()

        behavior = self.config["behavior"]
        method = (
            "off" if source_kind == "activator" else behavior.get("off_method", "off")
        )
        entity_ids = [
            entity_id
            for entity_id in self.config["controlled_entities"]
            if self._settings_for(entity_id).get("turn_off", True)
        ]
        preserve_filtered_members = False
        if source_kind != "activator" and behavior.get(
            "preserve_preexisting_on", False
        ):
            selected_before_preserve = set(entity_ids)
            entity_ids = [
                entity_id
                for entity_id in entity_ids
                if entity_id not in self._preexisting_on
            ]
            preserve_filtered_members = set(entity_ids) != selected_before_preserve

        if method == "restore":
            targets = {
                entity_id: self._prior_snapshot.get(
                    entity_id,
                    target_for_entity(
                        self.config,
                        self.active_profile,
                        entity_id,
                        turning_off=True,
                    ),
                )
                for entity_id in entity_ids
            }
        else:
            targets = {
                entity_id: (
                    target_for_entity(
                        self.config,
                        self.active_profile,
                        entity_id,
                        turning_off=True,
                    )
                    if method == "preset"
                    else default_off_target(entity_id)
                )
                for entity_id in entity_ids
            }
        software_transition: bool | None = None
        if source_kind == "activator":
            off_transition = 0.0
            software_transition = False
        elif transition is not None:
            off_transition = transition
        elif method == "off":
            # Hubitat's ordinary Off uses the device fade value natively. The
            # alternative preset method owns the separate app-stepped cadence.
            off_transition = float(behavior.get("fade_seconds", 0) or 0)
            software_transition = False
        else:
            off_transition = float(behavior.get("off_transition_seconds", 0) or 0)
            if method == "preset":
                software_transition = off_transition > 0
        grace = (
            self._valid_dynamic_number(
                behavior.get("grace_seconds", 0) or 0, 0, float("inf")
            )
            or 0.0
        )
        group_fallback: str | None = None
        if source_kind != "activator":
            group_fallback = "Group transport applies only to activator commands"
        elif method == "restore":
            group_fallback = "Snapshot restore requires member commands"
        elif method == "preset":
            group_fallback = "Per-device Turn Off presets require member commands"
        elif preserve_filtered_members:
            group_fallback = (
                "Preserve-preexisting-on selected a subset of member commands"
            )
        if source_kind == "activator" and off_transition > 0:
            group_fallback = "Turn Off transitions require member commands"
        targets, group_selected = self._group_transport_targets(
            targets,
            operation="turn_off",
            semantic_fallback=group_fallback,
        )
        await self._async_apply_targets(
            targets,
            turning_off=True,
            transition=off_transition,
            context=context,
            # Restore and preset targets contain values beyond on/off that
            # must be reapplied even when the device already reports "on".
            force_operation=(
                force_operation
                or method in {"restore", "preset"}
                or group_selected
                or source_kind == "activator"
            ),
            post_transition_grace=(grace if method == "preset" else 0),
            bypass_runtime_latches=bypass_runtime_latches,
            software_transition=software_transition,
            group_origin_targets=(
                self._last_group_origin_targets if group_selected else None
            ),
        )

        self.flags.activated = False
        self.flags.last_command = "turn_off"
        self.flags.last_reason = reason
        self.flags.level_override_latched = False

        if method == "preset" and grace > 0:
            # Preset Turn Off always uses the app-driven transition engine.
            # Hold the preset for the configured grace only after it arrives.
            if self._transition_task is None:
                self._schedule(
                    "grace_off",
                    grace,
                    lambda: self._async_final_hard_off(context),
                    "grace",
                    payload={},
                )
        else:
            self._preexisting_on.clear()
        self._notify_and_save()

    async def _async_final_hard_off(self, context: Context | None) -> None:
        """Finish an off-preset grace period with a conventional hard off."""
        async with self._lock:
            if self._stopping or not self._timer_execution_is_current():
                return
            if (
                self.config["turn_off"].get("do_not_turn_off", False)
                or not self.flags.off_allowed()
            ):
                self._preexisting_on.clear()
                self._record_noop(
                    "Off preset grace period ended",
                    "Final hard off disabled by a runtime latch",
                )
                return
            await self._cancel_transition()
            targets = {
                entity_id: {"state": "off"}
                for entity_id in self.config["controlled_entities"]
                if self._settings_for(entity_id).get("turn_off", True)
                and domain_of(entity_id) not in {"button", "input_button"}
                and (
                    not self.config["behavior"].get("preserve_preexisting_on", False)
                    or entity_id not in self._preexisting_on
                )
            }
            await self._async_apply_targets(
                targets,
                turning_off=True,
                transition=0,
                context=context,
                force_operation=False,
            )
            self.flags.last_reason = "Off preset grace period ended"
            self._preexisting_on.clear()
            self._notify_and_save()

    async def async_toggle(
        self,
        *,
        reason: str = "toggle",
        force: bool = False,
        context: Context | None = None,
        source_kind: str = "service",
    ) -> bool:
        """Activate or Turn Off according to logical state."""
        async with self._lock:
            if self.flags.activated:
                return await self._async_turn_off_locked(
                    reason=reason,
                    force=force,
                    transition=None,
                    context=context,
                    source_kind=source_kind,
                    variables=None,
                )
            return await self._async_activate_locked(
                reason=reason,
                force=force,
                transition=None,
                context=context,
                source_entity=None,
                source_kind=source_kind,
                variables=None,
                command_target=None,
            )

    async def async_set_paused(self, paused: bool) -> None:
        """Pause or resume the entire Room Lighting automation."""
        async with self._lock:
            if self._stopping:
                return
            self.flags.paused = paused
            if paused:
                # A stepped transition is a stream of future commands.  Stop
                # it immediately so Pause cannot leak another member command.
                await self._cancel_transition()
            self.flags.last_reason = (
                "Room Lighting paused" if paused else "Room Lighting resumed"
            )
            self._notify_and_save()

    async def async_evaluate(self) -> None:
        """Reconcile indicator, profile, aggregate timers, and all-off state."""
        if self._stopping:
            return
        new_profile = self._resolve_profile()
        if new_profile != self.flags.active_profile:
            await self._async_profile_changed(new_profile)
        async with self._lock:
            if self._stopping:
                return
            self._reconcile_all_off()
            self._update_stays_timers()
            self._notify_and_save()

    async def async_update(self) -> None:
        """Rebuild subscriptions and scheduled jobs like Hubitat's Update button."""
        if self._stopping:
            return
        async with self._lock:
            for unsubscribe in self._unsubscribers:
                unsubscribe()
            self._unsubscribers.clear()
            for checkers in (self._activation_checker, self._off_checker):
                for checker in checkers or []:
                    if hasattr(checker, "async_unload"):
                        checker.async_unload()
            await self._async_prepare_conditions()
            await self._async_attach_advanced_triggers()
            self._attach_state_listener()
            self._attach_time_listeners()
            self.flags.last_reason = "Subscriptions and scheduled jobs rebuilt"
        await self.async_evaluate()

    async def async_capture_profile(
        self, profile_key: str | None = None, *, turning_off: bool = False
    ) -> list[str]:
        """Capture current device values into one Activation or preset-off table."""
        if self._stopping:
            return []
        async with self._lock:
            key = profile_key or self.active_profile
            if key == PROFILE_TRANSITION_SOURCE:
                raise HomeAssistantError(
                    "The reserved transition source T can only be captured "
                    "through Create Transition setup"
                )
            profiles = self.config["profiles"]
            if key not in profiles:
                raise HomeAssistantError(f"Unknown Room Lighting profile: {key}")
            target_key = "off_targets" if turning_off else "activation_targets"
            table = profiles[key].setdefault(target_key, {})
            captured: list[str] = []
            for entity_id in self.config["controlled_entities"]:
                if domain_of(entity_id) in {"button", "input_button"}:
                    continue
                state = self.hass.states.get(entity_id)
                if state is None or state.state in {"unknown", "unavailable"}:
                    self._device_errors[entity_id] = (
                        f"Cannot capture {state.state if state else 'missing'} state"
                    )
                    continue
                table[entity_id] = capture_target(state)
                self._device_errors.pop(entity_id, None)
                captured.append(entity_id)
            if not captured:
                raise HomeAssistantError(
                    f"No available devices could be captured for profile {key}"
                )
            self.flags.last_reason = (
                f"Captured {'Turn Off' if turning_off else 'Activation'} "
                f"settings for profile {key}"
            )
            self.config = normalize_config(self.config)
            if self._config_updated is not None:
                await self._config_updated(self.config)
            else:
                # Compatibility for legacy one-room entries and focused unit
                # tests. Root-managed rooms persist through their config
                # subentry callback above.
                self.hass.config_entries.async_update_entry(
                    self.entry, options=self.config
                )
            self._notify_and_save()
            return captured

    async def _async_apply_targets(
        self,
        targets: Mapping[str, Mapping[str, Any]],
        *,
        turning_off: bool,
        transition: float | None,
        context: Context | None,
        force_operation: bool,
        software_transition: bool | None = None,
        transition_starts: Mapping[str, Mapping[str, Any]] | None = None,
        transition_interval: float | None = None,
        transition_kind: str | None = None,
        post_transition_grace: float = 0,
        bypass_runtime_latches: bool = False,
        settings_profile: str | None = None,
        group_origin_targets: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        """Apply targets natively or through stepped software interpolation."""
        behavior = self.config["behavior"]
        explicitly_requested = transition is not None
        if transition is not None:
            transition_seconds = float(transition)
        elif turning_off:
            transition_seconds = float(behavior.get("off_transition_seconds", 0) or 0)
        elif behavior.get("use_transition_for_activation", False):
            transition_seconds = float(behavior.get("transition_seconds", 0) or 0)
        else:
            # Hubitat's Device Fade Time is sent directly to supported
            # devices and is separate from the app-driven transition option.
            transition_seconds = float(behavior.get("fade_seconds", 0) or 0)
        if not isfinite(transition_seconds) or transition_seconds < 0:
            transition_seconds = 0.0
        if software_transition is None:
            software_transition = bool(
                (
                    not turning_off
                    and behavior.get("use_transition_for_activation", False)
                )
                or (
                    turning_off
                    and behavior.get("off_method") == "preset"
                    and transition_seconds > 0
                )
                or (
                    explicitly_requested
                    and behavior.get("transition_mode", "native") == "stepped"
                )
            )
        if software_transition and transition_seconds > 0:
            interval = max(
                float(
                    transition_interval
                    if transition_interval is not None
                    else (
                        behavior.get("off_transition_interval", 1)
                        if turning_off and behavior.get("off_method") == "preset"
                        else behavior.get("transition_interval", 1)
                    )
                    or 1
                ),
                0.1,
            )
            if not isfinite(interval):
                interval = 1.0
            endpoint_targets = {
                entity_id: self._coerce_target_for_control_type(
                    entity_id, target, settings_profile
                )
                for entity_id, target in targets.items()
            }
            starts: dict[str, dict[str, Any]] = {}
            for entity_id, target in endpoint_targets.items():
                if transition_starts and entity_id in transition_starts:
                    starts[entity_id] = self._coerce_target_for_control_type(
                        entity_id,
                        transition_starts[entity_id],
                        settings_profile,
                    )
                else:
                    state = self.hass.states.get(entity_id)
                    if state is None or state.state in {"unknown", "unavailable"}:
                        starts[entity_id] = dict(target)
                        continue
                    starts[entity_id] = self._coerce_target_for_control_type(
                        entity_id, capture_target(state), settings_profile
                    )
                if (
                    domain_of(entity_id) == "light"
                    and starts[entity_id].get("state") == "off"
                    and target.get("state", "on") != "off"
                ):
                    starts[entity_id]["state"] = "on"
                    starts[entity_id]["brightness_pct"] = 0
            started_at = dt_util.utcnow()
            self._transition_state = {
                "targets": {
                    key: dict(value) for key, value in endpoint_targets.items()
                },
                "starts": starts,
                "started_at": started_at.isoformat(),
                "duration": transition_seconds,
                "interval": interval,
                "turning_off": turning_off,
                "force_operation": force_operation,
                "kind": transition_kind
                or (
                    "off_preset"
                    if turning_off and behavior.get("off_method") == "preset"
                    else "activation"
                ),
                "post_transition_grace": max(0.0, post_transition_grace),
                "bypass_runtime_latches": bypass_runtime_latches,
                "config_signature": self._config_signature(),
                "profile": self.active_profile,
                "settings_profile": settings_profile or self.active_profile,
            }
            self._transition_task = self._create_task(
                self._async_stepped_transition(
                    endpoint_targets,
                    starts,
                    started_at,
                    transition_seconds,
                    interval,
                    turning_off,
                    context,
                    force_operation,
                    max(0.0, post_transition_grace),
                    bypass_runtime_latches,
                    settings_profile,
                ),
                f"{DOMAIN} stepped transition for {self.name}",
                eager_start=False,
            )
            self._notify_and_save()
            return

        command_context = self._new_command_context(context)
        for entity_id, target in targets.items():
            await self._async_apply_target(
                entity_id,
                target,
                transition_seconds,
                turning_off,
                command_context,
                force_operation,
                settings_profile=settings_profile,
                origin_aliases=(
                    group_origin_targets
                    if entity_id
                    == str(self.config["behavior"].get("zigbee_group_entity"))
                    else None
                ),
            )

    async def _async_stepped_transition(
        self,
        targets: Mapping[str, Mapping[str, Any]],
        starts: Mapping[str, Mapping[str, Any]],
        started_at: datetime,
        duration: float,
        interval: float,
        turning_off: bool,
        context: Context | None,
        force_operation: bool,
        post_transition_grace: float = 0,
        bypass_runtime_latches: bool = False,
        settings_profile: str | None = None,
    ) -> None:
        """Interpolate supported light/fan/cover values in software."""
        transition_targets: dict[str, dict[str, Any]] = {}
        transition_starts: dict[str, dict[str, Any]] = {}
        for entity_id, raw_target in targets.items():
            target = self._coerce_target_for_control_type(
                entity_id, raw_target, settings_profile
            )
            if target.get("state") == "ignore":
                continue
            start = self._coerce_target_for_control_type(
                entity_id, starts.get(entity_id, target), settings_profile
            )
            settings = self._settings_for(entity_id, settings_profile)
            force_requested = bool(
                force_operation
                or self.config["behavior"].get("force_all", False)
                or settings.get("force", False)
            )
            stateless = domain_of(entity_id) in {"button", "input_button"} or (
                target.get("state") == "press"
            )
            if start != target or force_requested or stateless:
                transition_targets[entity_id] = target
                transition_starts[entity_id] = start
        interpolable_entities = {
            entity_id
            for entity_id, target in transition_targets.items()
            if self._interpolated_transition_target(
                entity_id,
                transition_starts[entity_id],
                target,
                0.5,
            )
            is not None
        }
        command_context = self._new_command_context(context)
        completed = False
        try:
            if (
                not isfinite(duration)
                or not isfinite(interval)
                or duration <= 0
                or interval <= 0
            ):
                return
            if not transition_targets:
                completed = True
                return
            while True:
                if not self._transition_continuation_allowed(
                    turning_off, bypass_runtime_latches=bypass_runtime_latches
                ):
                    return
                now = dt_util.utcnow()
                elapsed = max(0.0, (now - started_at).total_seconds())
                next_offset = (
                    min(
                        duration,
                        max(interval, (int(elapsed / interval) + 1) * interval),
                    )
                    if interpolable_entities
                    else duration
                )
                remaining = (
                    started_at + timedelta(seconds=next_offset) - now
                ).total_seconds()
                if remaining > 0:
                    await asyncio.sleep(remaining)
                ratio = min(
                    1.0,
                    max(
                        0.0,
                        (dt_util.utcnow() - started_at).total_seconds() / duration,
                    ),
                )
                for entity_id, target in transition_targets.items():
                    if not self._transition_continuation_allowed(
                        turning_off, bypass_runtime_latches=bypass_runtime_latches
                    ):
                        return
                    if ratio < 1:
                        if entity_id not in interpolable_entities:
                            continue
                        command_target = self._interpolated_transition_target(
                            entity_id,
                            transition_starts[entity_id],
                            target,
                            ratio,
                        )
                        if command_target is None:
                            continue
                        command_force = True
                    else:
                        # Discrete state, stateless presses, and static fields
                        # such as effects are emitted only at the endpoint.
                        command_target = target
                        command_force = force_operation or (
                            entity_id in interpolable_entities
                        )
                    await self._async_apply_target(
                        entity_id,
                        command_target,
                        0,
                        turning_off,
                        command_context,
                        command_force,
                        settings_profile=settings_profile,
                    )
                if ratio >= 1:
                    completed = True
                    break
        except asyncio.CancelledError:
            raise
        finally:
            if self._transition_task is asyncio.current_task():
                self._transition_task = None
                self._transition_state = None
                if (
                    completed
                    and post_transition_grace > 0
                    and not self._stopping
                    and not self.flags.paused
                    and not self.flags.off_disabled
                ):
                    self._schedule(
                        "grace_off",
                        post_transition_grace,
                        lambda: self._async_final_hard_off(context),
                        "grace",
                        payload={},
                    )
                self._reconcile_all_off()
                self._notify_and_save()

    def _interpolated_transition_target(
        self,
        entity_id: str,
        start: Mapping[str, Any],
        endpoint: Mapping[str, Any],
        ratio: float,
    ) -> dict[str, Any] | None:
        """Build one safe numeric-only step, retaining static fields for the end."""
        if not isfinite(ratio):
            return None
        ratio = max(0.0, min(1.0, ratio))
        domain = domain_of(entity_id)
        target = dict(endpoint)
        start_target = dict(start)
        if (
            domain == "light"
            and target.get("state") == "off"
            and "brightness_pct" in start_target
        ):
            if set(target) - {"state"}:
                return None
            target = {"state": "on", "brightness_pct": 0.0}
        result: dict[str, Any] = {"state": target.get("state", "on")}

        scalar_specs: dict[str, tuple[float, float, int | None]] = {}
        sequence_specs: dict[
            str, tuple[tuple[tuple[float, float], ...], int | None]
        ] = {}
        if domain == "light":
            scalar_specs = {
                "brightness_pct": (0, 100, 1),
                "color_temp_kelvin": (1000, 12000, 0),
            }
            sequence_specs = {
                "rgb_color": (((0, 255), (0, 255), (0, 255)), 0),
                "hs_color": (((0, 360), (0, 100)), 1),
                "xy_color": (((0, 1), (0, 1)), 4),
            }
        elif domain == "fan":
            scalar_specs = {"percentage": (0, 100, 0)}
        elif domain == "cover":
            scalar_specs = {
                "position": (0, 100, 0),
                "tilt_position": (0, 100, 0),
            }

        interpolated = False
        for key, (minimum, maximum, digits) in scalar_specs.items():
            if key not in target:
                continue
            first = self._valid_dynamic_number(start_target.get(key), minimum, maximum)
            last = self._valid_dynamic_number(target.get(key), minimum, maximum)
            if first is None or last is None:
                return None
            value = first + (last - first) * ratio
            result[key] = round(value) if digits == 0 else round(value, digits or 0)
            interpolated = True

        for key, (bounds, digits) in sequence_specs.items():
            if key not in target:
                continue
            first_value = start_target.get(key)
            last_value = target.get(key)
            if not (
                isinstance(first_value, (list, tuple))
                and isinstance(last_value, (list, tuple))
                and len(first_value) == len(last_value) == len(bounds)
            ):
                return None
            values: list[float | int] = []
            for first_raw, last_raw, (minimum, maximum) in zip(
                first_value, last_value, bounds, strict=True
            ):
                first = self._valid_dynamic_number(first_raw, minimum, maximum)
                last = self._valid_dynamic_number(last_raw, minimum, maximum)
                if first is None or last is None:
                    return None
                value = first + (last - first) * ratio
                values.append(
                    round(value) if digits == 0 else round(value, digits or 0)
                )
            result[key] = values
            interpolated = True
        return result if interpolated else None

    def _transition_continuation_allowed(
        self, turning_off: bool, *, bypass_runtime_latches: bool = False
    ) -> bool:
        """Fail closed when a runtime latch disables an in-flight command stream."""
        if self._stopping:
            return False
        if bypass_runtime_latches:
            return True
        return not self.flags.paused and not (
            self.flags.off_disabled if turning_off else self.flags.activation_disabled
        )

    async def _async_apply_target(
        self,
        entity_id: str,
        target: Mapping[str, Any],
        transition: float,
        turning_off: bool,
        context: Context,
        force_operation: bool,
        settings_profile: str | None = None,
        origin_aliases: Mapping[str, Mapping[str, Any]] | None = None,
        respect_control_type: bool = True,
    ) -> None:
        """Serialize and translate one captured target into an HA action call."""
        coordinator = self._command_coordinator
        if coordinator is None:
            await self._async_apply_target_serialized(
                entity_id,
                target,
                transition,
                turning_off,
                context,
                force_operation,
                settings_profile,
                origin_aliases,
                respect_control_type,
            )
            return

        affected_targets = {entity_id: dict(target)}
        affected_targets.update(
            {
                alias_entity_id: dict(alias_target)
                for alias_entity_id, alias_target in (origin_aliases or {}).items()
            }
        )
        async with coordinator.serialize(
            room_id=self.room_id,
            targets=affected_targets,
            operation="turn_off" if turning_off else "activate",
        ):
            await self._async_apply_target_serialized(
                entity_id,
                target,
                transition,
                turning_off,
                context,
                force_operation,
                settings_profile,
                origin_aliases,
                respect_control_type,
            )

    async def _async_apply_target_serialized(
        self,
        entity_id: str,
        target: Mapping[str, Any],
        transition: float,
        turning_off: bool,
        context: Context,
        force_operation: bool,
        settings_profile: str | None = None,
        origin_aliases: Mapping[str, Mapping[str, Any]] | None = None,
        respect_control_type: bool = True,
    ) -> None:
        """Translate one captured target into a Home Assistant action call."""
        target = (
            self._coerce_target_for_control_type(entity_id, target, settings_profile)
            if respect_control_type
            else dict(target)
        )
        domain = domain_of(entity_id)
        desired = target.get("state", "on")
        if desired == "ignore":
            return

        settings = self._settings_for(entity_id, settings_profile)
        force = (
            force_operation
            or self.config["behavior"].get("force_all", False)
            or settings.get("force", False)
        )
        current = self.hass.states.get(entity_id)
        if not force and desired != "press" and states_match_target(current, target):
            self._device_errors.pop(entity_id, None)
            return

        data: dict[str, Any] = {"entity_id": entity_id}
        service: str
        if domain == "light":
            numeric_attributes = (
                ("brightness_pct", 0.0, 100.0),
                ("color_temp_kelvin", 1000.0, 12000.0),
            )
            for key, minimum, maximum in numeric_attributes:
                if (
                    key in target
                    and self._valid_dynamic_number(target[key], minimum, maximum)
                    is None
                ):
                    self._record_invalid_target(entity_id, f"{key} is out of range")
                    return
            color_specs = (
                ("rgb_color", 3, 0.0, 255.0),
                ("hs_color", 2, 0.0, 360.0),
                ("xy_color", 2, 0.0, 1.0),
            )
            for key, length, minimum, maximum in color_specs:
                if (
                    key in target
                    and self._valid_numeric_sequence(
                        target[key],
                        length=length,
                        minimum=minimum,
                        maximum=maximum,
                    )
                    is None
                ):
                    self._record_invalid_target(entity_id, f"{key} is malformed")
                    return
            if "hs_color" in target:
                saturation = self._valid_dynamic_number(target["hs_color"][1], 0, 100)
                if saturation is None:
                    self._record_invalid_target(
                        entity_id, "hs_color saturation is out of range"
                    )
                    return
            if "effect" in target and not (
                isinstance(target["effect"], str) and target["effect"].strip()
            ):
                self._record_invalid_target(entity_id, "effect is empty or malformed")
                return
            use_native_transition = settings.get("control_as", "auto") != "switch"
            if desired == "off":
                service = "turn_off"
                if transition > 0 and use_native_transition:
                    data["transition"] = transition
            else:
                service = "turn_on"
                for key in (
                    "brightness_pct",
                    "color_temp_kelvin",
                    "rgb_color",
                    "hs_color",
                    "xy_color",
                    "effect",
                ):
                    if key in target:
                        data[key] = target[key]
                if transition > 0 and use_native_transition:
                    data["transition"] = transition
        elif domain == "cover":
            if desired == "position":
                position = self._valid_dynamic_number(target.get("position"), 0, 100)
                if position is None:
                    self._record_invalid_target(
                        entity_id, "cover position is missing or out of range"
                    )
                    return
                if (
                    "tilt_position" in target
                    and self._valid_dynamic_number(target["tilt_position"], 0, 100)
                    is None
                ):
                    self._record_invalid_target(
                        entity_id, "cover tilt position is out of range"
                    )
                    return
                service = "set_cover_position"
                data["position"] = round(position)
            elif desired == "tilt":
                tilt_position = self._valid_dynamic_number(
                    target.get("tilt_position"), 0, 100
                )
                if tilt_position is None:
                    self._record_invalid_target(
                        entity_id, "cover tilt position is missing or out of range"
                    )
                    return
                service = "set_cover_tilt_position"
                data["tilt_position"] = round(tilt_position)
            elif desired in {"closed", "off"}:
                service = "close_cover"
            else:
                service = "open_cover"
        elif domain in {"button", "input_button"}:
            service = "press"
        elif domain == "fan":
            service = "turn_off" if desired == "off" else "turn_on"
            if desired != "off" and "percentage" in target:
                percentage = self._valid_dynamic_number(target["percentage"], 0, 100)
                if percentage is None:
                    self._record_invalid_target(
                        entity_id, "fan percentage is out of range"
                    )
                    return
                data["percentage"] = round(percentage)
        else:
            service = "turn_off" if desired == "off" else "turn_on"

        service_domain = "homeassistant" if domain == "group" else domain

        expectation = self._expect_command(
            entity_id,
            target,
            context,
            transition=(float(data["transition"]) if "transition" in data else 0.0),
            settings_profile=settings_profile,
            respect_control_type=respect_control_type,
        )
        alias_expectations = [
            (
                alias_entity_id,
                self._expect_command(
                    alias_entity_id,
                    alias_target,
                    context,
                    settings_profile=settings_profile,
                ),
            )
            for alias_entity_id, alias_target in (origin_aliases or {}).items()
        ]
        command_succeeded = False
        try:
            await self.hass.services.async_call(
                service_domain,
                service,
                data,
                blocking=True,
                context=context,
            )
            if (
                domain == "cover"
                and desired == "position"
                and "tilt_position" in target
            ):
                tilt_position = self._valid_dynamic_number(
                    target["tilt_position"], 0, 100
                )
                if tilt_position is None:
                    self._record_invalid_target(
                        entity_id, "cover tilt position is out of range"
                    )
                    return
                await self.hass.services.async_call(
                    "cover",
                    "set_cover_tilt_position",
                    {
                        "entity_id": entity_id,
                        "tilt_position": round(tilt_position),
                    },
                    blocking=True,
                    context=context,
                )
            command_succeeded = True
            self._device_errors.pop(entity_id, None)
        except HomeAssistantError as err:
            self._device_errors[entity_id] = f"{type(err).__name__}: {err}"
            _LOGGER.exception(
                "Unable to apply %s target to %s in %s",
                "Turn Off" if turning_off else "Activation",
                entity_id,
                self.name,
            )
            self._notify_and_save()
        finally:
            if not command_succeeded:
                self._command_tracker.discard(
                    owner=self._command_owner,
                    entity_id=entity_id,
                    sequence=expectation,
                )
                for alias_entity_id, alias_sequence in alias_expectations:
                    self._command_tracker.discard(
                        owner=self._command_owner,
                        entity_id=alias_entity_id,
                        sequence=alias_sequence,
                    )

    async def async_stop_transition(self, reason: str = "Transition stopped") -> bool:
        """Stop an active software transition and retain its current device values."""
        async with self._lock:
            if self._transition_task is None:
                self._record_noop(reason, "No transition is running")
                return False
            await self._cancel_transition()
            self.flags.last_reason = reason
            self._notify_and_save()
            return True

    async def async_probe_device(
        self, entity_id: str, *, report_timeout: float = 3.0
    ) -> dict[str, Any]:
        """Issue a reversible device command and record whether HA reports it.

        Hubitat marks a device row when its setup command produces no matching
        report. Binary loads are briefly toggled and restored. Covers make a
        small observable position/tilt move when possible (or toggle their
        state) and then restore their prior state. Stateless buttons have no
        reportable on/off state, so they are recorded as not applicable and
        are never pressed by this setup probe.
        """
        async with self._lock:
            if self._stopping:
                return await self._async_record_device_probe(
                    entity_id,
                    result="unavailable",
                    detail="Room Lighting is unloading",
                )
            if entity_id not in self.config["controlled_entities"]:
                return await self._async_record_device_probe(
                    entity_id,
                    result="unavailable",
                    detail="Entity is not controlled by this room",
                )

            current = self.hass.states.get(entity_id)
            if current is None or current.state in {"unknown", "unavailable"}:
                return await self._async_record_device_probe(
                    entity_id,
                    result="unavailable",
                    detail="Home Assistant has no available state",
                )

            domain = domain_of(entity_id)
            original_target = capture_target(current)
            if domain == "cover":
                probe_target = self._cover_probe_target(original_target)
                restoration = "pending"
            elif domain in {"button", "input_button"}:
                return await self._async_record_device_probe(
                    entity_id,
                    result="not_applicable",
                    detail="Stateless buttons do not expose an on/off report",
                    restoration="not_applicable",
                )
            else:
                probe_target = {"state": "off" if is_on_state(current) else "on"}
                restoration = "pending"

            wait_seconds = self._valid_dynamic_number(report_timeout, 0.01, 30.0) or 3.0
            (
                probe_reported,
                reported_state,
                service_error,
            ) = await self._async_command_and_wait_for_report(
                entity_id,
                probe_target,
                report_timeout=wait_seconds,
            )

            restore_error: str | None = None
            if restoration == "pending":
                (
                    restored,
                    _restored_state,
                    restore_error,
                ) = await self._async_command_and_wait_for_report(
                    entity_id,
                    original_target,
                    report_timeout=wait_seconds,
                    respect_control_type=False,
                )
                if restore_error:
                    restoration = "service_error"
                elif restored:
                    restoration = "success"
                else:
                    restoration = "no_report"

            if service_error:
                result = "service_error"
                detail = service_error
            elif restore_error:
                result = "service_error"
                detail = f"Probe reported, but restoration failed: {restore_error}"
            elif probe_reported:
                result = "success"
                detail = "Expected device report received"
            else:
                result = "no_report"
                detail = "No matching device report before timeout"

            return await self._async_record_device_probe(
                entity_id,
                result=result,
                detail=detail,
                command=str(probe_target.get("state", "on")),
                expected=dict(probe_target),
                reported_state=reported_state,
                restoration=restoration,
                report_timeout_seconds=wait_seconds,
            )

    @staticmethod
    def _cover_probe_target(original: Mapping[str, Any]) -> dict[str, Any]:
        """Return a nearby observable cover target for a reversible probe."""
        target = dict(original)
        if original.get("state") == "position" and "position" in original:
            position = int(original["position"])
            target["position"] = position + 5 if position <= 95 else position - 5
            return target
        if original.get("state") == "tilt" and "tilt_position" in original:
            tilt = int(original["tilt_position"])
            target["tilt_position"] = tilt + 5 if tilt <= 95 else tilt - 5
            return target
        target["state"] = "closed" if original.get("state") == "open" else "open"
        return target

    async def _async_command_and_wait_for_report(
        self,
        entity_id: str,
        target: Mapping[str, Any],
        *,
        report_timeout: float,
        respect_control_type: bool = True,
    ) -> tuple[bool, str | None, str | None]:
        """Send one forced command and wait for a matching state/report event."""
        loop = asyncio.get_running_loop()
        reported: asyncio.Future[State] = loop.create_future()
        expected = (
            self._coerce_target_for_control_type(entity_id, target)
            if respect_control_type
            else dict(target)
        )

        @callback
        def handle_report(event: Event) -> None:
            state: State | None = event.data.get("new_state")
            if state is None or reported.done():
                return
            if states_match_target(state, expected):
                reported.set_result(state)

        unsubscribers = [
            async_track_state_change_event(self.hass, [entity_id], handle_report),
            async_track_state_report_event(self.hass, [entity_id], handle_report),
        ]
        context = self._new_command_context(None)
        try:
            await self._async_apply_target(
                entity_id,
                target,
                0,
                False,
                context,
                True,
                respect_control_type=respect_control_type,
            )
            service_error = self._device_errors.get(entity_id)
            if service_error:
                return False, None, service_error
            try:
                state = await asyncio.wait_for(reported, report_timeout)
            except TimeoutError:
                return False, None, None
            return True, state.state, None
        finally:
            for unsubscribe in unsubscribers:
                unsubscribe()

    async def _async_record_device_probe(
        self,
        entity_id: str,
        *,
        result: str,
        detail: str,
        command: str | None = None,
        expected: Mapping[str, Any] | None = None,
        reported_state: str | None = None,
        restoration: str = "not_attempted",
        report_timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Persist and publish one Hubitat-style device setup result."""
        record = {
            "result": result,
            "tested_at": dt_util.utcnow().isoformat(),
            "command": command,
            "expected": dict(expected) if expected is not None else None,
            "reported_state": reported_state,
            "restoration": restoration,
            "report_timeout_seconds": report_timeout_seconds,
            "detail": detail,
        }
        self._device_probes[entity_id] = record
        self._notify()
        await self._async_save_state()
        return dict(record)

    async def _cancel_transition(self, *, preserve: bool = False) -> None:
        """Cancel and await a running software transition."""
        task = self._transition_task
        if task is None or task is asyncio.current_task():
            return
        saved_state = self._transition_state
        self._transition_task = None
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self._transition_state = saved_state if preserve else None

    async def _async_prepare_conditions(self) -> None:
        """Validate and compile native Home Assistant condition selectors."""
        advanced = self.config["advanced"]
        activation_conditions = list(advanced.get("activation_conditions", []))
        activation_conditions.extend(
            self.config["activation_blockers"].get("custom_conditions", [])
        )
        off_conditions = list(advanced.get("off_conditions", []))
        off_conditions.extend(self.config["off_blockers"].get("custom_conditions", []))
        self._activation_checker = await self._async_compile_conditions(
            activation_conditions, "Activation"
        )
        self._off_checker = await self._async_compile_conditions(
            off_conditions, "Turn Off"
        )

    async def _async_compile_conditions(
        self, configs: list[dict[str, Any]], label: str
    ) -> Any:
        """Compile independent blockers, returning None for an empty list."""
        if not configs:
            return None
        validated = await condition_helper.async_validate_conditions_config(
            self.hass, configs
        )
        # Hubitat presents an OR-list of blockers: any true condition prevents
        # the operation. Compile each selector row independently instead of
        # using Home Assistant's default AND list as an allow-list.
        checkers = []
        for index, config in enumerate(validated):
            checkers.append(
                await condition_helper.async_conditions_from_config(
                    self.hass,
                    [config],
                    _LOGGER,
                    f"{self.name} {label} blocker {index + 1}",
                )
            )
        return checkers

    def _blockers_allow(self, checkers: Any, variables: dict[str, Any] | None) -> bool:
        """Return false when any compiled Hubitat-style blocker is true."""
        if checkers is None:
            return True
        try:
            return not any(
                checker.async_check(variables=variables)
                if hasattr(checker, "async_check")
                else checker(self.hass, variables)
                for checker in checkers
            )
        except HomeAssistantError:
            _LOGGER.exception("Error evaluating blockers for %s", self.name)
            return False

    def _guided_blocker_reason(self, *, turning_off: bool) -> str | None:
        """Return the first active first-class blocker, preserving OR semantics."""
        blockers = self.config["off_blockers" if turning_off else "activation_blockers"]

        for key, expected, label in (
            ("switch_on_entities", True, "a selected switch is on"),
            ("switch_off_entities", False, "a selected switch is off"),
            ("contact_entities", True, "a selected contact is open"),
            ("contact_close_entities", False, "a selected contact is closed"),
        ):
            if any(
                self._state_reports_on(entity_id) is expected
                for entity_id in blockers.get(key, [])
            ):
                return label

        if turning_off and any(
            self._state_reports_on(entity_id) is True
            for entity_id in blockers.get("motion_entities", [])
        ):
            return "a selected motion sensor is active"

        threshold_key = "illuminance_below" if turning_off else "illuminance_above"
        threshold_entity_key = f"{threshold_key}_entity"
        threshold = self._threshold_value(blockers, threshold_key, threshold_entity_key)
        for entity_id in blockers.get("illuminance_entities", []):
            state = self.hass.states.get(entity_id)
            if state is None:
                continue
            matches = self._numeric_matches(
                state.state,
                below=threshold if turning_off else None,
                above=threshold if not turning_off else None,
            )
            if matches:
                return (
                    "illuminance is below the limit"
                    if turning_off
                    else "illuminance is above the limit"
                )

        selected_presence = list(blockers.get("presence_entities", []))
        presence_states = [
            self.hass.states.get(entity_id) for entity_id in selected_presence
        ]
        known_presence = [
            state
            for state in presence_states
            if state is not None and state.state not in {"unknown", "unavailable"}
        ]
        if turning_off and any(
            self._state_is_present(state) for state in known_presence
        ):
            return "someone is home"
        if (
            not turning_off
            and selected_presence
            and len(known_presence) == len(selected_presence)
            and not any(self._state_is_present(state) for state in known_presence)
        ):
            return "no one is home"

        start = blockers.get("time_start")
        end = blockers.get("time_end")
        if start and end and self._time_is_between(str(start), str(end)):
            return "the current time is inside the blocked interval"

        weekdays = set(blockers.get("weekdays") or [])
        if weekdays and dt_util.now().strftime("%a").lower()[:3] in weekdays:
            return "today is a blocked weekday"

        mode_values = set(blockers.get("mode_values") or [])
        mode_entity = self.config.get("mode_entity")
        if mode_values and mode_entity:
            mode_state = self.hass.states.get(mode_entity)
            if mode_state is not None and mode_state.state in mode_values:
                return "the current mode is blocked"

        if not turning_off and blockers.get("manual_off", False):
            if self.flags.manual_off_latched:
                return "the room was manually turned off"
        if turning_off and blockers.get("preexisting_on", False):
            if self._preexisting_on:
                return "a controlled device was already on before Activation"
        if turning_off and blockers.get("stays_pending", False):
            if self._stays_pending_for_blocker():
                return "a stays timer is pending"
        return None

    def _state_reports_on(self, entity_id: str) -> bool | None:
        """Return a strict on/off report without treating unknown as off."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in {"unknown", "unavailable"}:
            return None
        return is_on_state(state)

    @staticmethod
    def _state_is_present(state: State) -> bool:
        """Return whether a presence-like entity reports present."""
        return state.state.lower() in {"home", "on", "present"}

    def _time_is_between(self, start: str, end: str) -> bool:
        """Return whether local wall time is inside a possibly overnight range."""
        start_parts = self._parse_clock(start)
        end_parts = self._parse_clock(end)
        current = dt_util.now().time().replace(tzinfo=None)
        start_time = current.replace(
            hour=start_parts[0], minute=start_parts[1], second=start_parts[2]
        )
        end_time = current.replace(
            hour=end_parts[0], minute=end_parts[1], second=end_parts[2]
        )
        if start_time <= end_time:
            return start_time <= current <= end_time
        return current >= start_time or current <= end_time

    async def _async_attach_advanced_triggers(self) -> None:
        """Attach native Home Assistant triggers for advanced means/latches."""
        advanced = self.config["advanced"]
        activation = self.config["activation"]
        turn_off = self.config["turn_off"]

        async def activation_action(
            variables: dict[str, Any], context: Context | None = None
        ) -> None:
            await self.async_activate(
                reason="advanced Activation trigger",
                context=context,
                source_kind="advanced",
                variables=variables,
            )

        async def off_action(
            variables: dict[str, Any], context: Context | None = None
        ) -> None:
            await self.async_turn_off(
                reason="advanced Turn Off trigger",
                context=context,
                source_kind="advanced",
                variables=variables,
            )

        async def toggle_action(
            _variables: dict[str, Any], context: Context | None = None
        ) -> None:
            await self.async_toggle(
                reason="button trigger toggled the room",
                context=context,
                source_kind="button",
            )

        async def disable_activation(
            _variables: dict[str, Any], _context: Context | None = None
        ) -> None:
            self.flags.activation_disabled = True
            self.flags.last_reason = "Activation disabled by event"
            self._notify_and_save()

        async def enable_activation(
            _variables: dict[str, Any], _context: Context | None = None
        ) -> None:
            self.flags.activation_disabled = False
            self.flags.last_reason = "Activation re-enabled by event"
            self._notify_and_save()

        async def disable_off(
            _variables: dict[str, Any], _context: Context | None = None
        ) -> None:
            self.flags.off_disabled = True
            self.flags.last_reason = "Turn Off disabled by event"
            self._notify_and_save()

        async def enable_off(
            _variables: dict[str, Any], _context: Context | None = None
        ) -> None:
            self.flags.off_disabled = False
            self.flags.last_reason = "Turn Off re-enabled by event"
            self._notify_and_save()

        async def capture_settings(
            _variables: dict[str, Any], _context: Context | None = None
        ) -> None:
            await self.async_capture_profile()

        definitions = (
            (
                "activation_triggers",
                self._as_list(advanced.get("activation_triggers"))
                + self._as_list(activation.get("button_triggers"))
                + self._as_list(activation.get("custom_triggers")),
                activation_action,
            ),
            (
                "off_triggers",
                self._as_list(advanced.get("off_triggers"))
                + self._as_list(turn_off.get("button_triggers"))
                + self._as_list(turn_off.get("custom_triggers")),
                off_action,
            ),
            (
                "toggle_triggers",
                self._as_list(activation.get("toggle_triggers")),
                toggle_action,
            ),
            (
                "disable_activation_triggers",
                advanced.get("disable_activation_triggers") or [],
                disable_activation,
            ),
            (
                "enable_activation_triggers",
                advanced.get("enable_activation_triggers") or [],
                enable_activation,
            ),
            (
                "disable_off_triggers",
                advanced.get("disable_off_triggers") or [],
                disable_off,
            ),
            (
                "enable_off_triggers",
                advanced.get("enable_off_triggers") or [],
                enable_off,
            ),
            (
                "capture_triggers",
                advanced.get("capture_triggers") or [],
                capture_settings,
            ),
        )
        for key, configs, action in definitions:
            if not configs:
                continue
            validated = await trigger_helper.async_validate_trigger_config(
                self.hass, configs
            )
            unsubscribe = await trigger_helper.async_initialize_triggers(
                self.hass,
                validated,
                action,
                DOMAIN,
                f"{self.name} {key}",
                self._trigger_log,
            )
            if unsubscribe is not None:
                self._unsubscribers.append(unsubscribe)

    @staticmethod
    def _trigger_log(level: int, message: str, **kwargs: Any) -> None:
        """Receive trigger helper setup logs."""
        _LOGGER.log(level, message, **kwargs)

    def _attach_state_listener(self) -> None:
        """Subscribe to the union of all guided and observed entities."""
        activation = self.config["activation"]
        turn_off = self.config["turn_off"]
        behavior = self.config["behavior"]
        entity_ids: set[str] = set(self.config["controlled_entities"])
        entity_ids.update(self._dynamic_target_entities())
        entity_ids.update(behavior.get("indicator_entities") or [])
        entity_ids.update(behavior.get("all_off_entities") or [])
        for key in (
            "motion_entities",
            "contact_entities",
            "contact_close_entities",
            "illuminance_entities",
            "switch_on_entities",
            "switch_off_entities",
            "button_entities",
            "toggle_entities",
            "arrival_entities",
            "acceleration_entities",
            "boolean_entities",
            "lock_entities",
            "lock_locked_entities",
        ):
            entity_ids.update(activation.get(key) or [])
        for key in (
            "any_motion_entities",
            "all_motion_entities",
            "any_contact_entities",
            "any_contact_open_entities",
            "all_contact_entities",
            "illuminance_entities",
            "switch_on_entities",
            "switch_off_entities",
            "button_entities",
            "departure_entities",
            "lock_locked_entities",
            "lock_unlocked_entities",
        ):
            entity_ids.update(turn_off.get(key) or [])
        if self.config.get("mode_entity"):
            entity_ids.add(self.config["mode_entity"])
        if elapsed_entity := turn_off.get("elapsed_entity"):
            entity_ids.add(elapsed_entity)
        stop_entities = {
            entity_id
            for entity_id in (
                (self.config.get("scene_transition") or {}).get("stop_entity"),
                behavior.get("off_transition_stop_entity"),
            )
            if entity_id
        }
        entity_ids.update(stop_entities)
        if entity_ids:
            self._unsubscribers.append(
                async_track_state_change_event(
                    self.hass, sorted(entity_ids), self._handle_state_event
                )
            )
        illuminance_entities = set(activation.get("illuminance_entities") or [])
        illuminance_entities.update(turn_off.get("illuminance_entities") or [])
        if illuminance_entities:
            self._unsubscribers.append(
                async_track_state_report_event(
                    self.hass,
                    sorted(illuminance_entities),
                    self._handle_state_report_event,
                )
            )

    def _attach_time_listeners(self) -> None:
        """Attach guided activation/off times and profile-period boundaries."""
        for section, callback_factory in (
            (
                self.config["activation"],
                lambda: self._create_task(
                    self.async_activate(
                        reason="scheduled Activation", source_kind="time"
                    ),
                    f"{DOMAIN} scheduled Activation for {self.name}",
                ),
            ),
            (
                self.config["turn_off"],
                lambda: self._create_task(
                    self.async_turn_off(
                        reason="scheduled Turn Off", source_kind="time"
                    ),
                    f"{DOMAIN} scheduled Turn Off for {self.name}",
                ),
            ),
        ):
            schedules = (
                ("time", "time_event", "sun_offset", set(), False),
                (
                    "day_time",
                    "day_time_event",
                    "day_sun_offset",
                    set(section.get("weekdays") or []),
                    True,
                ),
            )
            for (
                time_key,
                event_key,
                offset_key,
                weekdays,
                requires_weekdays,
            ) in schedules:
                if requires_weekdays and not weekdays:
                    # Hubitat's day-specific schedule is disabled until at
                    # least one day is selected; an empty set is not daily.
                    continue

                def allowed_today(days: set[str] = weekdays) -> bool:
                    return not days or dt_util.now().strftime("%a").lower()[:3] in days

                time_event = section.get(event_key, "time")
                if time_event in {"sunrise", "sunset"}:

                    @callback
                    def solar_scheduled(
                        factory: Callable[[], Any] = callback_factory,
                        day_check: Callable[[], bool] = allowed_today,
                    ) -> None:
                        if day_check():
                            factory()

                    tracker = (
                        async_track_sunrise
                        if time_event == "sunrise"
                        else async_track_sunset
                    )
                    self._unsubscribers.append(
                        tracker(
                            self.hass,
                            solar_scheduled,
                            timedelta(seconds=float(section.get(offset_key, 0) or 0)),
                        )
                    )
                    continue

                for value in self._as_list(section.get(time_key)):
                    parsed = self._parse_clock(value)

                    @callback
                    def scheduled(
                        _now: datetime,
                        factory: Callable[[], Any] = callback_factory,
                        day_check: Callable[[], bool] = allowed_today,
                    ) -> None:
                        if day_check():
                            factory()

                    self._unsubscribers.append(
                        async_track_time_change(
                            self.hass,
                            scheduled,
                            hour=parsed[0],
                            minute=parsed[1],
                            second=parsed[2],
                        )
                    )

        if self.config.get("profile_strategy") == "period":
            tracked_boundaries: set[tuple[Any, ...]] = set()
            for period in self.config.get("periods", []):
                start_event = str(period.get(CONF_PERIOD_START_EVENT, "time")).lower()
                offset = float(period.get(CONF_PERIOD_START_OFFSET, 0) or 0)

                @callback
                def period_boundary(_now: datetime | None = None) -> None:
                    self._create_task(
                        self._async_profile_changed(self._resolve_profile()),
                        f"{DOMAIN} period change for {self.name}",
                    )

                if start_event in {"sunrise", "sunset"}:
                    key = (start_event, offset)
                    if key in tracked_boundaries:
                        continue
                    tracked_boundaries.add(key)
                    tracker = (
                        async_track_sunrise
                        if start_event == "sunrise"
                        else async_track_sunset
                    )
                    self._unsubscribers.append(
                        tracker(
                            self.hass,
                            period_boundary,
                            timedelta(seconds=offset),
                        )
                    )
                    continue

                parsed = self._parse_clock(period.get("start"))
                effective_seconds = (
                    round(parsed[0] * 3600 + parsed[1] * 60 + parsed[2] + offset)
                    % 86400
                )
                effective_hour, remainder = divmod(effective_seconds, 3600)
                effective_minute, effective_second = divmod(remainder, 60)
                key = (
                    "time",
                    effective_hour,
                    effective_minute,
                    effective_second,
                )
                if key in tracked_boundaries:
                    continue
                tracked_boundaries.add(key)
                self._unsubscribers.append(
                    async_track_time_change(
                        self.hass,
                        period_boundary,
                        hour=effective_hour,
                        minute=effective_minute,
                        second=effective_second,
                    )
                )

    @callback
    def _handle_state_event(self, event: Event) -> None:
        """Route a relevant state change into the async reducer."""
        self._create_task(
            self._async_handle_state_event(event),
            f"{DOMAIN} state event for {self.name}",
        )

    @callback
    def _handle_state_report_event(self, event: Event) -> None:
        """Process unchanged illuminance reports like Hubitat attribute events."""
        self._create_task(
            self._async_handle_illuminance_report(event),
            f"{DOMAIN} illuminance report for {self.name}",
        )

    async def _async_handle_illuminance_report(self, event: Event) -> None:
        """Evaluate every matching lux report, not only threshold crossings."""
        entity_id: str = event.data["entity_id"]
        state: State | None = event.data.get("new_state")
        if state is None or self._is_internal_event(state):
            return
        activation = self.config["activation"]
        turn_off = self.config["turn_off"]
        if entity_id in activation.get(
            "illuminance_entities", []
        ) and self._numeric_matches(
            state.state,
            below=self._threshold_value(
                activation, "illuminance_below", "illuminance_below_entity"
            ),
        ):
            await self.async_activate(
                reason=f"{entity_id} illuminance report is low",
                context=state.context,
                source_kind="illuminance",
            )
        if entity_id in turn_off.get(
            "illuminance_entities", []
        ) and self._numeric_matches(
            state.state,
            above=self._threshold_value(
                turn_off, "illuminance_above", "illuminance_above_entity"
            ),
        ):
            await self.async_turn_off(
                reason=f"{entity_id} illuminance report is high",
                context=state.context,
                source_kind="illuminance",
            )

    async def _async_handle_state_event(self, event: Event) -> None:
        """Process controlled-device, profile, guided activation, and off events."""
        entity_id: str = event.data["entity_id"]
        old: State | None = event.data.get("old_state")
        new: State | None = event.data.get("new_state")
        if new is None:
            return
        internal = self._is_internal_event(new)

        transition_kind = (self._transition_state or {}).get("kind")
        matching_stop = (
            entity_id == (self.config.get("scene_transition") or {}).get("stop_entity")
            and transition_kind == "scene"
        ) or (
            entity_id == self.config["behavior"].get("off_transition_stop_entity")
            and transition_kind == "off_preset"
        )
        if matching_stop and self._became_on(old, new) and not internal:
            await self.async_stop_transition(f"{entity_id} stopped the transition")
            return

        if entity_id in self.config["controlled_entities"] and not internal:
            if self._transition_task is not None:
                await self.async_stop_transition(
                    f"{entity_id} was manually changed during the transition"
                )
            self._handle_external_control_change(entity_id, old, new)

        if entity_id in (self.config["behavior"].get("all_off_entities") or []):
            if self._reconcile_all_off():
                # This reducer can return early for internal or unavailable
                # reports.  Persist the reconciliation at the mutation point.
                self._notify_and_save()

        if internal:
            self._notify()
            return

        if entity_id == self.config.get("mode_entity"):
            new_profile = self._resolve_profile()
            if new_profile != self.flags.active_profile:
                await self._async_profile_changed(new_profile)

        if new.state in {"unknown", "unavailable"}:
            if entity_id in set(
                self.config["turn_off"].get("all_motion_entities", [])
            ) | set(self.config["turn_off"].get("all_contact_entities", [])):
                self._update_stays_timers()
            self._notify()
            return

        activation = self.config["activation"]
        turn_off = self.config["turn_off"]
        old_value = old.state if old is not None else None
        new_value = new.state

        if (
            entity_id in activation.get("toggle_entities", [])
            and old_value != new_value
        ):
            await self.async_toggle(
                reason=f"{entity_id} button toggle",
                context=new.context,
                source_kind="button",
            )
            return

        activation_reason: str | None = None
        activation_kind = "guided"
        if entity_id in activation.get("motion_entities", []) and self._became_on(
            old, new
        ):
            activation_reason = f"{entity_id} became active"
            activation_kind = "motion"
        elif entity_id in activation.get("contact_entities", []) and self._became_on(
            old, new
        ):
            activation_reason = f"{entity_id} opened"
            activation_kind = "contact"
        elif entity_id in activation.get(
            "contact_close_entities", []
        ) and self._became_off(old, new):
            activation_reason = f"{entity_id} closed"
            activation_kind = "contact"
        elif (
            entity_id in activation.get("switch_on_entities", [])
            and self._became_on(old, new)
            and (
                not activation.get("switch_on_physical_only", False)
                or self._is_probably_physical(new)
            )
        ):
            activation_reason = f"{entity_id} turned on"
            activation_kind = "switch"
        elif (
            entity_id in activation.get("switch_off_entities", [])
            and self._became_off(old, new)
            and (
                not activation.get("switch_off_physical_only", False)
                or self._is_probably_physical(new)
            )
        ):
            activation_reason = f"{entity_id} turned off"
            activation_kind = "switch"
        elif (
            entity_id in activation.get("button_entities", [])
            and old_value != new_value
        ):
            activation_reason = f"{entity_id} was pressed"
            activation_kind = "button"
        elif entity_id in activation.get(
            "arrival_entities", []
        ) and self._became_present(old, new):
            activation_reason = f"{entity_id} arrived"
            activation_kind = "presence"
        elif entity_id in activation.get(
            "acceleration_entities", []
        ) and self._became_on(old, new):
            activation_reason = f"{entity_id} acceleration active"
        elif entity_id in activation.get("boolean_entities", []) and self._became_on(
            old, new
        ):
            activation_reason = f"{entity_id} became true"
        elif entity_id in activation.get(
            "lock_entities", []
        ) and self._became_state_from_known_other(old, new, "unlocked"):
            activation_reason = f"{entity_id} unlocked"
            activation_kind = "lock"
        elif entity_id in activation.get(
            "lock_locked_entities", []
        ) and self._became_state_from_known_other(old, new, "locked"):
            activation_reason = f"{entity_id} locked"
            activation_kind = "lock"
        elif (
            entity_id == self.config.get("mode_entity")
            and new_value in activation.get("mode_values", [])
            and old_value != new_value
        ):
            activation_reason = f"mode became {new_value}"
            activation_kind = "mode"
        elif entity_id in activation.get("illuminance_entities", []):
            if self._numeric_matches(
                new_value,
                below=self._threshold_value(
                    activation, "illuminance_below", "illuminance_below_entity"
                ),
            ):
                activation_reason = f"{entity_id} illuminance is low"
                activation_kind = "illuminance"

        if activation_reason is not None:
            await self.async_activate(
                reason=activation_reason,
                context=new.context,
                source_entity=entity_id,
                source_kind=activation_kind,
            )

        if entity_id in turn_off.get("any_motion_entities", []) and self._became_off(
            old, new
        ):
            await self.async_turn_off(
                reason=f"{entity_id} became inactive",
                context=new.context,
                source_kind="motion_any",
            )
        if entity_id in turn_off.get("any_contact_entities", []) and self._became_off(
            old, new
        ):
            await self.async_turn_off(
                reason=f"{entity_id} closed",
                context=new.context,
                source_kind="contact_any",
            )
        if entity_id in turn_off.get(
            "any_contact_open_entities", []
        ) and self._became_on_from_known_off(old, new):
            await self.async_turn_off(
                reason=f"{entity_id} opened",
                context=new.context,
                source_kind="contact_any",
            )
        if (
            entity_id in turn_off.get("switch_on_entities", [])
            and self._became_on(old, new)
            and (
                not turn_off.get("switch_on_physical_only", False)
                or self._is_probably_physical(new)
            )
        ):
            await self.async_turn_off(
                reason=f"{entity_id} turned on",
                context=new.context,
                source_kind="switch",
            )
        if (
            entity_id in turn_off.get("switch_off_entities", [])
            and self._became_off(old, new)
            and (
                not turn_off.get("switch_off_physical_only", False)
                or self._is_probably_physical(new)
            )
        ):
            await self.async_turn_off(
                reason=f"{entity_id} turned off",
                context=new.context,
                source_kind="switch",
            )
        if entity_id in turn_off.get("button_entities", []) and old_value != new_value:
            await self.async_turn_off(
                reason=f"{entity_id} was pressed",
                context=new.context,
                source_kind="button",
            )
        if (
            entity_id in turn_off.get("departure_entities", [])
            and self._became_absent(old, new)
            and self._all_absent(turn_off.get("departure_entities", []))
        ):
            await self.async_turn_off(
                reason="everyone left",
                context=new.context,
                source_kind="presence",
            )
        if entity_id in turn_off.get(
            "lock_locked_entities", []
        ) and self._became_state_from_known_other(old, new, "locked"):
            await self.async_turn_off(
                reason=f"{entity_id} locked",
                context=new.context,
                source_kind="lock",
            )
        if entity_id in turn_off.get(
            "lock_unlocked_entities", []
        ) and self._became_state_from_known_other(old, new, "unlocked"):
            await self.async_turn_off(
                reason=f"{entity_id} unlocked",
                context=new.context,
                source_kind="lock",
            )
        if (
            entity_id == self.config.get("mode_entity")
            and new_value in turn_off.get("mode_values", [])
            and old_value != new_value
        ):
            await self.async_turn_off(
                reason=f"mode became {new_value}",
                context=new.context,
                source_kind="mode",
            )
        if entity_id in turn_off.get(
            "illuminance_entities", []
        ) and self._numeric_matches(
            new_value,
            above=self._threshold_value(
                turn_off, "illuminance_above", "illuminance_above_entity"
            ),
        ):
            await self.async_turn_off(
                reason=f"{entity_id} illuminance is high",
                context=new.context,
                source_kind="illuminance",
            )
        if entity_id in set(turn_off.get("all_motion_entities", [])) | set(
            turn_off.get("all_contact_entities", [])
        ):
            self._update_stays_timers()
        self._notify()

    def _handle_external_control_change(
        self, entity_id: str, old: State | None, new: State
    ) -> None:
        """Maintain manual-off and level-change latches."""
        if new.state in {"unknown", "unavailable"}:
            return
        behavior = self.config["behavior"]
        if behavior.get("manual_off_lockout", False) or self.config[
            "activation_blockers"
        ].get("manual_off", False):
            if self.flags.activated and is_on_state(old) and not is_on_state(new):
                self.flags.manual_off_latched = True
                self.flags.last_reason = f"{entity_id} was manually turned off"
            elif self._became_on_from_known_off(old, new):
                # A level/color report while a light remains on is not a
                # manual-on event and must not clear this latch.
                self.flags.manual_off_latched = False

        if (
            behavior.get("manual_level_override", False)
            and self.flags.activated
            and old is not None
            and domain_of(entity_id) == "light"
            and is_on_state(new)
            and old.attributes.get("brightness") != new.attributes.get("brightness")
            and new.attributes.get("brightness") is not None
            and (
                not behavior.get("manual_level_physical_only", False)
                or self._is_probably_physical(new)
            )
        ):
            settings = self._settings_for(entity_id, self.active_profile)
            configured = self._coerce_target_for_control_type(
                entity_id,
                self._activation_target_for_entity(self.active_profile, entity_id),
                self.active_profile,
            )
            expected_pct = (
                self._valid_dynamic_number(configured["brightness_pct"], 0, 100)
                if settings.get("activate", True) and "brightness_pct" in configured
                else None
            )
            observed_brightness = self._valid_dynamic_number(
                new.attributes["brightness"], 0, 255
            )
            # Hubitat latches only for a level event different from the
            # original Activation level.  Once latched, returning to that
            # level does not clear it; a qualifying all-off event does.
            if (
                observed_brightness is not None
                and expected_pct is not None
                and abs(observed_brightness * 100 / 255 - expected_pct) > 2
            ):
                self.flags.level_override_latched = True
                self.flags.last_reason = f"{entity_id} was manually adjusted"

        reset_entities = behavior.get("all_off_entities") or []
        reset_condition_met = (
            self._all_off(reset_entities)
            if reset_entities
            else self._all_controlled_off()
        )
        if reset_condition_met:
            self.flags.level_override_latched = False
        self._notify_and_save()

    async def _async_profile_changed(self, new_profile: str) -> None:
        """Update the selected profile and optionally adjust active lights."""
        if new_profile == PROFILE_TRANSITION_SOURCE:
            new_profile = "default"
        if self._stopping or new_profile == self.flags.active_profile:
            return
        self.flags.active_profile = new_profile
        self.flags.last_reason = f"Profile changed to {new_profile}"
        if self.config["behavior"].get("manual_off_reset_on_profile_change", False):
            self.flags.manual_off_latched = False
        self._update_stays_timers()
        if self.config["behavior"].get(
            "adjust_on_profile_change", False
        ) and self._profile_has_activation_devices(new_profile):
            async with self._lock:
                if (
                    not self._stopping
                    and self.flags.activated
                    and self.flags.activation_allowed()
                    and self._guided_blocker_reason(turning_off=False) is None
                    and self._blockers_allow(self._activation_checker, None)
                ):
                    await self._cancel_transition()
                    await self._async_execute_activation(
                        reason=f"Adjusted for profile {new_profile}",
                        transition=None,
                        context=None,
                        source_entity=None,
                        genuine_transition=False,
                        force_operation=True,
                        adjustment=True,
                    )
        self._notify_and_save()

    def _update_stays_timers(self) -> None:
        """Start, cancel, or retime aggregate motion/contact stay deadlines.

        Each condition's stay interval begins when that condition first becomes
        ready.  In wait-for-both mode the combined Turn Off is due only after
        both independently measured intervals have completed.  Keeping the
        start instants separate also lets a profile change recalculate an
        in-flight deadline instead of silently retaining the old duration.
        """
        if self.active_profile == PROFILE_MODE_INACTIVE:
            self._cancel_pending_stays()
            self._notify_and_save()
            return

        turn_off = self.config["turn_off"]
        motion_entities = (
            turn_off.get("all_motion_entities", [])
            if self._stay_enabled("motion")
            else []
        )
        contact_entities = (
            turn_off.get("all_contact_entities", [])
            if self._stay_enabled("contact")
            else []
        )
        motion_ready = bool(motion_entities) and self._all_off(motion_entities)
        contact_ready = bool(contact_entities) and self._all_off(contact_entities)
        wait_both = self.config["behavior"].get("wait_for_both", False)

        now = dt_util.utcnow()
        for kind, ready in (
            ("motion", motion_ready),
            ("contact", contact_ready),
        ):
            if ready:
                self._stay_started_at.setdefault(kind, now)
            else:
                self._stay_started_at.pop(kind, None)

        if wait_both and motion_entities and contact_entities:
            self._cancel_timer("stay_motion")
            self._cancel_timer("stay_contact")
            if motion_ready and contact_ready:
                deadline = max(
                    self._stay_started_at["motion"]
                    + timedelta(seconds=self._stay_seconds("motion")),
                    self._stay_started_at["contact"]
                    + timedelta(seconds=self._stay_seconds("contact")),
                )
                self._schedule_stay("stay_both", deadline, "combined_stay")
            else:
                self._cancel_timer("stay_both")
            self._notify_and_save()
            return

        self._cancel_timer("stay_both")
        if motion_ready:
            self._schedule_stay(
                "stay_motion",
                self._stay_started_at["motion"]
                + timedelta(seconds=self._stay_seconds("motion")),
                "motion_stay",
            )
        else:
            self._cancel_timer("stay_motion")
        if contact_ready:
            self._schedule_stay(
                "stay_contact",
                self._stay_started_at["contact"]
                + timedelta(seconds=self._stay_seconds("contact")),
                "contact_stay",
            )
        else:
            self._cancel_timer("stay_contact")
        self._notify_and_save()

    def _schedule_stay(self, name: str, deadline: datetime, source: str) -> None:
        """Schedule one stay deadline without resetting an unchanged interval."""
        existing = self._deadlines.get(name)
        if existing is not None and abs((existing - deadline).total_seconds()) < 0.05:
            return
        self._schedule(
            name,
            max(0.0, (deadline - dt_util.utcnow()).total_seconds()),
            lambda: self._async_stay_due(source),
            source,
            payload={
                "motion_started_at": (
                    self._stay_started_at.get("motion").isoformat()
                    if self._stay_started_at.get("motion")
                    else None
                ),
                "contact_started_at": (
                    self._stay_started_at.get("contact").isoformat()
                    if self._stay_started_at.get("contact")
                    else None
                ),
            },
        )

    async def _async_stay_due(self, source: str) -> None:
        """Recheck current sensor truth, then consume one stay interval."""
        async with self._lock:
            if self._stopping or not self._timer_execution_is_current():
                return
            turn_off = self.config["turn_off"]
            motion_ready = self._all_off(turn_off.get("all_motion_entities", []))
            contact_ready = self._all_off(turn_off.get("all_contact_entities", []))
            ready = {
                "motion_stay": motion_ready,
                "contact_stay": contact_ready,
                "combined_stay": motion_ready and contact_ready,
            }[source]
            if not ready:
                self._update_stays_timers()
                self._record_noop(
                    "Stay deadline reached",
                    "Current sensor state no longer permits Turn Off",
                )
                return
            if source == "combined_stay":
                self._stay_started_at.clear()
            elif source == "motion_stay":
                self._stay_started_at.pop("motion", None)
            elif source == "contact_stay":
                self._stay_started_at.pop("contact", None)
            reasons = {
                "motion_stay": "all motion stayed inactive",
                "contact_stay": "all contacts stayed closed",
                "combined_stay": "motion inactive and contacts closed long enough",
            }
            await self._async_turn_off_locked(
                reason=reasons[source],
                force=False,
                transition=None,
                context=None,
                source_kind=source,
                variables=None,
            )

    def _cancel_pending_stays(self) -> None:
        """Cancel accepted pending stay work after a fresh Activation event."""
        for name in ("stay_motion", "stay_contact", "stay_both"):
            self._cancel_timer(name)
        self._stay_started_at.clear()

    def _stay_seconds(self, kind: str) -> float:
        """Resolve a profile-specific or room-wide stays duration."""
        profile = self.config["profiles"].get(self.active_profile, {})
        key = f"{kind}_stay_seconds"
        return (
            self._valid_dynamic_number(
                profile.get(key, self.config["turn_off"].get(key, 60)) or 0,
                0,
                float("inf"),
            )
            or 0.0
        )

    def _stay_enabled(self, kind: str) -> bool:
        """Resolve whether a stays-based Turn Off participates in this profile."""
        profile = self.config["profiles"].get(self.active_profile, {})
        return bool(profile.get(f"{kind}_stay_enabled", True))

    def _refresh_elapsed_timer(self, context: Context | None) -> None:
        """Start or refresh elapsed Turn Off from first/last activation event."""
        turn_off = self.config["turn_off"]
        seconds = float(turn_off.get("elapsed_seconds", 0) or 0)
        if entity_id := turn_off.get("elapsed_entity"):
            state = self.hass.states.get(entity_id)
            try:
                seconds = float(state.state) if state is not None else 0
            except (TypeError, ValueError):
                seconds = 0
            if turn_off.get("elapsed_entity_unit", "seconds") == "minutes":
                seconds *= 60
        if not isfinite(seconds) or seconds <= 0:
            self._cancel_timer("elapsed_off")
            return
        if turn_off.get("elapsed_from", "last") == "first" and self._timer_is_pending(
            "elapsed_off"
        ):
            return
        self._schedule(
            "elapsed_off",
            seconds,
            lambda: self.async_turn_off(
                reason="elapsed time reached",
                context=context,
                source_kind="elapsed",
            ),
            "elapsed",
            payload={},
        )

    def _schedule(
        self,
        name: str,
        seconds: float,
        action: AsyncAction,
        source: str,
        *,
        replace: bool = True,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        """Schedule one named action and track its deadline."""
        if not isfinite(seconds):
            _LOGGER.warning(
                "Ignoring non-finite %s timer duration for %s", name, self.name
            )
            return
        if name in self._timers:
            if not replace:
                return
            self._cancel_timer(name)
        generation = self._timer_generations.get(name, 0) + 1
        self._timer_generations[name] = generation
        self._deadlines[name] = dt_util.utcnow() + timedelta(seconds=max(0.0, seconds))
        self._timer_sources[name] = source
        self._timer_payloads[name] = dict(payload or {})
        if seconds <= 0:
            self._create_task(
                self._async_run_timer_action(name, generation, action),
                f"{DOMAIN} {name} for {self.name}",
                eager_start=False,
            )
            return

        @callback
        def run(_now: datetime) -> None:
            if self._stopping or self._timer_generations.get(name) != generation:
                return
            self._timers.pop(name, None)
            # Keep the absolute deadline and payload until the dequeued reducer
            # commits. An unload can then persist and replay a due callback that
            # was waiting for the operation lock instead of silently losing it.
            self._create_task(
                self._async_run_timer_action(name, generation, action),
                f"{DOMAIN} {name} for {self.name}",
                eager_start=False,
            )
            self._notify()

        self._timers[name] = async_call_later(self.hass, seconds, run)
        self._notify()

    async def _async_run_timer_action(
        self,
        name: str,
        generation: int,
        action: AsyncAction,
    ) -> None:
        """Execute only the still-current generation of a dequeued timer."""
        if self._timer_generations.get(name) != generation or self._stopping:
            return
        execution = (name, generation)
        self._running_timer_actions.add(execution)
        context_token = self._timer_execution.set((name, generation))
        try:
            await action()
        finally:
            if self._timer_generations.get(name) == generation and not self._stopping:
                self._timer_generations.pop(name, None)
                self._deadlines.pop(name, None)
                self._timer_sources.pop(name, None)
                self._timer_payloads.pop(name, None)
                self._notify_and_save()
            self._timer_execution.reset(context_token)
            self._running_timer_actions.discard(execution)

    def _timer_execution_is_current(self) -> bool:
        """Recheck a dequeued timer token from inside the operation lock."""
        execution = self._timer_execution.get()
        return (
            execution is None
            or self._timer_generations.get(execution[0]) == execution[1]
        )

    def _timer_is_pending(self, name: str) -> bool:
        """Return whether the current generation is scheduled or executing."""
        generation = self._timer_generations.get(name)
        return generation is not None and (
            name in self._timers
            or name in self._deadlines
            or (name, generation) in self._running_timer_actions
        )

    def _restore_timers(self, stored: Mapping[str, Any]) -> None:
        """Resume persisted deadlines without replaying completed commands."""
        now = dt_util.utcnow()
        for name, raw in stored.items():
            if not isinstance(raw, Mapping):
                continue
            if name in {"stay_motion", "stay_contact", "stay_both"}:
                # Stay deadlines are rebuilt from the persisted start instant
                # only after current sensor truth is reconciled in async_start.
                continue
            deadline = dt_util.parse_datetime(str(raw.get("deadline", "")))
            if deadline is None:
                continue
            action = self._restored_timer_action(name, raw.get("payload") or {})
            if action is None:
                continue
            remaining = max(0.0, (deadline - now).total_seconds())
            self._schedule(
                name,
                remaining,
                action,
                str(raw.get("source", name)),
                payload=raw.get("payload") or {},
            )

    def _restore_transition(self, raw: Any) -> None:
        """Resume a persisted software transition from its absolute timeline."""
        if not isinstance(raw, Mapping):
            return
        if raw.get("config_signature") != self._config_signature():
            self.flags.last_reason = (
                "Persisted transition discarded because room configuration changed"
            )
            self._notify_and_save()
            return
        stored_profile = str(raw.get("profile") or self.active_profile)
        settings_profile = str(raw.get("settings_profile") or stored_profile)
        if (
            stored_profile == PROFILE_TRANSITION_SOURCE
            or settings_profile == PROFILE_TRANSITION_SOURCE
            or stored_profile != self.active_profile
            or settings_profile != self.active_profile
        ):
            self.flags.last_reason = (
                "Persisted transition discarded because the active profile changed"
            )
            self._notify_and_save()
            return
        started_at = dt_util.parse_datetime(str(raw.get("started_at", "")))
        try:
            duration = float(raw.get("duration", 0) or 0)
            interval = max(float(raw.get("interval", 1) or 1), 0.1)
            post_transition_grace = max(
                0.0, float(raw.get("post_transition_grace", 0) or 0)
            )
        except (TypeError, ValueError):
            return
        targets = raw.get("targets")
        starts = raw.get("starts")
        turning_off = bool(raw.get("turning_off", False))
        section = self.config["turn_off" if turning_off else "activation"]
        do_not_key = "do_not_turn_off" if turning_off else "do_not_activate"
        if section.get(do_not_key, False):
            self.flags.last_reason = (
                "Persisted transition discarded by current room configuration"
            )
            self._notify_and_save()
            return
        if (
            started_at is None
            or not all(
                isfinite(value) for value in (duration, interval, post_transition_grace)
            )
            or duration <= 0
            or not isinstance(targets, Mapping)
            or not isinstance(starts, Mapping)
        ):
            return
        participation_key = "turn_off" if turning_off else "activate"
        eligible = {
            entity_id
            for entity_id in self.config["controlled_entities"]
            if self._settings_for(entity_id, settings_profile).get(
                participation_key, True
            )
        }
        filtered_targets = {
            str(entity_id): self._coerce_target_for_control_type(
                str(entity_id), target, settings_profile
            )
            for entity_id, target in targets.items()
            if entity_id in eligible and isinstance(target, Mapping)
        }
        filtered_starts = {
            entity_id: self._coerce_target_for_control_type(
                entity_id, start, settings_profile
            )
            for entity_id in filtered_targets
            if isinstance((start := starts.get(entity_id)), Mapping)
        }
        if not filtered_targets or set(filtered_starts) != set(filtered_targets):
            self.flags.last_reason = (
                "Persisted transition discarded because its members are no longer valid"
            )
            self._notify_and_save()
            return
        self._transition_state = {
            "targets": filtered_targets,
            "starts": filtered_starts,
            "started_at": started_at.isoformat(),
            "duration": duration,
            "interval": interval,
            "turning_off": turning_off,
            "force_operation": bool(raw.get("force_operation", True)),
            "kind": str(
                raw.get("kind")
                or ("off_preset" if raw.get("turning_off") else "activation")
            ),
            "post_transition_grace": post_transition_grace,
            "bypass_runtime_latches": bool(raw.get("bypass_runtime_latches", False)),
            "config_signature": str(raw["config_signature"]),
            "profile": stored_profile,
            "settings_profile": settings_profile,
        }
        if not self._transition_continuation_allowed(
            self._transition_state["turning_off"],
            bypass_runtime_latches=self._transition_state["bypass_runtime_latches"],
        ):
            self._transition_state = None
            return
        self._transition_task = self._create_task(
            self._async_stepped_transition(
                self._transition_state["targets"],
                self._transition_state["starts"],
                started_at,
                duration,
                interval,
                self._transition_state["turning_off"],
                None,
                self._transition_state["force_operation"],
                self._transition_state["post_transition_grace"],
                self._transition_state["bypass_runtime_latches"],
                self._transition_state["settings_profile"],
            ),
            f"{DOMAIN} restored transition for {self.name}",
            eager_start=False,
        )

    def _restored_timer_action(
        self, name: str, payload: Mapping[str, Any]
    ) -> AsyncAction | None:
        """Reconstruct a persisted timer callback from its durable payload."""
        if name == "activation_delay":
            command_target = payload.get("command_target") or None
            return lambda: self._async_delayed_activation(
                str(payload.get("reason", "restored delayed Activation")),
                payload.get("transition"),
                None,
                payload.get("source_entity"),
                command_target,
                str(payload.get("source_kind", "restored")),
            )
        if name == "off_delay":
            return lambda: self._async_delayed_turn_off(
                str(payload.get("reason", "restored delayed Turn Off")),
                payload.get("transition"),
                None,
                str(payload.get("source_kind", "restored")),
            )
        if name == "grace_off":
            return lambda: self._async_final_hard_off(None)
        if name == "stay_motion":
            return lambda: self._async_stay_due("motion_stay")
        if name == "stay_contact":
            return lambda: self._async_stay_due("contact_stay")
        if name == "stay_both":
            return lambda: self._async_stay_due("combined_stay")
        if name == "elapsed_off":
            return lambda: self.async_turn_off(
                reason="elapsed time reached",
                source_kind="elapsed",
            )
        return None

    @callback
    def _cancel_timer(self, name: str) -> None:
        """Cancel one named timer."""
        execution = self._timer_execution.get()
        consuming_self = (
            execution is not None and execution[0] == name and name not in self._timers
        )
        if not consuming_self:
            self._timer_generations[name] = self._timer_generations.get(name, 0) + 1
        if cancel := self._timers.pop(name, None):
            cancel()
        self._deadlines.pop(name, None)
        self._timer_sources.pop(name, None)
        self._timer_payloads.pop(name, None)

    def _resolve_profile(self) -> str:
        """Resolve mode or time-period profile against current HA state."""
        mode_value = None
        if mode_entity := self.config.get("mode_entity"):
            state = self.hass.states.get(mode_entity)
            if state is not None and state.state not in {"unknown", "unavailable"}:
                mode_value = state.state
            elif self.config.get("profile_strategy") == "mode":
                return PROFILE_MODE_INACTIVE
        resolved = resolve_profile(
            self.config,
            dt_util.now(),
            mode_value,
            self._solar_period_start,
        )
        return "default" if resolved == PROFILE_TRANSITION_SOURCE else resolved

    def _solar_period_start(self, day: date, event: str) -> datetime | None:
        """Return one real solar event for period-profile resolution."""
        return get_astral_event_date(self.hass, event, day)

    def _all_activation_targets_set(self) -> bool:
        """Return whether all Act rows match the current profile target."""
        checked = False
        for entity_id in self.config["controlled_entities"]:
            settings = self._settings_for(entity_id)
            if not settings.get("activate", True):
                continue
            checked = True
            if not states_match_target(
                self.hass.states.get(entity_id),
                self._coerce_target_for_control_type(
                    entity_id,
                    self._activation_target_for_entity(self.active_profile, entity_id),
                ),
            ):
                return False
        return checked

    def _all_controlled_off(self) -> bool:
        """Return true only when every available Off row is currently off."""
        entity_ids = [
            entity_id
            for entity_id in self.config["controlled_entities"]
            if self._settings_for(entity_id).get("turn_off", True)
            and domain_of(entity_id) not in {"button", "input_button"}
        ]
        return bool(entity_ids) and self._all_off(entity_ids)

    def _reconcile_all_off(self) -> bool:
        """Use explicit all-off indicator entities to clear logical Activation."""
        activation_transition = (
            self._transition_state
            and not self._transition_state.get("turning_off", False)
        )
        if activation_transition or self._timer_is_pending("activation_delay"):
            # Activation transitions intentionally begin while members may all
            # still report off. A delayed Activation is likewise accepted work
            # whose elapsed timer must survive until its command is resolved.
            return False
        entity_ids = self.config["behavior"].get("all_off_entities") or []
        if entity_ids and self._all_off(entity_ids):
            changed = bool(
                self.flags.activated
                or self.flags.level_override_latched
                or self._timer_is_pending("elapsed_off")
            )
            if not changed:
                return False
            self.flags.activated = False
            self.flags.level_override_latched = False
            self.flags.last_reason = "All-off indicator entities are off"
            self._cancel_timer("elapsed_off")
            return True
        return False

    def _all_off(self, entity_ids: Iterable[str]) -> bool:
        """Return true when every entity exists, is available, and is not on."""
        seen = False
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in {"unknown", "unavailable"}:
                return False
            seen = True
            if is_on_state(state):
                return False
        return seen

    def _all_absent(self, entity_ids: Iterable[str]) -> bool:
        """Return true when every selected presence entity is absent."""
        seen = False
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in {"unknown", "unavailable"}:
                return False
            seen = True
            if state.state in {"home", "on", "present"}:
                return False
        return seen

    @staticmethod
    def _became_on(old: State | None, new: State) -> bool:
        """Return whether an entity transitioned into an active state."""
        return is_on_state(new) and not is_on_state(old)

    @staticmethod
    def _became_on_from_known_off(old: State | None, new: State) -> bool:
        """Return true only for a known inactive-to-active transition."""
        return (
            old is not None
            and old.state not in {"unknown", "unavailable"}
            and not is_on_state(old)
            and is_on_state(new)
        )

    @staticmethod
    def _became_state_from_known_other(
        old: State | None, new: State, target: str
    ) -> bool:
        """Return true only for a known transition into an exact state."""
        return (
            old is not None
            and old.state not in {"unknown", "unavailable"}
            and new.state == target
            and old.state != target
        )

    @staticmethod
    def _became_off(old: State | None, new: State) -> bool:
        """Return whether an entity transitioned out of an active state."""
        return (
            new.state not in {"unknown", "unavailable"}
            and is_on_state(old)
            and not is_on_state(new)
        )

    @staticmethod
    def _became_present(old: State | None, new: State) -> bool:
        """Return whether presence changed from away to present."""
        old_present = old is not None and old.state in {"home", "on", "present"}
        return new.state in {"home", "on", "present"} and not old_present

    @staticmethod
    def _became_absent(old: State | None, new: State) -> bool:
        """Return whether presence changed from present to a known absent state."""
        return (
            old is not None
            and old.state.lower() in {"home", "on", "present"}
            and new.state.lower()
            not in {"home", "on", "present", "unknown", "unavailable"}
        )

    @staticmethod
    def _is_probably_physical(state: State) -> bool:
        """Best-effort HA equivalent of Hubitat's physical event origin."""
        return state.context.user_id is None and state.context.parent_id is None

    @staticmethod
    def _numeric_matches(value: str, *, below: Any = None, above: Any = None) -> bool:
        """Safely evaluate a numeric report against optional bounds."""
        if below is None and above is None:
            return False
        try:
            number = float(value)
        except (TypeError, ValueError):
            return False
        if not isfinite(number):
            return False
        try:
            if below is not None:
                below_value = float(below)
                if not isfinite(below_value) or number >= below_value:
                    return False
            if above is not None:
                above_value = float(above)
                if not isfinite(above_value) or number <= above_value:
                    return False
        except (TypeError, ValueError):
            return False
        return True

    def _threshold_value(
        self, section: Mapping[str, Any], value_key: str, entity_key: str
    ) -> Any:
        """Resolve a numeric threshold from a helper entity or fixed fallback."""
        if entity_id := section.get(entity_key):
            state = self.hass.states.get(entity_id)
            if state is not None and state.state not in {"unknown", "unavailable"}:
                try:
                    value = float(state.state)
                except (TypeError, ValueError):
                    pass
                else:
                    if isfinite(value):
                        return value
        return section.get(value_key)

    @staticmethod
    def _parse_clock(value: str) -> tuple[int, int, int]:
        """Parse an HA time selector result."""
        parts = [int(part) for part in str(value).split(":")]
        while len(parts) < 3:
            parts.append(0)
        return parts[0], parts[1], parts[2]

    @staticmethod
    def _as_list(value: Any) -> list[Any]:
        """Normalize a scalar/list selector result."""
        if value is None or value == "":
            return []
        return value if isinstance(value, list) else [value]

    def _create_task(
        self,
        target: Coroutine[Any, Any, Any],
        name: str,
        *,
        eager_start: bool = True,
    ) -> asyncio.Task[Any] | None:
        """Create a config-entry-owned task and retain it for deterministic unload."""
        if self._stopping:
            target.close()
            return None
        if creator := getattr(self.entry, "async_create_task", None):
            if eager_start:
                task = creator(self.hass, target, name)
            else:
                try:
                    task = creator(self.hass, target, name, eager_start=False)
                except TypeError:
                    # Compatibility with lightweight test/future owner shims;
                    # current Home Assistant ConfigEntry accepts eager_start.
                    task = creator(self.hass, target, name)
        else:
            task = self.hass.async_create_task(target, name, eager_start=eager_start)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _new_command_context(self, parent: Context | None) -> Context:
        """Create a traceable child context for entity-scoped command tracking."""
        return Context(
            user_id=parent.user_id if parent else None,
            parent_id=parent.id if parent else None,
        )

    def _expect_command(
        self,
        entity_id: str,
        target: Mapping[str, Any],
        context: Context,
        *,
        transition: float = 0,
        settings_profile: str | None = None,
        respect_control_type: bool = True,
    ) -> int:
        """Register the latest entity command and its contextless fallback target."""
        desired = target.get("state", "on")
        domain = domain_of(entity_id)
        target_matchable = domain not in {"button", "input_button"} and desired not in {
            "ignore",
            "press",
        }
        start_target: dict[str, Any] | None = None
        current = self.hass.states.get(entity_id)
        if (
            target_matchable
            and current is not None
            and current.state not in {"unknown", "unavailable"}
        ):
            captured = capture_target(current)
            start_target = (
                self._coerce_target_for_control_type(
                    entity_id, captured, settings_profile
                )
                if respect_control_type
                else captured
            )
        return self._command_tracker.expect(
            owner=self._command_owner,
            entity_id=entity_id,
            target=target,
            start_target=start_target,
            context=context,
            transition_seconds=max(0.0, transition),
            target_matchable=target_matchable,
        )

    def _is_internal_event(self, state: State) -> bool:
        """Identify state events caused by any Room Lighting controller."""
        return self._command_tracker.is_internal(state)

    def _record_noop(self, reason: str, detail: str) -> None:
        """Record why a trigger intentionally caused no commands."""
        self.flags.last_reason = f"{reason}: {detail}"
        self._notify_and_save()

    @callback
    def _notify(self) -> None:
        """Notify runtime entities without I/O."""
        for listener in tuple(self._listeners):
            listener()

    @callback
    def _notify_and_save(self) -> None:
        """Notify entities and schedule persistent state storage."""
        self._notify()
        if self._started:
            self._store.async_delay_save(self._storage_payload, 1)

    @callback
    def _storage_payload(self) -> dict[str, Any]:
        """Build the JSON-serializable persistent state payload."""
        return {
            "runtime_revision": self.config.get("import_metadata", {}).get(
                "runtime_revision"
            ),
            "flags": self.flags.as_dict(),
            "prior_snapshot": self._prior_snapshot,
            "preexisting_on": sorted(self._preexisting_on),
            "stay_started_at": {
                kind: started_at.isoformat()
                for kind, started_at in self._stay_started_at.items()
            },
            "device_errors": dict(self._device_errors),
            "device_probes": {
                entity_id: dict(result)
                for entity_id, result in self._device_probes.items()
            },
            "transition": self._transition_state,
            "timers": {
                name: {
                    "deadline": deadline.isoformat(),
                    "source": self._timer_sources.get(name, name),
                    "payload": self._timer_payloads.get(name, {}),
                }
                for name, deadline in self._deadlines.items()
            },
        }

    async def _async_save_state(self) -> None:
        """Persist logical state and latches."""
        await self._store.async_save(self._storage_payload())

"""Pure configuration and state helpers for Room Lighting.

This module deliberately has no Home Assistant imports.  The runtime adapter can
therefore be tested without booting a Home Assistant instance.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from math import isfinite
from typing import Any, Protocol

WEEKDAYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
PERIOD_START_EVENTS: tuple[str, ...] = ("time", "sunrise", "sunset")
PERIOD_OFFSET_LIMIT_SECONDS = 86400.0
PROFILE_MODE_INACTIVE = "__mode_inactive__"

SolarResolver = Callable[[date, str], datetime | None]


class StateLike(Protocol):
    """The subset of a Home Assistant State used by this module."""

    entity_id: str
    state: str
    attributes: Mapping[str, Any]


DEFAULT_CONFIG: dict[str, Any] = {
    "name": "Room lights",
    "area_id": None,
    "controlled_entities": [],
    "device_settings": {},
    "activation": {
        "motion_entities": [],
        "contact_entities": [],
        "contact_close_entities": [],
        "illuminance_entities": [],
        "illuminance_below": 50.0,
        "illuminance_below_entity": None,
        "switch_on_entities": [],
        "switch_on_physical_only": False,
        "switch_off_entities": [],
        "switch_off_physical_only": False,
        "button_entities": [],
        "button_triggers": [],
        "toggle_entities": [],
        "toggle_triggers": [],
        "arrival_entities": [],
        "acceleration_entities": [],
        "boolean_entities": [],
        "mode_values": [],
        "time": None,
        "time_event": "time",
        "sun_offset": 0.0,
        "day_time": None,
        "day_time_event": "time",
        "day_sun_offset": 0.0,
        "weekdays": [],
        "lock_entities": [],
        "lock_locked_entities": [],
        "custom_triggers": [],
        "do_not_activate": False,
    },
    "turn_off": {
        "any_motion_entities": [],
        "all_motion_entities": [],
        "motion_stay_seconds": 60.0,
        "any_contact_entities": [],
        "any_contact_open_entities": [],
        "all_contact_entities": [],
        "contact_stay_seconds": 60.0,
        "illuminance_entities": [],
        "illuminance_above": 100.0,
        "illuminance_above_entity": None,
        "switch_on_entities": [],
        "switch_on_physical_only": False,
        "switch_off_entities": [],
        "switch_off_physical_only": False,
        "button_entities": [],
        "button_triggers": [],
        "departure_entities": [],
        "lock_locked_entities": [],
        "lock_unlocked_entities": [],
        "mode_values": [],
        "time": None,
        "time_event": "time",
        "sun_offset": 0.0,
        "day_time": None,
        "day_time_event": "time",
        "day_sun_offset": 0.0,
        "weekdays": [],
        "elapsed_seconds": 0.0,
        "elapsed_from": "last",
        "elapsed_entity": None,
        "elapsed_entity_unit": "seconds",
        "custom_triggers": [],
        "do_not_turn_off": False,
    },
    "behavior": {
        "activation_delay": 0.0,
        "off_delay": 0.0,
        "fade_seconds": 0.0,
        "use_transition_for_activation": False,
        "transition_mode": "native",
        "transition_seconds": 0.0,
        "transition_interval": 1.0,
        "off_transition_seconds": 0.0,
        "off_transition_interval": 1.0,
        "off_transition_stop_entity": None,
        "off_method": "off",
        "activate_even_if_partial": False,
        "turn_off_even_if_partial": False,
        "activate_only_triggering_switch": False,
        "force_all": False,
        "manual_off_lockout": False,
        "manual_off_reset_on_profile_change": False,
        "manual_level_override": False,
        "manual_level_physical_only": False,
        "wait_for_both": False,
        "block_while_stays_pending": False,
        "preserve_preexisting_on": False,
        "adjust_on_profile_change": False,
        "indicator": "last_command",
        "indicator_entities": [],
        "all_off_entities": [],
        "grace_seconds": 0.0,
        "activator_ignore_activation_conditions": False,
        "activator_ignore_off_conditions": False,
        "activator_group_on": False,
        "zigbee_group_entity": None,
        "zigbee_group_members": [],
        "create_activator": False,
        "create_capture_device": False,
        "activator_name": None,
        "activator_type": "bulb",
    },
    "advanced": {
        "activation_conditions": [],
        "off_conditions": [],
        "activation_triggers": [],
        "off_triggers": [],
        "disable_activation_triggers": [],
        "enable_activation_triggers": [],
        "disable_off_triggers": [],
        "enable_off_triggers": [],
        "capture_triggers": [],
    },
    "activation_blockers": {
        "switch_on_entities": [],
        "switch_off_entities": [],
        "contact_entities": [],
        "contact_close_entities": [],
        "illuminance_entities": [],
        "illuminance_above": None,
        "illuminance_above_entity": None,
        "presence_entities": [],
        "time_start": None,
        "time_end": None,
        "weekdays": [],
        "mode_values": [],
        "manual_off": False,
        "custom_conditions": [],
    },
    "off_blockers": {
        "switch_on_entities": [],
        "switch_off_entities": [],
        "contact_entities": [],
        "contact_close_entities": [],
        "motion_entities": [],
        "illuminance_entities": [],
        "illuminance_below": None,
        "illuminance_below_entity": None,
        "presence_entities": [],
        "time_start": None,
        "time_end": None,
        "weekdays": [],
        "mode_values": [],
        "preexisting_on": False,
        "stays_pending": False,
        "custom_conditions": [],
    },
    "profile_strategy": "default",
    "mode_entity": None,
    "mode_profiles": {},
    "day_groups": {},
    "periods": [],
    "scene_transition": {
        "enabled": False,
        "from_profile": "hubitat_transition_source",
        # Hubitat captures one source table (T) and transitions toward the
        # normal Activation table selected when the event runs.
        "to_profile": "active",
        "duration": 0.0,
        "interval": 5.0,
        "stop_entity": None,
    },
    "import_metadata": {},
    "profiles": {
        "default": {
            "name": "Default",
            "activation_targets": {},
            "off_targets": {},
        }
    },
}


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Merge nested mappings while replacing lists and scalar values."""
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = deepcopy(value)
    return base


def _normalize_activation_target_references(target: dict[str, Any]) -> None:
    """Normalize optional numeric-entity references on an Activation target."""
    for key in ("brightness_pct_entity", "color_temp_kelvin_entity"):
        value = target.get(key)
        if isinstance(value, str) and (entity_id := value.strip()):
            target[key] = entity_id
        else:
            target.pop(key, None)


def normalize_config(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a complete, independent configuration dictionary."""
    raw_transition = raw.get("scene_transition") if isinstance(raw, Mapping) else None
    legacy_transition_is_noncanonical = bool(
        isinstance(raw_transition, Mapping)
        and (
            (
                "from_profile" in raw_transition
                and raw_transition.get("from_profile") != "hubitat_transition_source"
            )
            or (
                "to_profile" in raw_transition
                and raw_transition.get("to_profile") != "active"
            )
        )
    )
    config = _deep_merge(deepcopy(DEFAULT_CONFIG), raw or {})
    controlled = list(dict.fromkeys(config.get("controlled_entities", [])))
    config["controlled_entities"] = controlled

    settings = config.setdefault("device_settings", {})
    for entity_id in controlled:
        row = settings.setdefault(
            entity_id,
            {
                "activate": True,
                "turn_off": True,
                "force": False,
                "control_as": "auto",
                "target": {"state": "on"},
            },
        )
        row.setdefault("activate", True)
        row.setdefault("turn_off", True)
        row.setdefault("force", False)
        row.setdefault("control_as", "auto")
        row.setdefault("target", {"state": "on"})
        target = row.get("target")
        if isinstance(target, dict):
            _normalize_activation_target_references(target)
    for entity_id in list(settings):
        if entity_id not in controlled:
            del settings[entity_id]

    profiles = config.setdefault("profiles", {})
    profiles.setdefault(
        "default",
        {"name": "Default", "activation_targets": {}, "off_targets": {}},
    )
    for profile in profiles.values():
        profile.setdefault("activation_targets", {})
        profile.setdefault("off_targets", {})
        profile.setdefault("device_settings", {})
        activation_targets = profile.get("activation_targets")
        if isinstance(activation_targets, dict):
            for target in activation_targets.values():
                if isinstance(target, dict):
                    _normalize_activation_target_references(target)

    # Hubitat's captured transition source table T is storage-only.  It must
    # never become a normal mode-selected profile, even for configurations
    # authored by older development builds.
    transition_source_key = "hubitat_transition_source"
    raw_mode_profiles = config.get("mode_profiles")
    if isinstance(raw_mode_profiles, Mapping):
        config["mode_profiles"] = {
            str(mode): str(profile_key)
            for mode, profile_key in raw_mode_profiles.items()
            if str(mode)
            and profile_key is not None
            and str(profile_key) not in {transition_source_key, PROFILE_MODE_INACTIVE}
        }
    else:
        config["mode_profiles"] = {}

    # Day groups are an integration-owned, deliberately small schema.  Keep
    # stable IDs separate from display names so a rename never breaks period
    # references.  Older configurations had only inline period weekdays; an
    # empty reference list makes that legacy representation explicit without
    # changing its behavior.
    raw_day_groups = config.get("day_groups")
    day_groups: dict[str, dict[str, Any]] = {}
    if isinstance(raw_day_groups, Mapping):
        for raw_key, raw_group in raw_day_groups.items():
            if not isinstance(raw_group, Mapping):
                continue
            key = str(raw_key).strip()
            if not key:
                continue
            weekdays = list(
                dict.fromkeys(
                    str(day)
                    for day in raw_group.get("weekdays", [])
                    if str(day) in WEEKDAYS
                )
            )
            name = str(raw_group.get("name") or key).strip() or key
            day_groups[key] = {
                "name": name,
                "weekdays": weekdays,
            }
    config["day_groups"] = day_groups

    normalized_periods: list[dict[str, Any]] = []
    for raw_period in config.get("periods") or []:
        if not isinstance(raw_period, Mapping):
            continue
        period = deepcopy(dict(raw_period))
        raw_references = period.get("day_group_ids", [])
        if isinstance(raw_references, str):
            raw_references = [raw_references]
        if not isinstance(raw_references, (list, tuple, set)):
            raw_references = []
        period["day_group_ids"] = list(
            dict.fromkeys(
                str(reference).strip()
                for reference in raw_references
                if str(reference).strip()
            )
        )
        start_event = str(period.get("start_event", "time")).strip().lower()
        period["start_event"] = (
            start_event if start_event in PERIOD_START_EVENTS else "time"
        )
        try:
            start_offset = float(period.get("start_offset_seconds", 0) or 0)
        except (TypeError, ValueError):
            start_offset = 0.0
        if (
            not isfinite(start_offset)
            or abs(start_offset) > PERIOD_OFFSET_LIMIT_SECONDS
        ):
            start_offset = 0.0
        period["start_offset_seconds"] = float(round(start_offset))
        if period.get("profile") == transition_source_key:
            period["profile"] = "default"
        normalized_periods.append(period)
    config["periods"] = normalized_periods

    # Create Transition has one reserved captured source and always resolves
    # its destination from the normal active profile at event time.  Arbitrary
    # source profiles saved by old builds are not equivalent, so keep the
    # feature disabled until a real T table exists.
    transition = config.setdefault("scene_transition", {})
    transition["from_profile"] = transition_source_key
    transition["to_profile"] = "active"
    source_profile = profiles.get(transition_source_key)
    source_targets = (
        source_profile.get("activation_targets")
        if isinstance(source_profile, Mapping)
        else None
    )
    valid_source_targets = (
        [
            entity_id
            for entity_id, target in source_targets.items()
            if entity_id in controlled
            and entity_id.partition(".")[0] not in {"button", "input_button"}
            and isinstance(target, Mapping)
            and target.get("state", "on") not in {"ignore", "press"}
        ]
        if isinstance(source_targets, Mapping)
        else []
    )
    if legacy_transition_is_noncanonical or not valid_source_targets:
        transition["enabled"] = False
    return config


def domain_of(entity_id: str) -> str:
    """Return an entity ID's domain."""
    return entity_id.partition(".")[0]


def _finite_float(value: Any) -> float | None:
    """Return a finite number, rejecting booleans and malformed state attributes."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def _values_within(current: Any, expected: Any, tolerance: float) -> bool:
    """Compare two scalar state values without accepting NaN or infinity."""
    current_number = _finite_float(current)
    expected_number = _finite_float(expected)
    return (
        current_number is not None
        and expected_number is not None
        and abs(current_number - expected_number) <= tolerance
    )


def _sequences_within(
    current: Any,
    expected: Any,
    *,
    length: int,
    tolerance: float,
) -> bool:
    """Compare fixed-length numeric color tuples conservatively."""
    if not isinstance(current, (list, tuple)) or not isinstance(
        expected, (list, tuple)
    ):
        return False
    if len(current) != length or len(expected) != length:
        return False
    return all(
        _values_within(actual, wanted, tolerance)
        for actual, wanted in zip(current, expected, strict=True)
    )


def is_on_state(state: StateLike | None) -> bool:
    """Return whether a state represents an active/on device."""
    if state is None or state.state in {"unknown", "unavailable"}:
        return False
    if state.state in {"on", "open", "opening", "home", "playing", "active"}:
        return True
    if domain_of(state.entity_id) == "cover":
        position = _finite_float(state.attributes.get("current_position"))
        return position is not None and position > 0
    return False


def capture_target(state: StateLike) -> dict[str, Any]:
    """Capture the actionable portion of an entity state."""
    domain = domain_of(state.entity_id)
    attributes = state.attributes

    if domain == "light":
        if state.state != "on":
            return {"state": "off"}
        target: dict[str, Any] = {"state": "on"}
        brightness = _finite_float(attributes.get("brightness"))
        if brightness is not None and 0 <= brightness <= 255:
            target["brightness_pct"] = round(brightness * 100 / 255, 1)
        kelvin = _finite_float(attributes.get("color_temp_kelvin"))
        # Home Assistant light service calls accept one color descriptor at a
        # time. Prefer the descriptor matching the active color mode instead
        # of capturing mutually exclusive RGB and color-temperature fields.
        color_mode = attributes.get("color_mode")
        rgb = attributes.get("rgb_color")
        captured_rgb: list[int] | None = None
        if isinstance(rgb, (list, tuple)) and len(rgb) == 3:
            rgb_numbers = [_finite_float(part) for part in rgb]
            if all(part is not None and 0 <= part <= 255 for part in rgb_numbers):
                captured_rgb = [round(part) for part in rgb_numbers if part is not None]
        valid_kelvin = kelvin is not None and kelvin > 0
        if color_mode in {"color_temp", "color_temp_kelvin"} and valid_kelvin:
            target["color_temp_kelvin"] = round(kelvin)
        elif captured_rgb is not None:
            target["rgb_color"] = captured_rgb
        elif valid_kelvin:
            target["color_temp_kelvin"] = round(kelvin)
        effect = attributes.get("effect")
        if effect and effect != "None":
            target["effect"] = effect
        return target

    if domain == "cover":
        position = _finite_float(attributes.get("current_position"))
        tilt_position = _finite_float(attributes.get("current_tilt_position"))
        if position is not None and not 0 <= position <= 100:
            position = None
        if tilt_position is not None and not 0 <= tilt_position <= 100:
            tilt_position = None
        if tilt_position is not None and position is None:
            return {"state": "tilt", "tilt_position": round(tilt_position)}
        if position is not None:
            target = {"state": "position", "position": round(position)}
            if tilt_position is not None:
                target["tilt_position"] = round(tilt_position)
            return target
        return {"state": "open" if state.state == "open" else "closed"}

    if domain == "fan":
        target = {"state": "on" if state.state == "on" else "off"}
        percentage = _finite_float(attributes.get("percentage"))
        if state.state == "on" and percentage is not None and 0 <= percentage <= 100:
            target["percentage"] = round(percentage)
        return target

    if domain in {"button", "input_button"}:
        return {"state": "press"}

    return {"state": "on" if is_on_state(state) else "off"}


def default_off_target(entity_id: str) -> dict[str, Any]:
    """Return the normal Room Lighting off target for an entity."""
    domain = domain_of(entity_id)
    if domain == "cover":
        return {"state": "closed"}
    if domain in {"button", "input_button"}:
        return {"state": "ignore"}
    return {"state": "off"}


def target_for_entity(
    config: Mapping[str, Any],
    profile_key: str,
    entity_id: str,
    *,
    turning_off: bool,
) -> dict[str, Any]:
    """Resolve a profile override and then the device's base target."""
    profiles = config.get("profiles", {})
    profile = profiles.get(profile_key) or profiles.get("default", {})
    target_key = "off_targets" if turning_off else "activation_targets"
    if entity_id in profile.get(target_key, {}):
        return deepcopy(profile[target_key][entity_id])
    settings = config.get("device_settings", {}).get(entity_id, {})
    if turning_off:
        return deepcopy(settings.get("off_target") or default_off_target(entity_id))
    return deepcopy(settings.get("target") or {"state": "on"})


def settings_for_entity(
    config: Mapping[str, Any], profile_key: str, entity_id: str
) -> dict[str, Any]:
    """Resolve per-profile Act/Off/Force overrides over the base device row."""
    settings = deepcopy(config.get("device_settings", {}).get(entity_id, {}))
    profiles = config.get("profiles", {})
    if profile_key == PROFILE_MODE_INACTIVE or (
        profile_key != "default" and profile_key not in profiles
    ):
        settings.update({"activate": False, "turn_off": False, "force": False})
        return settings
    profile = profiles.get(profile_key) or profiles.get("default", {})
    settings.update(profile.get("device_settings", {}).get(entity_id, {}))
    return settings


def states_match_target(
    state: StateLike | None,
    target: Mapping[str, Any],
    *,
    brightness_tolerance: float = 2.0,
    color_tolerance: float = 4.0,
) -> bool:
    """Return whether a Home Assistant state is effectively at a target."""
    if state is None or state.state in {"unknown", "unavailable"}:
        return False
    desired = target.get("state", "on")
    if desired == "ignore":
        return True
    if desired == "press":
        return True
    if (
        domain_of(state.entity_id) == "cover"
        and state.state in {"opening", "closing"}
        and desired in {"on", "off", "open", "closed"}
    ):
        return False
    if desired == "off":
        return not is_on_state(state)
    if desired == "closed":
        return state.state == "closed" or (
            state.attributes.get("current_position") == 0
        )
    if desired == "open":
        return state.state == "open"
    if desired == "position":
        current = state.attributes.get("current_position")
        if not _values_within(current, target.get("position"), 1):
            return False
        desired_tilt = target.get("tilt_position")
        if desired_tilt is None:
            return True
        current_tilt = state.attributes.get("current_tilt_position")
        return _values_within(current_tilt, desired_tilt, 1)
    if desired == "tilt":
        current = state.attributes.get("current_tilt_position")
        return _values_within(current, target.get("tilt_position"), 1)
    if not is_on_state(state):
        return False

    if "brightness_pct" in target:
        brightness = state.attributes.get("brightness")
        brightness_number = _finite_float(brightness)
        target_brightness = _finite_float(target["brightness_pct"])
        if brightness_number is None or target_brightness is None:
            return False
        current_pct = brightness_number * 100 / 255
        if abs(current_pct - target_brightness) > brightness_tolerance:
            return False
    if "color_temp_kelvin" in target:
        kelvin = state.attributes.get("color_temp_kelvin")
        if not _values_within(kelvin, target["color_temp_kelvin"], 25):
            return False
    if "rgb_color" in target:
        rgb = state.attributes.get("rgb_color")
        if not _sequences_within(
            rgb, target["rgb_color"], length=3, tolerance=color_tolerance
        ):
            return False
    if "hs_color" in target:
        hs = state.attributes.get("hs_color")
        if not _sequences_within(
            hs, target["hs_color"], length=2, tolerance=color_tolerance
        ):
            return False
    if "xy_color" in target:
        xy = state.attributes.get("xy_color")
        if not _sequences_within(xy, target["xy_color"], length=2, tolerance=0.01):
            return False
    if "effect" in target and state.attributes.get("effect") != target["effect"]:
        return False
    if "percentage" in target:
        percentage = state.attributes.get("percentage")
        if not _values_within(percentage, target["percentage"], 1):
            return False
    return True


def _parse_time(value: str) -> time:
    """Parse HH:MM or HH:MM:SS."""
    parts = [int(part) for part in value.split(":")]
    while len(parts) < 3:
        parts.append(0)
    return time(parts[0], parts[1], parts[2])


def effective_period_weekdays(
    config: Mapping[str, Any], period: Mapping[str, Any]
) -> tuple[str, ...]:
    """Resolve named day groups plus backward-compatible inline weekdays.

    Named groups and inline weekdays are intentionally additive.  This lets an
    old inline period keep working while the user incrementally assigns shared
    groups, and it lets one period reference more than one reusable group.
    A period with no named references retains the legacy behavior where a
    missing or empty weekday list means every day.
    """
    references = period.get("day_group_ids") or []
    if isinstance(references, str):
        references = [references]
    inline = period.get("weekdays") or []
    if isinstance(inline, str):
        inline = [inline]

    resolved: list[str] = []
    day_groups = config.get("day_groups") or {}
    if isinstance(day_groups, Mapping):
        for reference in references:
            group = day_groups.get(str(reference))
            if not isinstance(group, Mapping):
                continue
            for weekday in group.get("weekdays") or []:
                if weekday in WEEKDAYS and weekday not in resolved:
                    resolved.append(weekday)
    for weekday in inline:
        if weekday in WEEKDAYS and weekday not in resolved:
            resolved.append(weekday)

    # Explicit but invalid legacy values must not broaden into an all-days
    # schedule.  Only a genuinely missing/empty legacy list keeps the original
    # all-days default.
    if resolved or references or inline:
        return tuple(resolved)
    return tuple(WEEKDAYS)


def _datetime_exists(value: datetime) -> bool:
    """Return whether an aware local wall time exists across a DST transition."""
    if value.tzinfo is None:
        return True
    return value == value.astimezone(UTC).astimezone(value.tzinfo)


def _datetime_ambiguous(value: datetime) -> bool:
    """Return whether a local wall time occurs in both DST folds."""
    if value.tzinfo is None or not _datetime_exists(value):
        return False
    other_fold = value.replace(fold=not value.fold)
    return _datetime_exists(other_fold) and value.utcoffset() != other_fold.utcoffset()


def _datetime_order_key(value: datetime) -> float:
    """Return an absolute ordering key for aware values and a wall key otherwise."""
    if value.tzinfo is not None:
        return value.timestamp()
    return (value - datetime(1970, 1, 1)).total_seconds()


def period_start_datetimes(
    period: Mapping[str, Any],
    day: date,
    local_tz: tzinfo | None,
    solar_resolver: SolarResolver | None = None,
) -> tuple[datetime, ...]:
    """Resolve one scheduled day's period boundary.

    ``start`` remains the fixed local-clock key used by every legacy period.
    ``start_event`` selects ``time``, ``sunrise``, or ``sunset`` and
    ``start_offset_seconds`` applies a signed offset. Fixed-clock offsets are
    wall-clock offsets; nonexistent DST wall times are skipped and repeated
    wall times return both folds, matching Home Assistant's time tracker.
    """
    start_event = str(period.get("start_event", "time")).strip().lower()
    if start_event not in PERIOD_START_EVENTS:
        start_event = "time"
    try:
        offset = float(period.get("start_offset_seconds", 0) or 0)
    except (TypeError, ValueError):
        offset = 0.0
    if not isfinite(offset) or abs(offset) > PERIOD_OFFSET_LIMIT_SECONDS:
        offset = 0.0

    if start_event in {"sunrise", "sunset"}:
        if solar_resolver is None:
            return ()
        start = solar_resolver(day, start_event)
        if start is None:
            return ()
        start += timedelta(seconds=offset)
        if local_tz is None:
            if start.tzinfo is not None:
                start = start.replace(tzinfo=None)
        elif start.tzinfo is None:
            start = start.replace(tzinfo=local_tz)
        else:
            start = start.astimezone(local_tz)
        return (start,)

    try:
        start_time = _parse_time(str(period["start"]))
    except (KeyError, TypeError, ValueError):
        return ()
    # Apply a fixed offset before attaching the zone. This intentionally keeps
    # it a local wall-clock schedule, the same contract as
    # async_track_time_change.
    local_wall = datetime.combine(day, start_time) + timedelta(seconds=offset)
    start = local_wall.replace(tzinfo=local_tz, fold=0)
    if not _datetime_exists(start):
        return ()
    if _datetime_ambiguous(start):
        return (start, start.replace(fold=1))
    return (start,)


def active_period_profile(
    config: Mapping[str, Any],
    now: datetime,
    solar_resolver: SolarResolver | None = None,
) -> str:
    """Resolve the latest time/solar period, including weekly and DST wrap."""
    periods = config.get("periods") or []
    candidates: list[tuple[float, str]] = []
    now_key = _datetime_order_key(now)
    # A day-group may intentionally have no start on the current or previous
    # day. Retain the most recent matching weekly period instead of dropping
    # to Default after 24 hours. Tomorrow is also inspected because a negative
    # offset can move that scheduled day's boundary into the current day.
    for day_offset in range(1, -9, -1):
        day = now.date() + timedelta(days=day_offset)
        weekday = day.strftime("%a").lower()[:3]
        for period in periods:
            days = effective_period_weekdays(config, period)
            if weekday not in days:
                continue
            for start in period_start_datetimes(
                period, day, now.tzinfo, solar_resolver
            ):
                start_key = _datetime_order_key(start)
                if start_key <= now_key:
                    candidates.append(
                        (start_key, str(period.get("profile", "default")))
                    )
    if not candidates:
        return "default"
    return max(candidates, key=lambda item: item[0])[1]


def resolve_profile(
    config: Mapping[str, Any],
    now: datetime,
    mode_value: str | None = None,
    solar_resolver: SolarResolver | None = None,
) -> str:
    """Resolve the current activation profile."""
    strategy = config.get("profile_strategy", "default")
    if strategy == "mode":
        resolved = config.get("mode_profiles", {}).get(mode_value)
        if (
            mode_value is None
            or not isinstance(resolved, str)
            or resolved not in config.get("profiles", {})
        ):
            return PROFILE_MODE_INACTIVE
    elif strategy == "period":
        resolved = active_period_profile(config, now, solar_resolver)
    else:
        resolved = "default"
    return "default" if resolved == "hubitat_transition_source" else resolved


def interpolate_target(
    start: Mapping[str, Any], target: Mapping[str, Any], ratio: float
) -> dict[str, Any]:
    """Interpolate the numeric light fields used by stepped transitions."""
    ratio = max(0.0, min(1.0, ratio))
    result = deepcopy(dict(target))
    for key in (
        "brightness_pct",
        "color_temp_kelvin",
        "percentage",
        "position",
        "tilt_position",
    ):
        if key not in target:
            continue
        start_value = float(start.get(key, target[key]))
        value = start_value + (float(target[key]) - start_value) * ratio
        result[key] = round(value, 1) if key == "brightness_pct" else round(value)
    if "rgb_color" in target:
        start_rgb = start.get("rgb_color", target["rgb_color"])
        result["rgb_color"] = [
            round(float(old) + (float(new) - float(old)) * ratio)
            for old, new in zip(start_rgb, target["rgb_color"], strict=False)
        ]
    if ratio < 1.0 and target.get("state") == "off":
        result["state"] = "on"
    return result


@dataclass(slots=True)
class RuntimeFlags:
    """Persistent and diagnostic state for one room."""

    paused: bool = False
    activated: bool = False
    activation_disabled: bool = False
    off_disabled: bool = False
    manual_off_latched: bool = False
    level_override_latched: bool = False
    activator_active: bool = False
    activator_brightness: int | None = None
    activator_color_mode: str | None = None
    activator_color_temp_kelvin: int | None = None
    activator_rgb_color: list[int] | None = None
    activator_hs_color: list[float] | None = None
    activator_xy_color: list[float] | None = None
    activator_effect: str | None = None
    activator_position: int | None = None
    activator_tilt_position: int | None = None
    last_reason: str | None = None
    last_command: str | None = None
    active_profile: str = "default"

    def as_dict(self) -> dict[str, Any]:
        """Return JSON-serializable state."""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> RuntimeFlags:
        """Restore known fields while ignoring future/old keys."""
        if not raw:
            return cls()
        known = cls.__dataclass_fields__
        return cls(**{key: raw[key] for key in known if key in raw})

    def activation_allowed(
        self, *, force: bool = False, ignore_manual_off: bool = False
    ) -> bool:
        """Return whether activation is permitted by runtime latches."""
        return force or (
            not self.paused
            and not self.activation_disabled
            and (ignore_manual_off or not self.manual_off_latched)
        )

    def off_allowed(self, *, force: bool = False) -> bool:
        """Return whether Turn Off is permitted by runtime latches."""
        return force or (not self.paused and not self.off_disabled)

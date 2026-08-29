"""Authenticated rule workspace and guarded-pilot API for the Supervisor app."""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from typing import Any, ClassVar

from aiohttp import web
from homeassistant.components.http import KEY_HASS, HomeAssistantView, require_admin
from homeassistant.core import Context, HomeAssistant, valid_entity_id

from . import const
from .catalog import build_catalog
from .commands import ArmValidationError
from .direct_trigger_catalog import (
    DirectTriggerCatalogError,
    async_build_device_trigger_catalog,
    async_build_trigger_devices,
    async_resolve_device_trigger,
    direct_trigger_reference,
)
from .drafts import (
    RuleDraftError,
    config_revision,
    create_rule_subentry,
    remove_rule_subentry,
    rule_payload,
    update_rule_subentry,
    validate_rule_draft,
)
from .engine import (
    AdvanceClock,
    CanonicalAttributes,
    CanonicalStateEvent,
    ControlFlag,
    ReducerInput,
    SetControlFlag,
    ShadowRuntimeState,
    evaluate_shadow_rule,
    reduce_shadow_rule,
)
from .provenance import OriginClass, classify_origin
from .runtime import AutoMotionLightsRuntime, find_rule, shadow_rule_from_subentry

INGRESS_USER_HEADER = "X-Auto-Motion-Lights-User-Id"
_PILOT_CHALLENGE_TTL_SECONDS = 120
_PILOT_CHALLENGE_LIMIT = 512


@dataclass(frozen=True)
class _PilotChallenge:
    """One in-memory, ingress-user-bound authorization to arm a current rule."""

    token: str
    runtime_id: int
    user_id: str
    rule_id: str
    revision: str
    expires_at: float


_pilot_challenges: dict[tuple[int, str, str], _PilotChallenge] = {}


async def _async_require_ingress_admin(
    hass: HomeAssistant, user_id: str | None
) -> None:
    """Require the actual ingress user to exist and be a Home Assistant admin."""

    user = await hass.auth.async_get_user(user_id) if user_id else None
    if user is None or not user.is_active or not user.is_admin:
        raise web.HTTPForbidden(text="Administrator access is required")


class AutoMotionLightsCatalogView(HomeAssistantView):
    """Return capability-filtered registry data without exposing credentials."""

    url = "/api/auto_motion_lights/catalog"
    name = "api:auto_motion_lights:catalog"
    requires_auth = True

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        """Return the filtered catalog."""

        await _async_require_ingress_admin(
            request.app[KEY_HASS], request.headers.get(INGRESS_USER_HEADER)
        )
        kind = request.query.get("kind", "controlled")
        area_id = request.query.get("area_id") or None
        retained: list[str] = []
        for value in request.query.getall("retained", []):
            retained.extend(item.strip() for item in value.split(","))
        try:
            payload = build_catalog(
                request.app[KEY_HASS],
                kind=kind,
                area_id=area_id,
                retained=retained,
            )
        except ValueError as err:
            return self.json({"error": str(err)}, status_code=400)
        return self.json(payload)


def _root_entry(hass: HomeAssistant):
    entries = hass.config_entries.async_entries(const.DOMAIN)
    return entries[0] if entries else None


def _runtime_for_entry(entry: object) -> AutoMotionLightsRuntime | None:
    """Return only a live runtime; an unavailable runtime is never armable."""

    runtime = getattr(entry, "runtime_data", None)
    return runtime if isinstance(runtime, AutoMotionLightsRuntime) else None


def _prune_pilot_challenges() -> None:
    """Remove expired tokens and cap this process-local, non-persistent store."""

    now = time.monotonic()
    for key, challenge in tuple(_pilot_challenges.items()):
        if challenge.expires_at < now:
            _pilot_challenges.pop(key, None)
    while len(_pilot_challenges) > _PILOT_CHALLENGE_LIMIT:
        _pilot_challenges.pop(next(iter(_pilot_challenges)))


def _pilot_rule_summaries(
    runtime: AutoMotionLightsRuntime,
    user_id: str,
    pilot_status: Mapping[str, object],
) -> list[dict[str, object]]:
    """Replace a user's old challenges and return only current rule summaries."""

    runtime_id = id(runtime)
    _prune_pilot_challenges()
    for key in tuple(_pilot_challenges):
        if key[0] == runtime_id and key[1] == user_id:
            _pilot_challenges.pop(key, None)

    armed = bool(pilot_status.get("armed"))
    armed_rule_id = pilot_status.get("rule_id")
    expires_at = time.monotonic() + _PILOT_CHALLENGE_TTL_SECONDS
    summaries: list[dict[str, object]] = []
    for rule in runtime.rules.values():
        revision = config_revision(rule.config)
        summary: dict[str, object] = {
            "rule_id": rule.rule_id,
            "name": str(rule.config[const.CONF_NAME]),
            "revision": revision,
            "armed": armed and armed_rule_id == rule.rule_id,
            "arm_available": not armed,
        }
        if not armed and len(_pilot_challenges) < _PILOT_CHALLENGE_LIMIT:
            challenge = _PilotChallenge(
                token=secrets.token_urlsafe(32),
                runtime_id=runtime_id,
                user_id=user_id,
                rule_id=rule.rule_id,
                revision=revision,
                expires_at=expires_at,
            )
            _pilot_challenges[(runtime_id, user_id, rule.rule_id)] = challenge
            summary["arm_challenge"] = challenge.token
            summary["arm_challenge_expires_in_seconds"] = _PILOT_CHALLENGE_TTL_SECONDS
        summaries.append(summary)
    return sorted(summaries, key=lambda item: str(item["name"]).casefold())


def _consume_pilot_challenge(
    runtime: AutoMotionLightsRuntime,
    user_id: str,
    rule_id: str,
    revision: object,
    token: object,
) -> None:
    """Consume a token before validating it so no arm attempt can replay it."""

    _prune_pilot_challenges()
    challenge = _pilot_challenges.pop((id(runtime), user_id, rule_id), None)
    if (
        challenge is None
        or not isinstance(revision, str)
        or not isinstance(token, str)
        or challenge.runtime_id != id(runtime)
        or challenge.user_id != user_id
        or challenge.rule_id != rule_id
        or challenge.revision != revision
        or challenge.expires_at < time.monotonic()
        or not secrets.compare_digest(challenge.token, token)
    ):
        raise RuleDraftError("Pilot arm challenge is invalid, expired, or already used")


_RULE_ID_QUERY = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_DEVICE_ID_QUERY = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SOURCE_ID_QUERY = re.compile(r"^direct_[a-f0-9]{64}$")
_CATALOG_REVISION_QUERY = re.compile(r"^[a-f0-9]{64}$")
_DIRECT_INPUT_FIELDS = {
    "activation": const.CONF_ACTIVATION_TRIGGERS,
    "turn_off": const.CONF_TURN_OFF_TRIGGERS,
}


def _query_values(query: Mapping[str, str], key: str) -> list[str]:
    """Read all query values without depending on one multidict implementation."""

    getall = getattr(query, "getall", None)
    if callable(getall):
        return [str(value) for value in getall(key, [])]
    value = query.get(key)
    return [] if value is None else [str(value)]


def _parse_trigger_devices_query(
    query: Mapping[str, str],
) -> tuple[str | None, int]:
    """Validate the bounded filtered-device discovery query."""

    unknown = set(query) - {"area_id", "limit"}
    if unknown:
        raise DirectTriggerCatalogError(
            f"Unsupported trigger-device filter: {sorted(unknown)[0]}"
        )
    area_ids = _query_values(query, "area_id")
    if len(area_ids) > 1 or (area_ids and not area_ids[0]):
        raise DirectTriggerCatalogError("area_id may be provided once and not blank")
    limits = _query_values(query, "limit")
    if len(limits) > 1:
        raise DirectTriggerCatalogError("limit may be provided only once")
    raw_limit = limits[0] if limits else "100"
    if not raw_limit.isdecimal():
        raise DirectTriggerCatalogError("limit must be an integer from 1 to 100")
    limit = int(raw_limit)
    if not 1 <= limit <= 100:
        raise DirectTriggerCatalogError("limit must be an integer from 1 to 100")
    return (area_ids[0] if area_ids else None, limit)


def _parse_device_triggers_query(query: Mapping[str, str]) -> str:
    """Require one opaque Home Assistant device ID and no extra query data."""

    unknown = set(query) - {"device_id"}
    if unknown:
        raise DirectTriggerCatalogError(
            f"Unsupported device-trigger filter: {sorted(unknown)[0]}"
        )
    device_ids = _query_values(query, "device_id")
    if len(device_ids) != 1 or not _DEVICE_ID_QUERY.fullmatch(device_ids[0]):
        raise DirectTriggerCatalogError("One valid device_id is required")
    return device_ids[0]


def _direct_inputs_from_body(
    body: Mapping[str, object],
) -> Mapping[str, object] | None:
    """Return the optional picker-reference envelope without resolving it."""

    value = body.get("direct_inputs")
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise RuleDraftError("direct_inputs must be an object")
    if set(value) != set(_DIRECT_INPUT_FIELDS):
        raise RuleDraftError("direct_inputs requires activation and turn_off lists")
    return value


async def _async_apply_direct_input_references(
    hass: HomeAssistant,
    draft: Mapping[str, object],
    references: Mapping[str, object] | None,
) -> dict[str, object]:
    """Resolve current opaque picker choices and replace only picker-owned inputs."""

    config = dict(draft)
    if references is None:
        return config
    for role, field in _DIRECT_INPUT_FIELDS.items():
        raw_references = references.get(role, [])
        if not isinstance(raw_references, list) or len(raw_references) > 64:
            raise RuleDraftError(f"direct_inputs.{role} must be a list of at most 64")
        existing = config.get(field, [])
        if not isinstance(existing, list):
            raise RuleDraftError(f"{field} must be a list")
        retained = [item for item in existing if direct_trigger_reference(item) is None]
        resolved: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for item in raw_references:
            if not isinstance(item, Mapping) or set(item) != {
                "device_id",
                "source_id",
                "catalog_revision",
            }:
                raise RuleDraftError(
                    f"direct_inputs.{role} contains an invalid selection"
                )
            device_id = item.get("device_id")
            source_id = item.get("source_id")
            revision = item.get("catalog_revision")
            if (
                not isinstance(device_id, str)
                or _DEVICE_ID_QUERY.fullmatch(device_id) is None
                or not isinstance(source_id, str)
                or _SOURCE_ID_QUERY.fullmatch(source_id) is None
                or not isinstance(revision, str)
                or _CATALOG_REVISION_QUERY.fullmatch(revision) is None
            ):
                raise RuleDraftError(
                    f"direct_inputs.{role} contains an invalid selection"
                )
            identity = (device_id, source_id)
            if identity in seen:
                raise RuleDraftError(f"direct_inputs.{role} contains a duplicate")
            seen.add(identity)
            try:
                trigger = await async_resolve_device_trigger(
                    hass,
                    device_id=device_id,
                    source_id=source_id,
                    catalog_revision=revision,
                )
            except DirectTriggerCatalogError as err:
                raise RuleDraftError(f"direct_inputs.{role}: {err}") from err
            resolved.append(trigger)
        config[field] = [*retained, *resolved]
    return config


class AutoMotionLightsTriggerDevicesView(HomeAssistantView):
    """List filtered direct-input devices without exposing trigger configs."""

    url = "/api/auto_motion_lights/trigger_devices"
    name = "api:auto_motion_lights:trigger_devices"
    requires_auth = True

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        """Return enabled Lutron/Z-Wave gesture devices for an optional area."""

        hass = request.app[KEY_HASS]
        await _async_require_ingress_admin(
            hass, request.headers.get(INGRESS_USER_HEADER)
        )
        try:
            area_id, limit = _parse_trigger_devices_query(request.query)
            payload = await async_build_trigger_devices(
                hass, area_id=area_id, limit=limit
            )
        except DirectTriggerCatalogError as err:
            return self.json({"error": str(err)}, status_code=400)
        return self.json(payload)


class AutoMotionLightsDeviceTriggersView(HomeAssistantView):
    """List opaque gesture choices for exactly one filtered device."""

    url = "/api/auto_motion_lights/device_triggers"
    name = "api:auto_motion_lights:device_triggers"
    requires_auth = True

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        """Return a revision-bound, presentation-only direct-input catalog."""

        hass = request.app[KEY_HASS]
        await _async_require_ingress_admin(
            hass, request.headers.get(INGRESS_USER_HEADER)
        )
        try:
            device_id = _parse_device_triggers_query(request.query)
            catalog = await async_build_device_trigger_catalog(hass, device_id)
        except DirectTriggerCatalogError as err:
            return self.json({"error": str(err)}, status_code=400)
        return self.json(catalog.public_payload())


def _parse_events_query(query: Mapping[str, str]) -> tuple[int, str | None]:
    """Validate the bounded, read-only live-shadow query."""

    unknown = set(query) - {"limit", "rule_id"}
    if unknown:
        raise RuleDraftError(f"Unsupported events filter: {sorted(unknown)[0]}")
    limits = _query_values(query, "limit")
    if len(limits) > 1:
        raise RuleDraftError("limit may be provided only once")
    raw_limit = limits[0] if limits else "25"
    if not raw_limit.isdecimal():
        raise RuleDraftError("limit must be an integer from 1 to 100")
    limit = int(raw_limit)
    if not 1 <= limit <= 100:
        raise RuleDraftError("limit must be an integer from 1 to 100")

    rule_ids = _query_values(query, "rule_id")
    if len(rule_ids) > 1:
        raise RuleDraftError("rule_id may be provided only once")
    rule_id = rule_ids[0] if rule_ids else None
    if rule_id is not None and not _RULE_ID_QUERY.fullmatch(rule_id):
        raise RuleDraftError("Invalid rule_id")
    return limit, rule_id


def _public_live_record(record: Mapping[str, object]) -> dict[str, object]:
    """Flatten one runtime-owned record into the minimal add-on contract."""

    event = record.get("event")
    event_payload = event if isinstance(event, Mapping) else {}
    runtime_state = record.get("runtime_state")
    runtime_payload = runtime_state if isinstance(runtime_state, Mapping) else {}
    return {
        "sequence": record.get("sequence"),
        "event_id": record.get("event_id"),
        "observed_at": record.get("observed_at"),
        "reducer_at": record.get("reducer_at"),
        "rule_id": record.get("rule_id"),
        "rule_name": record.get("rule_name"),
        "input_kind": event_payload.get("input_kind", "state_event"),
        "entity_id": event_payload.get("entity_id"),
        "event_kind": event_payload.get("event_kind"),
        "trigger_role": event_payload.get("trigger_role"),
        "trigger_platform": event_payload.get("trigger_platform"),
        "trigger_slot": event_payload.get("trigger_slot"),
        "state_provenance_established": bool(
            event_payload.get("state_provenance_established", False)
        ),
        "old_state": event_payload.get("old_state"),
        "new_state": event_payload.get("new_state"),
        "old_level_pct": event_payload.get("old_level_pct"),
        "new_level_pct": event_payload.get("new_level_pct"),
        "old_illuminance_lux": event_payload.get("old_illuminance_lux"),
        "new_illuminance_lux": event_payload.get("new_illuminance_lux"),
        "origin": event_payload.get("origin"),
        "origin_label": event_payload.get("origin_label"),
        "origin_confidence": event_payload.get("origin_confidence"),
        "origin_evidence": list(event_payload.get("origin_evidence", [])),
        "origin_adapter_id": event_payload.get("origin_adapter_id"),
        "origin_evidence_codes": list(event_payload.get("origin_evidence_codes", [])),
        "timer_name": event_payload.get("timer_name"),
        "timer_generation": event_payload.get("generation"),
        "timer_deadline": event_payload.get("deadline"),
        "decisions": list(record.get("decisions", [])),
        "effects": list(record.get("effects", [])),
        "runtime": dict(runtime_payload),
        "due_lateness": list(record.get("due_lateness", [])),
        "timer_mode": record.get("timer_mode", "autonomous_shadow"),
        "autonomous_timers": bool(record.get("autonomous_timers", False)),
        "safety": {
            "reducer_effects_suppressed": True,
            "commands_enabled_at_observation": None,
            "scope": "historical_reducer_record",
        },
    }


def _live_events_payload(
    runtime: AutoMotionLightsRuntime, *, limit: int, rule_id: str | None
) -> dict[str, object]:
    """Return bounded live observations without raw Home Assistant event data."""

    summary = runtime.summary_payload(rule_id)
    return {
        "schema_version": 1,
        "events": [
            _public_live_record(record)
            for record in runtime.recent_records(limit, rule_id)
        ],
        "timer_mode": summary["timer_mode"],
        "autonomous_timers": bool(summary["autonomous_timers"]),
        "restore_status": summary.get("restore_status", {}),
        "limitations": summary["limitations"],
        "pilot_control": summary["pilot_control"],
        "safety": summary["safety"],
    }


class AutoMotionLightsEventsView(HomeAssistantView):
    """Return bounded real-event shadow traces without exposing live controls."""

    url = "/api/auto_motion_lights/events"
    name = "api:auto_motion_lights:events"
    requires_auth = True

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        """Return recent passive reducer observations."""

        hass = request.app[KEY_HASS]
        await _async_require_ingress_admin(
            hass, request.headers.get(INGRESS_USER_HEADER)
        )
        try:
            limit, rule_id = _parse_events_query(request.query)
        except RuleDraftError as err:
            return self.json({"error": str(err)}, status_code=400)
        entry = _root_entry(hass)
        if entry is None:
            return self.json({"error": "Workspace not configured"}, status_code=404)
        try:
            runtime = entry.runtime_data
        except (AttributeError, RuntimeError):
            runtime = None
        if not isinstance(runtime, AutoMotionLightsRuntime):
            return self.json(
                {"error": "Live shadow runtime is unavailable"}, status_code=503
            )
        if rule_id is not None and rule_id not in runtime.rules:
            return self.json({"error": "Unknown shadow rule"}, status_code=404)
        return self.json(_live_events_payload(runtime, limit=limit, rule_id=rule_id))


def _pilot_response(
    runtime: AutoMotionLightsRuntime,
    *,
    user_id: str | None = None,
) -> dict[str, object]:
    """Return a bounded pilot response without exposing runtime internals."""

    pilot = runtime.pilot_status()
    armed = bool(pilot.get("armed"))
    payload: dict[str, object] = {
        "schema_version": 1,
        "command_dispatch_available": True,
        "mode": "command_pilot_armed" if armed else "shadow_only",
        "pilot": pilot,
    }
    if user_id is not None:
        payload["rules"] = _pilot_rule_summaries(runtime, user_id, pilot)
    return payload


class AutoMotionLightsPilotView(HomeAssistantView):
    """Report the ephemeral, per-runtime command-pilot state."""

    url = "/api/auto_motion_lights/pilot"
    name = "api:auto_motion_lights:pilot"
    requires_auth = True

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        hass = request.app[KEY_HASS]
        user_id = request.headers.get(INGRESS_USER_HEADER)
        await _async_require_ingress_admin(hass, user_id)
        entry = _root_entry(hass)
        if entry is None:
            return self.json({"error": "Workspace not configured"}, status_code=404)
        runtime = _runtime_for_entry(entry)
        if runtime is None:
            return self.json(
                {"error": "Command pilot runtime is unavailable"}, status_code=503
            )
        return self.json(_pilot_response(runtime, user_id=str(user_id)))


class AutoMotionLightsPilotRuleView(HomeAssistantView):
    """Arm or immediately disarm exactly one runtime pilot rule."""

    url = "/api/auto_motion_lights/rules/{rule_id}/pilot/{action}"
    name = "api:auto_motion_lights:pilot_rule"
    requires_auth = True

    @require_admin
    async def post(self, request: web.Request) -> web.Response:
        hass = request.app[KEY_HASS]
        user_id = request.headers.get(INGRESS_USER_HEADER)
        await _async_require_ingress_admin(hass, user_id)
        entry = _root_entry(hass)
        if entry is None:
            return self.json({"error": "Workspace not configured"}, status_code=404)
        runtime = _runtime_for_entry(entry)
        if runtime is None:
            return self.json(
                {"error": "Command pilot runtime is unavailable"}, status_code=503
            )

        rule_id = str(request.match_info.get("rule_id") or "")
        if rule_id not in runtime.rules:
            return self.json({"error": "Unknown pilot rule"}, status_code=404)
        action = request.match_info.get("action")
        try:
            body = await _json_object(request)
            if action == "disarm":
                if body != {"confirm_disarm": True}:
                    raise RuleDraftError("Disarm requires exactly confirm_disarm: true")
                await runtime.async_disarm_pilot("operator_http_disarm")
                return self.json(_pilot_response(runtime))
            if action != "arm":
                return self.json({"error": "Unknown pilot action"}, status_code=404)
            _consume_pilot_challenge(
                runtime,
                str(user_id),
                rule_id,
                body.get("expected_revision"),
                body.get("arm_challenge"),
            )
            if bool(runtime.pilot_status().get("armed")):
                raise RuleDraftError("A command pilot is already armed")
            required = {
                "expected_revision",
                "confirm_name",
                "arm_challenge",
                "acknowledge_live_commands",
                "acknowledge_old_controller_disarmed",
                "acknowledge_verified_backup",
            }
            if set(body) != required or not all(
                body.get(field) is True
                for field in required
                if field.startswith("acknowledge_")
            ):
                raise RuleDraftError("Pilot arm requires all exact acknowledgements")
            runtime.arm_pilot(
                rule_id,
                str(body["expected_revision"]),
                str(body["confirm_name"]),
                confirmed=True,
            )
        except (RuleDraftError, ArmValidationError) as err:
            return self.json(
                {"error": str(err), **_pilot_response(runtime)}, status_code=409
            )
        except RuntimeError:
            return self.json(
                {"error": "Command pilot operation failed", **_pilot_response(runtime)},
                status_code=409,
            )
        return self.json(_pilot_response(runtime))


class AutoMotionLightsRulesView(HomeAssistantView):
    """List, create, update, and delete inert rule subentries."""

    url = "/api/auto_motion_lights/rules"
    extra_urls: ClassVar[list[str]] = ["/api/auto_motion_lights/rules/{rule_id}"]
    name = "api:auto_motion_lights:rules"
    requires_auth = True

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        hass = request.app[KEY_HASS]
        await _async_require_ingress_admin(
            hass, request.headers.get(INGRESS_USER_HEADER)
        )
        entry = _root_entry(hass)
        requested_rule_id = request.match_info.get("rule_id")
        if requested_rule_id:
            if entry is None:
                return self.json({"error": "Workspace not configured"}, status_code=404)
            subentry = _subentry_for_request(entry, requested_rule_id)
            if subentry is None:
                return self.json({"error": "Unknown shadow rule"}, status_code=404)
            return self.json(rule_payload(hass, subentry, entry=entry))
        rules: list[dict[str, object]] = []
        if entry is not None:
            for subentry in entry.subentries.values():
                if subentry.subentry_type != const.SUBENTRY_TYPE_RULE:
                    continue
                rules.append(rule_payload(hass, subentry, entry=entry))
        rules.sort(key=lambda item: str(item["config"][const.CONF_NAME]).casefold())
        return self.json({"schema_version": 1, "rules": rules})

    @require_admin
    async def post(self, request: web.Request) -> web.Response:
        """Create a validated, default-disarmed rule."""

        hass = request.app[KEY_HASS]
        await _async_require_ingress_admin(
            hass, request.headers.get(INGRESS_USER_HEADER)
        )
        if request.match_info.get("rule_id"):
            return self.json({"error": "Use POST on /rules"}, status_code=405)
        entry = _root_entry(hass)
        if entry is None:
            return self.json({"error": "Workspace not configured"}, status_code=404)
        try:
            body = await _json_object(request)
            draft = await _async_apply_direct_input_references(
                hass,
                _draft_from_body(body, allow_direct_inputs=True),
                _direct_inputs_from_body(body),
            )
            validated = validate_rule_draft(hass, entry, draft)
            subentry = create_rule_subentry(hass, entry, validated.config)
        except RuleDraftError as err:
            return self.json({"error": str(err)}, status_code=400)
        except RuntimeError as err:
            return self.json({"error": str(err)}, status_code=500)
        payload = rule_payload(hass, subentry, entry=entry)
        return self.json(payload, status_code=201)

    @require_admin
    async def put(self, request: web.Request) -> web.Response:
        """Update one rule using a SHA-256 optimistic-lock revision."""

        hass = request.app[KEY_HASS]
        await _async_require_ingress_admin(
            hass, request.headers.get(INGRESS_USER_HEADER)
        )
        entry = _root_entry(hass)
        if entry is None:
            return self.json({"error": "Workspace not configured"}, status_code=404)
        subentry = _subentry_for_request(entry, request.match_info.get("rule_id"))
        if subentry is None:
            return self.json({"error": "Unknown shadow rule"}, status_code=404)
        try:
            body = await _json_object(request)
            _require_current_revision(subentry, _revision_from_body(body))
            config = await _async_apply_direct_input_references(
                hass,
                _draft_from_body(body, allow_revision=True, allow_direct_inputs=True),
                _direct_inputs_from_body(body),
            )
            validated = validate_rule_draft(
                hass, entry, config, except_subentry_id=subentry.subentry_id
            )
            updated = update_rule_subentry(hass, entry, subentry, validated.config)
        except RuleDraftError as err:
            return self.json({"error": str(err)}, status_code=400)
        except _StaleRevisionError as err:
            return self.json({"error": str(err)}, status_code=409)
        except RuntimeError as err:
            return self.json({"error": str(err)}, status_code=500)
        return self.json(rule_payload(hass, updated, entry=entry))

    @require_admin
    async def delete(self, request: web.Request) -> web.Response:
        """Delete one rule only after exact name and current revision confirmation."""

        hass = request.app[KEY_HASS]
        await _async_require_ingress_admin(
            hass, request.headers.get(INGRESS_USER_HEADER)
        )
        entry = _root_entry(hass)
        if entry is None:
            return self.json({"error": "Workspace not configured"}, status_code=404)
        subentry = _subentry_for_request(entry, request.match_info.get("rule_id"))
        if subentry is None:
            return self.json({"error": "Unknown shadow rule"}, status_code=404)
        try:
            body = await _json_object(request)
            unknown = set(body) - {
                "revision",
                "expected_revision",
                "confirm_name",
            }
            if unknown:
                raise RuleDraftError(f"Unsupported request field: {sorted(unknown)[0]}")
            _require_current_revision(subentry, _revision_from_body(body))
            if body.get("confirm_name") != subentry.title:
                raise RuleDraftError("confirm_name must exactly match the rule name")
            remove_rule_subentry(hass, entry, subentry)
        except RuleDraftError as err:
            return self.json({"error": str(err)}, status_code=400)
        except _StaleRevisionError as err:
            return self.json({"error": str(err)}, status_code=409)
        except RuntimeError as err:
            return self.json({"error": str(err)}, status_code=500)
        return self.json({"deleted": True, "rule_id": request.match_info["rule_id"]})


async def _json_object(request: web.Request) -> dict[str, object]:
    """Read one strict JSON object without accepting action payloads."""

    try:
        body = await request.json()
    except (ValueError, TypeError) as err:
        raise RuleDraftError("Request body must be JSON") from err
    if not isinstance(body, dict):
        raise RuleDraftError("Request body must be an object")
    return body


def _draft_from_body(
    body: Mapping[str, object],
    *,
    allow_revision: bool = False,
    allow_rule_id: bool = False,
    allow_direct_inputs: bool = False,
) -> Mapping[str, object]:
    """Accept a strict raw draft or a ``draft``/``config`` envelope."""

    envelopes = [key for key in ("draft", "config") if key in body]
    if len(envelopes) > 1:
        raise RuleDraftError("Use either draft or config, not both")
    if not envelopes:
        config = dict(body)
        if allow_revision:
            config.pop("revision", None)
            config.pop("expected_revision", None)
        if allow_rule_id:
            config.pop("rule_id", None)
        if allow_direct_inputs:
            config.pop("direct_inputs", None)
        return config
    envelope = envelopes[0]
    allowed = {envelope}
    if allow_revision:
        allowed.update({"revision", "expected_revision"})
    if allow_rule_id:
        allowed.add("rule_id")
    if allow_direct_inputs:
        allowed.add("direct_inputs")
    unknown = set(body) - allowed
    if unknown:
        raise RuleDraftError(f"Unsupported request field: {sorted(unknown)[0]}")
    config = body[envelope]
    if not isinstance(config, Mapping):
        raise RuleDraftError("config must be an object")
    return config


def _revision_from_body(body: Mapping[str, object]) -> object:
    """Read one optimistic-lock revision without accepting conflicting aliases."""

    if "revision" in body and "expected_revision" in body:
        raise RuleDraftError("Use either revision or expected_revision, not both")
    return body.get("expected_revision", body.get("revision"))


class _StaleRevisionError(ValueError):
    """The requested edit did not match the stored configuration revision."""


def _require_current_revision(subentry, revision: object) -> None:
    """Reject stale, omitted, or non-string optimistic-lock revisions."""

    if not isinstance(revision, str):
        raise _StaleRevisionError("A current revision is required")
    current = config_revision(shadow_rule_from_subentry(subentry).config)
    if revision != current:
        raise _StaleRevisionError("Rule has changed; refresh before saving")


def _subentry_for_request(entry, rule_id: str | None):
    """Resolve only a v2 rule subentry by stable rule ID."""

    if not rule_id:
        return None
    for subentry in entry.subentries.values():
        if subentry.subentry_type != const.SUBENTRY_TYPE_RULE:
            continue
        if str(subentry.unique_id or subentry.subentry_id) == rule_id:
            return subentry
    return None


class AutoMotionLightsRuleValidateView(HomeAssistantView):
    """Validate a rule draft without writing config entries or dispatching effects."""

    url = "/api/auto_motion_lights/rules/validate"
    name = "api:auto_motion_lights:rules:validate"
    requires_auth = True

    @require_admin
    async def post(self, request: web.Request) -> web.Response:
        hass = request.app[KEY_HASS]
        await _async_require_ingress_admin(
            hass, request.headers.get(INGRESS_USER_HEADER)
        )
        entry = _root_entry(hass)
        if entry is None:
            return self.json({"error": "Workspace not configured"}, status_code=404)
        try:
            body = await _json_object(request)
            subentry = None
            if body.get("rule_id") is not None:
                subentry = _subentry_for_request(entry, str(body["rule_id"]))
                if subentry is None:
                    raise RuleDraftError("Unknown shadow rule")
            validated = validate_rule_draft(
                hass,
                entry,
                await _async_apply_direct_input_references(
                    hass,
                    _draft_from_body(
                        body,
                        allow_rule_id=True,
                        allow_direct_inputs=True,
                    ),
                    _direct_inputs_from_body(body),
                ),
                except_subentry_id=(subentry.subentry_id if subentry else None),
            )
        except RuleDraftError as err:
            return self.json({"valid": False, "error": str(err)}, status_code=400)
        return self.json(
            {
                "valid": True,
                "config": validated.config,
                "warnings": validated.warnings,
                "safety": {"shadow_only": True, "commands_enabled": False},
            }
        )


class AutoMotionLightsSimulateView(HomeAssistantView):
    """Evaluate one canonical event with all effects suppressed."""

    url = "/api/auto_motion_lights/simulate"
    name = "api:auto_motion_lights:simulate"
    requires_auth = True

    @require_admin
    async def post(self, request: web.Request) -> web.Response:
        await _async_require_ingress_admin(
            request.app[KEY_HASS], request.headers.get(INGRESS_USER_HEADER)
        )
        try:
            body = await request.json()
        except (ValueError, TypeError):
            return self.json({"error": "Request body must be JSON"}, status_code=400)
        if not isinstance(body, dict):
            return self.json(
                {"error": "Request body must be an object"}, status_code=400
            )
        rule_id = str(body.get("rule_id") or "")
        entry = _root_entry(request.app[KEY_HASS])
        rule = find_rule(entry, rule_id) if entry is not None else None
        if rule is None:
            return self.json({"error": "Unknown shadow rule"}, status_code=404)
        try:
            if "steps" in body:
                inputs = _simulation_inputs(body)
                return self.json(_simulate_timeline(rule.config, rule.rule_id, inputs))
            event = _single_simulation_event(body)
        except (RuleDraftError, ValueError) as err:
            return self.json({"error": str(err)}, status_code=400)
        decision = evaluate_shadow_rule(rule.config, event)
        return self.json(
            {
                "schema_version": 1,
                "rule_id": rule.rule_id,
                "event": _event_payload(event),
                "decision": decision.as_dict(),
                "safety": {"effects_suppressed": True, "commands_enabled": False},
            }
        )


def _origin(origin_value: object):
    """Parse an explicit simulator origin without guessing physical evidence."""

    value = str(origin_value or OriginClass.UNKNOWN)
    try:
        origin_class = OriginClass(value)
    except ValueError as err:
        raise RuleDraftError("Unsupported origin") from err
    if origin_class is OriginClass.UNKNOWN:
        return classify_origin(Context())
    if origin_class is OriginClass.CONTROLLER:
        return classify_origin(Context(), internal_controller=True)
    if origin_class is OriginClass.ACTIVATOR:
        return classify_origin(Context(), activator=True)
    return classify_origin(Context(), explicit_origin=origin_class)


def _virtual_time(value: object, *, field: str = "at") -> float:
    """Return one finite, nonnegative virtual timestamp."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuleDraftError(f"{field} must be a nonnegative number")
    result = float(value)
    if not isfinite(result) or result < 0:
        raise RuleDraftError(f"{field} must be a finite nonnegative number")
    return result


def _state_value(step: Mapping[str, object], field: str) -> str | None:
    """Read a nullable state value without accepting nested data."""

    value = step.get(field)
    if value is not None and not isinstance(value, str):
        raise RuleDraftError(f"{field} must be text or null")
    return value


def _level_pct_value(step: Mapping[str, object], field: str) -> float:
    """Read one strict canonical 0..100 level percentage."""

    value = step.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuleDraftError(f"{field} must be a percentage from 0 to 100")
    level = float(value)
    if not isfinite(level) or not 0 <= level <= 100:
        raise RuleDraftError(f"{field} must be a finite percentage from 0 to 100")
    return level


def _event_from_step(
    step: Mapping[str, object], *, require_time: bool
) -> CanonicalStateEvent:
    """Build one strict canonical event from a simulator step."""

    event_kind = step.get("event_kind", "state_changed")
    if not isinstance(event_kind, str) or event_kind not in {
        "state_changed",
        "level_changed",
    }:
        raise RuleDraftError("event_kind must be state_changed or level_changed")
    allowed = {
        "type",
        "at",
        "entity_id",
        "old_state",
        "new_state",
        "origin",
        "event_kind",
    }
    if event_kind == "level_changed":
        allowed.update({"old_level_pct", "new_level_pct"})
    unknown = set(step) - allowed
    if unknown:
        raise RuleDraftError(f"Unsupported simulation field: {sorted(unknown)[0]}")
    entity_id = step.get("entity_id")
    if not isinstance(entity_id, str) or not valid_entity_id(entity_id):
        raise RuleDraftError("A valid entity_id is required")
    at = None
    if require_time or "at" in step:
        at = _virtual_time(step.get("at"))
    old_state = _state_value(step, "old_state")
    new_state = _state_value(step, "new_state")
    old_attributes = CanonicalAttributes()
    new_attributes = CanonicalAttributes()
    if event_kind == "level_changed":
        if old_state != "on" or new_state != "on":
            raise RuleDraftError("level_changed requires old_state and new_state on")
        old_attributes = CanonicalAttributes(
            level_pct=_level_pct_value(step, "old_level_pct")
        )
        new_attributes = CanonicalAttributes(
            level_pct=_level_pct_value(step, "new_level_pct")
        )
    return CanonicalStateEvent(
        entity_id=entity_id,
        old_state=old_state,
        new_state=new_state,
        origin=_origin(step.get("origin")),
        event_kind=str(event_kind),
        at=at,
        old_attributes=old_attributes,
        new_attributes=new_attributes,
    )


def _single_simulation_event(body: Mapping[str, object]) -> CanonicalStateEvent:
    """Preserve the simple one-event simulator contract."""

    if body.get("type") == "control":
        raise RuleDraftError("Control simulation inputs require timeline steps")
    allowed = {
        "rule_id",
        "at",
        "entity_id",
        "old_state",
        "new_state",
        "origin",
        "event_kind",
        "old_level_pct",
        "new_level_pct",
    }
    unknown = set(body) - allowed
    if unknown:
        raise RuleDraftError(f"Unsupported simulation field: {sorted(unknown)[0]}")
    event_body = dict(body)
    event_body.pop("rule_id", None)
    return _event_from_step(event_body, require_time=False)


def _control_from_step(step: Mapping[str, object]) -> SetControlFlag:
    """Build one strict simulator-only control input from a timeline step."""

    allowed = {"type", "at", "flag", "enabled"}
    unknown = set(step) - allowed
    if unknown:
        raise RuleDraftError(f"Unsupported simulation field: {sorted(unknown)[0]}")
    flag_value = step.get("flag")
    if not isinstance(flag_value, str):
        raise RuleDraftError("flag must be a supported control flag")
    try:
        flag = ControlFlag(flag_value)
    except ValueError as err:
        raise RuleDraftError("flag must be a supported control flag") from err
    enabled = step.get("enabled")
    if not isinstance(enabled, bool):
        raise RuleDraftError("enabled must be true or false")
    return SetControlFlag(
        at=_virtual_time(step.get("at")),
        flag=flag,
        enabled=enabled,
        source="simulator",
    )


def _simulation_inputs(body: Mapping[str, object]) -> list[ReducerInput]:
    """Validate a bounded, ordered virtual timeline."""

    unknown = set(body) - {"rule_id", "steps"}
    if unknown:
        raise RuleDraftError(f"Unsupported simulation field: {sorted(unknown)[0]}")
    steps = body.get("steps")
    if not isinstance(steps, list) or not steps:
        raise RuleDraftError("steps must be a nonempty list")
    if len(steps) > 100:
        raise RuleDraftError("A simulation is limited to 100 steps")
    inputs: list[ReducerInput] = []
    for index, step in enumerate(steps):
        if not isinstance(step, Mapping):
            raise RuleDraftError(f"Simulation step {index + 1} must be an object")
        step_type = step.get("type")
        if step_type == "event":
            inputs.append(_event_from_step(step, require_time=True))
            continue
        if step_type == "advance":
            unknown_step = set(step) - {"type", "at"}
            if unknown_step:
                raise RuleDraftError(
                    f"Unsupported simulation field: {sorted(unknown_step)[0]}"
                )
            inputs.append(AdvanceClock(_virtual_time(step.get("at"))))
            continue
        if step_type == "control":
            inputs.append(_control_from_step(step))
            continue
        raise RuleDraftError(
            f"Simulation step {index + 1} must be an event, control, or clock advance"
        )
    return inputs


def _event_payload(event: CanonicalStateEvent) -> dict[str, object]:
    """Return a JSON-safe canonical event trace."""

    return {
        "type": "event",
        "at": event.at,
        "entity_id": event.entity_id,
        "old_state": event.old_state,
        "new_state": event.new_state,
        "event_kind": event.event_kind,
        "old_level_pct": event.old_attributes.level_pct,
        "new_level_pct": event.new_attributes.level_pct,
        "origin": event.origin.origin_class,
        "origin_confidence": event.origin.confidence,
        "origin_evidence": event.origin.evidence,
    }


def _control_payload(control: SetControlFlag) -> dict[str, object]:
    """Return a JSON-safe control trace with the fixed simulator source."""

    return {
        "type": "control",
        "at": control.at,
        "flag": control.flag.value,
        "enabled": control.enabled,
        "source": control.source,
    }


def _runtime_state_payload(state: ShadowRuntimeState) -> dict[str, object]:
    """Return the replay state without any executable callback or credential."""

    return {
        "now": state.now,
        "logical_active": state.logical_active,
        "paused": state.paused,
        "activation_disabled": state.activation_disabled,
        "off_disabled": state.off_disabled,
        "manual_off_latched": state.manual_off_latched,
        "manual_level_override_latched": state.manual_level_override_latched,
        "entity_states": dict(sorted(state.entity_states.items())),
        "motion_stay_started_at": state.motion_stay_started_at,
        "timers": {
            name: {
                "name": timer.name.value,
                "generation": timer.generation,
                "deadline": timer.deadline,
                "source": timer.source,
                "payload": timer.payload,
            }
            for name, timer in sorted(state.timers.items())
        },
    }


def _simulate_timeline(
    config: dict[str, object], rule_id: str, inputs: list[ReducerInput]
) -> dict[str, object]:
    """Replay a virtual timeline through the pure shadow reducer."""

    runtime = ShadowRuntimeState()
    transitions: list[dict[str, object]] = []
    for index, reducer_input in enumerate(inputs):
        transition = reduce_shadow_rule(config, runtime, reducer_input)
        runtime = transition.state
        input_payload = (
            _event_payload(reducer_input)
            if isinstance(reducer_input, CanonicalStateEvent)
            else _control_payload(reducer_input)
            if isinstance(reducer_input, SetControlFlag)
            else {"type": "advance", "at": reducer_input.at}
        )
        transitions.append(
            {
                "step": index + 1,
                "input": input_payload,
                "effects": [effect.as_dict() for effect in transition.effects],
                "decisions": [decision.as_dict() for decision in transition.decisions],
                "state": _runtime_state_payload(runtime),
            }
        )
    return {
        "schema_version": 2,
        "rule_id": rule_id,
        "transitions": transitions,
        "final_state": _runtime_state_payload(runtime),
        "safety": {"effects_suppressed": True, "commands_enabled": False},
    }

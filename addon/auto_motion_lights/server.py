# ruff: noqa: E501, RUF001
"""Home Assistant ingress UI and narrow API proxy for Auto Motion Lights.

The add-on is deliberately not a controller. It owns the administrator-facing
draft editor, simulator, and guarded pilot controls, while the Home Assistant
integration owns state, timers, event provenance, and bounded device calls. Every request is
authenticated by Supervisor ingress and forwarded with that server-derived
identity; the Supervisor token never reaches the browser.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import isfinite
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import Request, urlopen

PORT = int(os.environ.get("PORT", "8099"))
INGRESS_PROXY = "172.30.32.2"
LOCAL_CLIENTS = {"127.0.0.1", "::1"}
INGRESS_USER_HEADER = "X-Remote-User-Id"
CORE_USER_HEADER = "X-Auto-Motion-Lights-User-Id"
CORE_API = os.environ.get("CORE_API", "http://supervisor/core/api").rstrip("/")
CATALOG_KINDS = {
    "controlled",
    "motion",
    "contact",
    "illuminance",
    "presence",
    "switch",
    "button",
    "lock",
    "mode",
    "stateful",
}
RULE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
DEVICE_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
AREA_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def status_payload() -> dict[str, object]:
    return {
        "ok": True,
        "mode": "command-pilot-capable",
        "controller": "default-unarmed",
        "home_assistant_api": (
            "catalog-rules-simulation-live-events-and-command-pilot-proxy"
        ),
        "service_calls": "only-while-explicitly-armed",
        "message": (
            "This add-on defaults to observation-only. An administrator can arm one "
            "saved rule for a single 15-minute Command Pilot test after completing "
            "every safety confirmation."
        ),
    }


def _allowed_core_path(method: str, path: str) -> bool:
    """Accept only documented integration resources, never arbitrary HA paths."""
    parsed = urlsplit(path)
    clean = parsed.path.lstrip("/")
    if method == "GET":
        if clean == "auto_motion_lights/pilot":
            return not parsed.query
        if clean == "auto_motion_lights/catalog":
            return set(parse_qs(parsed.query, keep_blank_values=True)) <= {
                "kind",
                "area_id",
                "retained",
            }
        if clean == "auto_motion_lights/events":
            return set(parse_qs(parsed.query, keep_blank_values=True)) <= {
                "limit",
                "rule_id",
            }
        if clean == "auto_motion_lights/trigger_devices":
            return set(parse_qs(parsed.query, keep_blank_values=True)) <= {
                "area_id",
                "limit",
            }
        if clean == "auto_motion_lights/device_triggers":
            return set(parse_qs(parsed.query, keep_blank_values=True)) <= {"device_id"}
        return clean == "auto_motion_lights/rules" and not parsed.query
    if method == "POST":
        pilot_match = re.fullmatch(
            r"auto_motion_lights/rules/([A-Za-z0-9._-]{1,128})/pilot/(arm|disarm)",
            clean,
        )
        if pilot_match:
            return not parsed.query
        return not parsed.query and clean in {
            "auto_motion_lights/rules",
            "auto_motion_lights/rules/validate",
            "auto_motion_lights/simulate",
        }
    if method in {"PUT", "DELETE"}:
        prefix, _, rule_id = clean.partition("auto_motion_lights/rules/")
        return not parsed.query and not prefix and bool(RULE_ID.fullmatch(rule_id))
    return False


def _core_json(
    path: str,
    *,
    user_id: str,
    method: str = "GET",
    payload: dict[str, object] | None = None,
) -> tuple[int, dict[str, object]]:
    """Forward one exact Auto Motion Lights resource through Supervisor."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return 503, {
            "error": "Supervisor token is unavailable",
            "hint": "Run this process as the installed Home Assistant add-on.",
        }
    if not user_id.strip():
        return 403, {"error": "Administrator ingress identity is required"}
    if not _allowed_core_path(method, path):
        return 400, {"error": "Refusing an unsupported Auto Motion Lights Core path"}
    data = (
        json.dumps(payload, separators=(",", ":")).encode()
        if payload is not None
        else None
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        CORE_USER_HEADER: user_id,
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = Request(
        f"{CORE_API}/{path.lstrip('/')}", data=data, headers=headers, method=method
    )
    try:
        with urlopen(request, timeout=8) as response:
            response_status = getattr(response, "status", 200)
            if response_status == 204:
                return 204, {}
            response_payload = json.load(response)
    except HTTPError as err:
        try:
            error_payload = json.load(err)
        except (OSError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            error_payload = None
        if isinstance(error_payload, dict):
            return err.code, error_payload
        return err.code, {"error": "Home Assistant rejected the request"}
    except (URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError):
        return 503, {"error": "Home Assistant API is unavailable"}
    if not isinstance(response_payload, dict):
        return 502, {"error": "Home Assistant returned an invalid response"}
    return response_status, response_payload


def _json_body(
    handler: BaseHTTPRequestHandler,
) -> tuple[dict[str, object] | None, str | None]:
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        length = 0
    if length <= 0 or length > 32768:
        return None, "invalid request size"
    try:
        body = json.loads(handler.rfile.read(length))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "invalid json"
    if not isinstance(body, dict):
        return None, "json object required"
    return body, None


def core_catalog(
    query: dict[str, list[str]], *, user_id: str
) -> tuple[int, dict[str, object]]:
    kind = (query.get("kind") or ["controlled"])[0]
    if kind not in CATALOG_KINDS:
        return 400, {"error": f"Unsupported catalog kind: {kind}"}
    forwarded: list[tuple[str, str]] = [("kind", kind)]
    area_id = (query.get("area_id") or [""])[0].strip()
    if area_id:
        forwarded.append(("area_id", area_id))
    for retained in query.get("retained", []):
        if retained.strip() and "." in retained and len(retained) <= 255:
            forwarded.append(("retained", retained.strip()))
    return _core_json(
        f"auto_motion_lights/catalog?{urlencode(forwarded)}", user_id=user_id
    )


def core_rules(*, user_id: str) -> tuple[int, dict[str, object]]:
    return _core_json("auto_motion_lights/rules", user_id=user_id)


def core_pilot(*, user_id: str) -> tuple[int, dict[str, object]]:
    """Fetch the bounded ephemeral Command Pilot status and arm challenges."""
    return _core_json("auto_motion_lights/pilot", user_id=user_id)


def core_pilot_action(
    rule_id: str,
    action: str,
    payload: dict[str, object],
    *,
    user_id: str,
) -> tuple[int, dict[str, object]]:
    """Forward only the two exact per-rule pilot mutations."""
    if not RULE_ID.fullmatch(rule_id) or action not in {"arm", "disarm"}:
        return 400, {"error": "Invalid Command Pilot action"}
    if action == "disarm":
        if payload != {"confirm_disarm": True}:
            return 400, {"error": "Disarm requires exactly confirm_disarm: true"}
    else:
        required = {
            "expected_revision",
            "confirm_name",
            "arm_challenge",
            "acknowledge_live_commands",
            "acknowledge_old_controller_disarmed",
            "acknowledge_verified_backup",
        }
        if (
            set(payload) != required
            or not isinstance(payload.get("expected_revision"), str)
            or not isinstance(payload.get("confirm_name"), str)
            or not isinstance(payload.get("arm_challenge"), str)
            or not all(
                payload.get(field) is True
                for field in required
                if field.startswith("acknowledge_")
            )
        ):
            return 400, {"error": "Arm requires the exact Command Pilot confirmation"}
    return _core_json(
        f"auto_motion_lights/rules/{quote(rule_id, safe='._-')}/pilot/{action}",
        user_id=user_id,
        method="POST",
        payload=payload,
    )


def core_trigger_devices(
    query: dict[str, list[str]], *, user_id: str
) -> tuple[int, dict[str, object]]:
    """Fetch the area-filtered Lutron/Z-Wave direct-input device list."""
    unknown = set(query) - {"area_id", "limit"}
    if unknown or any(len(values) != 1 for values in query.values()):
        return 400, {"error": "Direct-input device filters are invalid"}
    forwarded: list[tuple[str, str]] = []
    if "area_id" in query:
        area_id = query["area_id"][0].strip()
        if not AREA_ID.fullmatch(area_id):
            return 400, {"error": "Invalid area_id"}
        forwarded.append(("area_id", area_id))
    raw_limit = (query.get("limit") or ["100"])[0]
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return 400, {"error": "Direct-input limit must be from 1 to 100"}
    if not 1 <= limit <= 100:
        return 400, {"error": "Direct-input limit must be from 1 to 100"}
    forwarded.append(("limit", str(limit)))
    return _core_json(
        f"auto_motion_lights/trigger_devices?{urlencode(forwarded)}",
        user_id=user_id,
    )


def core_device_triggers(
    query: dict[str, list[str]], *, user_id: str
) -> tuple[int, dict[str, object]]:
    """Fetch opaque choices for exactly one direct-input device."""
    if set(query) != {"device_id"} or len(query["device_id"]) != 1:
        return 400, {"error": "One direct-input device is required"}
    device_id = query["device_id"][0].strip()
    if not DEVICE_ID.fullmatch(device_id):
        return 400, {"error": "Invalid device_id"}
    return _core_json(
        f"auto_motion_lights/device_triggers?{urlencode({'device_id': device_id})}",
        user_id=user_id,
    )


def core_events(
    query: dict[str, list[str]], *, user_id: str
) -> tuple[int, dict[str, object]]:
    """Fetch a bounded, sanitized record of real shadow reducer events."""
    unknown = set(query) - {"limit", "rule_id"}
    if unknown:
        return 400, {"error": f"Unsupported events filter: {sorted(unknown)[0]}"}
    if any(len(values) != 1 for values in query.values()):
        return 400, {"error": "Event filters may occur only once"}
    raw_limit = (query.get("limit") or ["25"])[0]
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return 400, {"error": "Event limit must be an integer from 1 to 100"}
    if not 1 <= limit <= 100:
        return 400, {"error": "Event limit must be an integer from 1 to 100"}
    forwarded = [("limit", str(limit))]
    rule_id = (query.get("rule_id") or [""])[0].strip()
    if "rule_id" in query and not rule_id:
        return 400, {"error": "rule_id cannot be blank"}
    if rule_id:
        if not RULE_ID.fullmatch(rule_id):
            return 400, {"error": "Invalid rule_id"}
        forwarded.append(("rule_id", rule_id))
    return _core_json(
        f"auto_motion_lights/events?{urlencode(forwarded)}", user_id=user_id
    )


def core_validate(
    payload: dict[str, object], *, user_id: str
) -> tuple[int, dict[str, object]]:
    if set(payload) - {"draft", "rule_id", "direct_inputs"} or not isinstance(
        payload.get("draft"), dict
    ):
        return 400, {"error": "Validation requires a draft object and optional rule_id"}
    if (
        "rule_id" in payload
        and payload["rule_id"] is not None
        and not RULE_ID.fullmatch(str(payload["rule_id"]))
    ):
        return 400, {"error": "Invalid rule_id"}
    if "direct_inputs" in payload and not isinstance(payload["direct_inputs"], dict):
        return 400, {"error": "direct_inputs must be an object"}
    return _core_json(
        "auto_motion_lights/rules/validate",
        user_id=user_id,
        method="POST",
        payload=payload,
    )


def core_create(
    payload: dict[str, object], *, user_id: str
) -> tuple[int, dict[str, object]]:
    if set(payload) not in ({"draft"}, {"draft", "direct_inputs"}) or not isinstance(
        payload.get("draft"), dict
    ):
        return 400, {"error": "Create requires a draft object"}
    if "direct_inputs" in payload and not isinstance(payload["direct_inputs"], dict):
        return 400, {"error": "direct_inputs must be an object"}
    return _core_json(
        "auto_motion_lights/rules", user_id=user_id, method="POST", payload=payload
    )


def core_update(
    rule_id: str, payload: dict[str, object], *, user_id: str
) -> tuple[int, dict[str, object]]:
    if not RULE_ID.fullmatch(rule_id):
        return 400, {"error": "Invalid rule_id"}
    if set(payload) not in (
        {"draft", "expected_revision"},
        {"draft", "expected_revision", "direct_inputs"},
    ) or not isinstance(payload.get("draft"), dict):
        return 400, {"error": "Update requires draft and expected_revision"}
    if "direct_inputs" in payload and not isinstance(payload["direct_inputs"], dict):
        return 400, {"error": "direct_inputs must be an object"}
    return _core_json(
        f"auto_motion_lights/rules/{quote(rule_id, safe='._-')}",
        user_id=user_id,
        method="PUT",
        payload=payload,
    )


def core_delete(
    rule_id: str, payload: dict[str, object], *, user_id: str
) -> tuple[int, dict[str, object]]:
    if not RULE_ID.fullmatch(rule_id):
        return 400, {"error": "Invalid rule_id"}
    if set(payload) != {"confirm_name", "expected_revision"} or not isinstance(
        payload.get("confirm_name"), str
    ):
        return 400, {
            "error": "Delete requires exact confirm_name and expected_revision"
        }
    return _core_json(
        f"auto_motion_lights/rules/{quote(rule_id, safe='._-')}",
        user_id=user_id,
        method="DELETE",
        payload=payload,
    )


def _valid_virtual_time(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and isfinite(float(value))
        and value >= 0
    )


def _valid_level(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
        and 0 <= value <= 100
    )


def _simulation_event_error(
    event: Mapping[str, object], *, timeline: bool
) -> str | None:
    base = {"entity_id", "old_state", "new_state", "origin"}
    base |= {"type", "at"} if timeline else {"rule_id"}
    event_kind = event.get("event_kind", "state_changed")
    if event_kind == "state_changed":
        if frozenset(event) not in {
            frozenset(base),
            frozenset(base | {"event_kind"}),
        }:
            return "Simulation event shape is unsupported"
        return None
    if event_kind != "level_changed" or set(event) != base | {
        "event_kind",
        "old_level_pct",
        "new_level_pct",
    }:
        return "Simulation event shape is unsupported"
    if event.get("old_state") != "on" or event.get("new_state") != "on":
        return "Brightness changes require old_state and new_state on"
    if not all(
        _valid_level(event.get(field)) for field in ("old_level_pct", "new_level_pct")
    ):
        return "Simulation level must be a finite percentage from 0 to 100"
    return None


def core_simulate(
    payload: dict[str, object], *, user_id: str
) -> tuple[int, dict[str, object]]:
    allowed = {
        "rule_id",
        "entity_id",
        "old_state",
        "new_state",
        "origin",
        "steps",
        "event_kind",
        "old_level_pct",
        "new_level_pct",
    }
    if set(payload) - allowed:
        return 400, {"error": "Simulation contains unsupported fields"}
    if not RULE_ID.fullmatch(str(payload.get("rule_id") or "")):
        return 400, {"error": "Simulation requires a valid rule_id"}
    if "steps" not in payload:
        if error := _simulation_event_error(payload, timeline=False):
            return 400, {"error": error}
        return _core_json(
            "auto_motion_lights/simulate",
            user_id=user_id,
            method="POST",
            payload=payload,
        )
    if set(payload) != {"rule_id", "steps"}:
        return 400, {"error": "Timeline simulation accepts only rule_id and steps"}
    steps = payload["steps"]
    if not isinstance(steps, list) or not steps or len(steps) > 100:
        return 400, {"error": "Timeline requires between 1 and 100 steps"}
    prior_at = 0.0
    for step in steps:
        if not isinstance(step, dict):
            return 400, {"error": "Simulation step type is unsupported"}
        step_type = step.get("type")
        if not isinstance(step_type, str) or step_type not in {
            "event",
            "advance",
            "control",
        }:
            return 400, {"error": "Simulation step type is unsupported"}
        at = step.get("at")
        if not _valid_virtual_time(at):
            return 400, {"error": "Simulation step time is invalid"}
        if float(at) < prior_at:
            return 400, {"error": "Simulation steps must be ordered by time"}
        prior_at = float(at)
        if step_type == "event":
            if error := _simulation_event_error(step, timeline=True):
                return 400, {"error": error}
            continue
        if step_type == "advance":
            if set(step) != {"type", "at"}:
                return 400, {"error": "Simulation step contains unsupported fields"}
            continue
        if set(step) != {"type", "at", "flag", "enabled"}:
            return 400, {"error": "Simulation step contains unsupported fields"}
        flag = step["flag"]
        if not isinstance(flag, str) or flag not in {
            "paused",
            "activation_disabled",
            "off_disabled",
        }:
            return 400, {"error": "Simulation control flag is unsupported"}
        if not isinstance(step["enabled"], bool):
            return 400, {"error": "Simulation control enabled must be boolean"}
    return _core_json(
        "auto_motion_lights/simulate", user_id=user_id, method="POST", payload=payload
    )


def ingress_user_id(client_ip: str, headers: Mapping[str, str]) -> str | None:
    """Return the Supervisor-derived user, or an explicitly enabled local QA user."""
    if client_ip == INGRESS_PROXY:
        return str(headers.get(INGRESS_USER_HEADER, "")).strip() or None
    if client_ip in LOCAL_CLIENTS and os.environ.get("AML_DEV_MODE") == "1":
        return os.environ.get("AML_DEV_USER_ID", "dev-admin").strip() or None
    return None


def root_page() -> str:
    """Return the selector-first rule editor; no configuration JSON is exposed."""
    message = html.escape(str(status_payload()["message"]))
    page = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Auto Motion Lights</title>
<style>
:root { color-scheme: light dark; font-family: system-ui, sans-serif; } body { max-width:78rem; margin:2rem auto; padding:0 1rem 3rem; }
.badge { display:inline-block; color:#5c4300; background:#fff0b3; padding:.35rem .7rem; border-radius:999px; font-weight:700; } .notice,.warning { border-left:.3rem solid #d3a100; padding:.8rem 1rem; background:color-mix(in srgb,Canvas 92%,#d3a100); } .warning { border-color:#b54708; }
.grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(14rem,1fr)); gap:.8rem; margin:1rem 0; } label span { display:block; font-size:.85rem; font-weight:700; margin-bottom:.25rem; } select,input { box-sizing:border-box; width:100%; padding:.6rem; } button { padding:.65rem 1rem; margin:.2rem; }
fieldset { border:1px solid color-mix(in srgb,CanvasText 20%,Canvas); border-radius:.55rem; margin:1rem 0; padding:1rem; } legend { font-weight:700; padding:0 .4rem; } .entities { display:grid; grid-template-columns:repeat(auto-fit,minmax(20rem,1fr)); gap:.65rem; list-style:none; padding:0; }
.entity { border:1px solid color-mix(in srgb,CanvasText 20%,Canvas); border-radius:.55rem; padding:.8rem; } .entity label { display:grid; grid-template-columns:auto 1fr; gap:.65rem; } .entity input { width:auto; } .meta,.muted { color:color-mix(in srgb,CanvasText 65%,Canvas); font-size:.82rem; } .repair { color:#b54708; font-weight:700; }
.toolbar { display:flex; flex-wrap:wrap; align-items:center; gap:.4rem; } .danger { border-color:#b42318; color:#b42318; } .decision { border:1px solid color-mix(in srgb,CanvasText 20%,Canvas); border-radius:.55rem; padding:1rem; } .safe { color:#2e7d32; font-weight:700; } pre { white-space:pre-wrap; background:color-mix(in srgb,CanvasText 8%,Canvas); padding:1rem; border-radius:.5rem; }
.command-pilot { border:.25rem solid #b42318; border-radius:.65rem; padding:1rem; margin:1rem 0; background:color-mix(in srgb,Canvas 91%,#b42318); } .command-pilot h2,.command-pilot strong { color:#b42318; } .command-pilot label.check { display:grid; grid-template-columns:auto 1fr; gap:.55rem; align-items:start; margin:.55rem 0; } .command-pilot label.check input { width:auto; margin-top:.2rem; } .pilot-disarm { background:#b42318; color:white; border:.18rem solid #7a1610; font-size:1.05rem; font-weight:800; }
</style></head><body>
<h1>Auto Motion Lights</h1><p class="badge">Default-unarmed command pilot</p><p class="notice">__MESSAGE__ The rule editor is selector-first and uses Home Assistant’s filtered catalog.</p>
<section id="command-pilot" class="command-pilot" aria-labelledby="pilot-heading"><h2 id="pilot-heading">COMMAND PILOT — LIVE DEVICE COMMANDS</h2><p><strong>Red means caution.</strong> The pilot is unarmed by default, controls only one saved rule, and expires after 15 minutes.</p><p id="pilot-status" aria-live="polite">Loading Command Pilot status…</p><div class="grid"><label><span>Saved rule to test</span><select id="pilot-rule"><option value="">Choose a saved rule</option></select></label><label><span>Type the exact rule name</span><input id="pilot-name" autocomplete="off"></label></div><p>Expiry: <strong id="pilot-expiry">Not armed</strong> · Commands sent: <strong id="pilot-count">0</strong></p><p>Last error: <span id="pilot-error">None</span></p><label class="check"><input id="pilot-ack-live" type="checkbox"><span>I understand this will send live commands to the selected devices.</span></label><label class="check"><input id="pilot-ack-old" type="checkbox"><span>I have disarmed the old controller for this rule.</span></label><label class="check"><input id="pilot-ack-backup" type="checkbox"><span>I have verified a current backup and rollback path.</span></label><div class="toolbar"><button id="pilot-arm" type="button" class="danger" disabled>Arm for 15 minutes</button><button id="pilot-disarm" type="button" class="pilot-disarm" disabled>DISARM COMMAND PILOT</button></div></section>
<section aria-labelledby="rule-heading"><h2 id="rule-heading">Shadow rule</h2><div class="grid"><label><span>Existing rule</span><select id="rule-select"><option value="">New shadow rule</option></select></label><label><span>Rule name</span><input id="rule-name" required placeholder="Hallway at night"></label><label><span>Area scope</span><select id="rule-area" multiple size="4"></select></label></div><p id="rule-status" class="muted" aria-live="polite">Loading rules…</p><p id="repair" class="warning" hidden></p>
<fieldset><legend>Controlled outputs</legend><p class="muted">Only controlled output capabilities appear. Choose Act, Off, and Force per device.</p><label><span>Search outputs</span><input id="output-search" type="search" placeholder="Device or entity name"></label><div id="outputs" class="entities"></div><p id="outputs-status" class="muted"></p></fieldset>
<fieldset><legend>Means to Activate</legend><p class="muted">Additional activation rules are preserved when you edit and save this shadow rule.</p><div class="grid"><label><span>Activation source</span><select id="activation-field"><option value="activation_motion_entities">Motion sensors</option><option value="activation_contact_open_entities">Contact sensors (open)</option><option value="activation_illuminance_entities">Illuminance sensors</option><option value="activation_presence_entities">Presence</option><option value="activation_switch_on_entities">Switch events (on)</option><option value="activation_switch_off_entities">Switch events (off)</option></select></label><label><span>Activation delay (seconds)</span><input id="activation-delay" type="number" min="0" step="0.1" value="0"></label></div><ul id="activation-entities" class="entities"></ul><p id="activation-status" class="muted"></p></fieldset>
<fieldset><legend>Means to Turn Off</legend><div class="grid"><label><span>Turn-off source</span><select id="turnoff-field"><option value="turn_off_motion_entities">Any motion becomes inactive</option><option value="all_motion_stay_entities">All motion stays inactive</option><option value="blocking_motion_entities">Motion that blocks other turn-off means</option><option value="turn_off_contact_closed_entities">Contact sensors (closed)</option><option value="turn_off_illuminance_entities">Illuminance sensors</option><option value="turn_off_presence_entities">Presence</option><option value="turn_off_switch_on_entities">Switch events (on)</option><option value="turn_off_switch_off_entities">Switch events (off)</option></select></label><label><span>Turn-off delay (seconds)</span><input id="turnoff-delay" type="number" min="0" step="0.1" value="300"></label><label><span>All-motion stay (seconds)</span><input id="motion-stay" type="number" min="0" step="0.1" value="0"></label><label><span>Elapsed turn-off (seconds)</span><input id="elapsed-turnoff" type="number" min="0" step="0.1" value="0"></label><label><span>Elapsed timer starts from</span><select id="elapsed-from"><option value="last">Most recent accepted activation</option><option value="first">First accepted activation</option></select></label><label><span>Block while a stay is pending</span><input id="block-stays" type="checkbox"></label><label><span>Block while selected motion is active</span><input id="block-motion" type="checkbox"></label></div><ul id="turnoff-entities" class="entities"></ul><p id="turnoff-status" class="muted"></p></fieldset>
<fieldset><legend>Vacancy cleanup and blockers</legend><p class="muted">These settings change when an automatic action is allowed; they are not additional Turn Off means.</p><div class="grid"><label><span>Never turn lights on from activation means</span><input id="do-not-activate" type="checkbox"></label><label><span>Allow vacancy cleanup of manually-on Off devices</span><input id="turn-off-even-if-partial" type="checkbox"></label><label><span>Keep a manual turn-off lockout</span><input id="manual-off-lockout" type="checkbox"></label><label><span>Keep a manual brightness override</span><input id="manual-level-override" type="checkbox"></label></div><label><span>Devices that block Turn Off</span></label><ul id="turnoff-block-entities" class="entities"></ul><p id="turnoff-block-status" class="muted"></p><label><span>Devices that mean everything is off</span></label><ul id="all-off-entities" class="entities"></ul><p id="all-off-status" class="muted"></p></fieldset>
<fieldset><legend>Event-origin policy</legend><div class="grid"><label><span>Activation switch ON</span><select data-policy="activation_switch_on_origin"><option value="any_external">Any external event</option><option value="physical_only">Physical interaction only</option></select></label><label><span>Activation switch OFF</span><select data-policy="activation_switch_off_origin"><option value="any_external">Any external event</option><option value="physical_only">Physical interaction only</option></select></label><label><span>Turn-off switch ON</span><select data-policy="turn_off_switch_on_origin"><option value="any_external">Any external event</option><option value="physical_only">Physical interaction only</option></select></label><label><span>Turn-off switch OFF</span><select data-policy="turn_off_switch_off_origin"><option value="any_external">Any external event</option><option value="physical_only">Physical interaction only</option></select></label><label><span>Manual turn-off origin filter</span><select data-policy="manual_off_origin"><option value="any_external">Any external event</option><option value="physical_only">Physical interaction only</option></select></label><label><span>Manual brightness origin filter</span><select data-policy="manual_level_origin"><option value="any_external">Any external event</option><option value="physical_only">Physical interaction only</option></select></label></div></fieldset>
<div class="toolbar"><button id="validate" type="button">Validate draft</button><button id="save" type="button">Save shadow rule</button><button id="delete" type="button" class="danger" disabled>Delete existing rule…</button><span id="save-status" aria-live="polite"></span></div><div id="delete-confirm" class="warning" hidden><label><span>Type the exact rule name to confirm deletion</span><input id="delete-name" autocomplete="off"></label><div class="toolbar"><button id="confirm-delete" type="button" class="danger">Confirm deletion</button><button id="cancel-delete" type="button">Cancel</button></div></div></section>
<section aria-labelledby="simulation-heading"><h2 id="simulation-heading">Provenance-aware shadow simulation</h2><p>This evaluates the real reducer. Effects remain suppressed.</p><div class="grid"><label><span>Rule</span><select id="simulation-rule"><option value="">Choose a rule</option></select></label><label><span>Event entity</span><select id="simulation-entity"><option value="">Choose an entity</option></select></label><label><span>Origin</span><select id="origin"><option value="physical">Physical interaction (explicit)</option><option value="dashboard">Home Assistant app or dashboard</option><option value="automation">Automation</option><option value="digital">Other explicit digital control</option><option value="unknown">Unknown / context dropped</option><option value="controller">Auto Motion Lights controller</option><option value="voice">Voice assistant</option><option value="activator">Room activator</option></select></label><label><span>Event kind</span><select id="event-kind"><option value="state_changed">State change</option><option value="level_changed">Brightness change</option></select></label><label id="old-level-wrap" hidden><span>Brightness before (%)</span><input id="old-level" type="number" min="0" max="100" step="0.1"></label><label id="new-level-wrap" hidden><span>Brightness after (%)</span><input id="new-level" type="number" min="0" max="100" step="0.1"></label><label><span>Old state</span><select id="old-state"><option value="off">off</option><option value="on">on</option></select></label><label><span>New state</span><select id="new-state"><option value="on">on</option><option value="off">off</option></select></label></div><fieldset><legend>Simple timeline</legend><p class="muted">Queue changes in order, then run them against the selected rule. For manual latch tests, activate the room earlier in the timeline; a single event starts with no prior runtime state.</p><div class="grid"><label><span>At second</span><input id="timeline-at" type="number" min="0" step="0.1" value="0"></label><label><span>App or operation control</span><select id="timeline-control"><option value="paused">Pause app</option><option value="paused:off">Resume app</option><option value="activation_disabled">Disable Activation</option><option value="activation_disabled:off">Enable Activation</option><option value="off_disabled">Disable Turn Off</option><option value="off_disabled:off">Enable Turn Off</option></select></label></div><button id="queue-event" type="button">Queue event</button><button id="advance-clock" type="button">Advance clock</button><button id="queue-control" type="button">Queue control change</button><button id="clear-timeline" type="button">Clear timeline</button><ol id="timeline-steps"></ol><button id="run-timeline" type="button">Run timeline</button></fieldset><button id="simulate" type="button">Simulate event now</button><section id="trace" class="decision" aria-live="polite"><p><strong id="trace-summary">Choose an entity and rule.</strong></p><p id="trace-reason"></p><p id="trace-targets"></p><ol id="trace-steps"></ol><p class="safe">No device command was sent.</p><details><summary>Technical trace</summary><pre id="trace-json"></pre></details></section></section>
<section aria-labelledby="events-heading"><h2 id="events-heading">Recent real shadow events</h2><p class="muted">These are observed Home Assistant events and internal shadow timer deadlines evaluated by the reducer. Refresh manually to load the latest records. A user or parent context is only a causality hint; it does not prove dashboard, automation, voice, or physical control.</p><div class="toolbar"><label><span>Rule filter</span><select id="events-rule"><option value="">All rules</option></select></label><button id="events-refresh" type="button">Refresh events</button></div><p id="events-status" class="muted" aria-live="polite">Refresh to load recent events.</p><ol id="events-list"></ol><p class="safe">No device command was sent.</p></section>
<script>
const $ = (id) => document.querySelector(id); const fieldKinds = {activation_motion_entities:'motion',activation_contact_open_entities:'contact',activation_illuminance_entities:'illuminance',activation_presence_entities:'presence',activation_switch_on_entities:'switch',activation_switch_off_entities:'switch',turn_off_motion_entities:'motion',all_motion_stay_entities:'motion',blocking_motion_entities:'motion',turn_off_contact_closed_entities:'contact',turn_off_illuminance_entities:'illuminance',turn_off_presence_entities:'presence',turn_off_switch_on_entities:'switch',turn_off_switch_off_entities:'switch',turn_off_block_on_entities:'stateful',all_off_entities:'stateful'}; const state={rules:[],currentId:'',selected:{},baseConfig:{},levels:{},ruleWarnings:[],outputs:{controlled:new Set(),act:new Set(),off:new Set(),force:new Set()},catalogs:{},areaId:'',areaIds:new Set()}; const selectedFor=(field)=>state.selected[field]||(state.selected[field]=new Set()); const selectedOutputIds=()=>[...new Set([...state.outputs.controlled,...state.outputs.act,...state.outputs.off,...state.outputs.force])]; const selectedAllEntityIds=()=>[...new Set(Object.values(state.selected).flatMap((set)=>[...set]).concat(selectedOutputIds()))]; const addRetained=(params,ids)=>ids.forEach((id)=>params.append('retained',id)); const setText=(id,value)=>$(id).textContent=value; const durationSeconds=(value)=>Number(value?.days||0)*86400+Number(value?.hours||0)*3600+Number(value?.minutes||0)*60+Number(value?.seconds||0)+Number(value?.milliseconds||0)/1000; async function responseJson(response){const text=await response.text();if(!text)return {};try{return JSON.parse(text);}catch{return {error:text||`HTTP ${response.status}`};}}
async function getCatalog(kind,target){const key=`${kind}|${state.areaId}`;let data=state.catalogs[key];if(!data){const params=new URLSearchParams({kind});if(state.areaId)params.set('area_id',state.areaId);addRetained(params,selectedAllEntityIds());const response=await fetch(`api/catalog?${params}`,{cache:'no-store'});data=await responseJson(response);if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);state.catalogs[key]=data;}renderCatalog(data,target);return data;}
function renderCatalog(data,target){const field=target.dataset.field||(target.id==='outputs'?'outputs':'');if(!field)return;const set=field==='outputs'?null:selectedFor(field);const query=field==='outputs'?($('#output-search')?.value||'').trim().toLowerCase():'';target.replaceChildren();for(const row of (data.entities||[])){if(query&&!`${row.name} ${row.entity_id}`.toLowerCase().includes(query))continue;const item=document.createElement('li');item.className='entity';const label=document.createElement('label');const box=document.createElement('input');box.type='checkbox';box.value=row.entity_id;box.checked=field==='outputs'?selectedOutputIds().includes(row.entity_id):set.has(row.entity_id);box.addEventListener('change',()=>{if(field==='outputs'){if(box.checked)state.outputs.controlled.add(row.entity_id);else{state.outputs.controlled.delete(row.entity_id);state.outputs.act.delete(row.entity_id);state.outputs.off.delete(row.entity_id);state.outputs.force.delete(row.entity_id);}}else if(box.checked)set.add(row.entity_id);else set.delete(row.entity_id);renderCatalog(data,target);renderOutputs();updateDraftWarning();});const body=document.createElement('div');const title=document.createElement('strong');title.textContent=row.name;const meta=document.createElement('div');meta.className='meta';meta.textContent=`${row.entity_id} · ${row.integration||'unknown integration'}`;body.append(title,meta);if(row.needs_repair?.length){const repair=document.createElement('div');repair.className='repair';repair.textContent=`Needs repair: ${row.needs_repair.join(', ')}`;body.append(repair);}label.append(box,body);item.append(label);target.append(item);}}
function renderOutputs(){const target=$('#outputs');target.dataset.field='outputs';const data=state.catalogs[`controlled|${state.areaId}`];if(data){renderCatalog(data,target);for(const item of target.querySelectorAll('.entity')){const main=item.querySelector('input');const id=main.value;const levelLabel=document.createElement('label');levelLabel.hidden=!id.startsWith('light.');const levelText=document.createElement('span');levelText.textContent='Activation level percent';const level=document.createElement('input');level.type='number';level.min=0;level.max=100;level.step=.1;level.placeholder='0 to 100';level.value=state.levels?.[id]??'';level.disabled=!state.outputs.act.has(id);const updateLevel=()=>{if(!state.levels)state.levels={};const raw=level.value.trim();if(raw===''){delete state.levels[id];setText('#outputs-status',`${selectedOutputIds().length} controlled outputs selected`);return;}const value=Number(raw);if(!Number.isFinite(value)||value<0||value>100){level.value=state.levels?.[id]??'';setText('#outputs-status','Activation level must be from 0 to 100.');level.focus();return;}state.levels[id]=value;};level.addEventListener('input',updateLevel);level.addEventListener('change',updateLevel);levelLabel.append(levelText,level);item.append(levelLabel);const checks=document.createElement('div');checks.className='toolbar';for(const [role,labelText] of [['act','Act'],['off','Off'],['force','Force']]){const label=document.createElement('label');label.append(`${labelText} `);const input=document.createElement('input');input.type='checkbox';input.dataset.output=role;input.dataset.id=id;input.checked=state.outputs[role].has(id);input.addEventListener('change',()=>{const set=state.outputs[role];if(input.checked){set.add(id);state.outputs.controlled.add(id);main.checked=true;}else set.delete(id);if(role==='act')level.disabled=!input.checked;setText('#outputs-status',`${selectedOutputIds().length} controlled outputs selected`);updateDraftWarning();});label.append(input);checks.append(label);}item.append(checks);}}setText('#outputs-status',`${selectedOutputIds().length} controlled outputs selected`);}
async function loadField(field,target,statusId){if(target.id==='turnoff-field')target=$('#turnoff-entities');target.dataset.field=field;try{const data=await getCatalog(fieldKinds[field],target);setText(statusId,`${data.entities?.length||0} eligible devices; selections persist when you change filters`);}catch(error){target.replaceChildren();setText(statusId,`Catalog unavailable: ${error.message}`);}}
async function loadAreas(){try{const outputTarget=$('#outputs');outputTarget.dataset.field='outputs';const data=await getCatalog('controlled',outputTarget);const area=$('#rule-area');area.replaceChildren();for(const item of data.areas||[]){const option=new Option(item.name,item.area_id);option.selected=state.areaIds.has(item.area_id);area.add(option);}renderOutputs();loadField('turn_off_block_on_entities',$('#turnoff-block-entities'),'#turnoff-block-status');loadField('all_off_entities',$('#all-off-entities'),'#all-off-status');}catch(error){setText('#outputs-status',`Catalog unavailable: ${error.message}`);}}
function activationLevelsFromForm(){return Object.fromEntries(Object.entries(state.levels||{}).filter(([id,value])=>state.outputs.act.has(id)&&id.startsWith('light.')&&Number.isFinite(value)&&value>=0&&value<=100));}
function draftFromForm(){const draft=JSON.parse(JSON.stringify(state.baseConfig||{}));delete draft.rule_id;delete draft.device_rows;Object.assign(draft,{name:$('#rule-name').value.trim(),area_ids:[...state.areaIds],controlled_entities:selectedOutputIds(),activate_entities:[...state.outputs.act],off_entities:[...state.outputs.off],force_entities:[...state.outputs.force],activation_delay:{seconds:Number($('#activation-delay').value||0)},turn_off_delay:{seconds:Number($('#turnoff-delay').value||0)},motion_stay:{seconds:Number($('#motion-stay').value||0)},elapsed_turn_off:{seconds:Number($('#elapsed-turnoff').value||0)},elapsed_from:$('#elapsed-from').value,block_while_stays_pending:$('#block-stays').checked,block_while_motion_active:$('#block-motion').checked,do_not_activate:$('#do-not-activate').checked,turn_off_even_if_partial:$('#turn-off-even-if-partial').checked,manual_off_lockout:$('#manual-off-lockout').checked,manual_level_override:$('#manual-level-override').checked,activation_levels:activationLevelsFromForm()});for(const [field,set] of Object.entries(state.selected))draft[field]=[...set];for(const select of document.querySelectorAll('[data-policy]'))draft[select.dataset.policy]=select.value;return draft;}
function resetEditor(config={}){state.baseConfig=JSON.parse(JSON.stringify(config||{}));state.selected={};state.levels={...(config.activation_levels||{})};state.outputs={controlled:new Set(config.controlled_entities||[]),act:new Set(config.activate_entities||[]),off:new Set(config.off_entities||[]),force:new Set(config.force_entities||[])};for(const [key,value] of Object.entries(config))if(key.endsWith('_entities')&&key!=='controlled_entities')state.selected[key]=new Set(Array.isArray(value)?value:[]);state.areaIds=new Set(config.area_ids||[]);state.areaId=state.areaIds.size===1?[...state.areaIds][0]:'';$('#rule-name').value=config.name||'';$('#activation-delay').value=durationSeconds(config.activation_delay);$('#turnoff-delay').value=durationSeconds(config.turn_off_delay||{minutes:5});$('#motion-stay').value=durationSeconds(config.motion_stay);$('#elapsed-turnoff').value=durationSeconds(config.elapsed_turn_off);$('#elapsed-from').value=config.elapsed_from||'last';$('#block-stays').checked=Boolean(config.block_while_stays_pending);$('#block-motion').checked=Boolean(config.block_while_motion_active);$('#do-not-activate').checked=Boolean(config.do_not_activate);$('#turn-off-even-if-partial').checked=Boolean(config.turn_off_even_if_partial);$('#manual-off-lockout').checked=Boolean(config.manual_off_lockout);$('#manual-level-override').checked=Boolean(config.manual_level_override);for(const select of document.querySelectorAll('[data-policy]'))select.value=config[select.dataset.policy]||'any_external';state.catalogs={};loadAreas();loadField($('#activation-field').value,$('#activation-entities'),'#activation-status');loadField($('#turnoff-field').value,$('#turnoff-entities'),'#turnoff-status');loadField('turn_off_block_on_entities',$('#turnoff-block-entities'),'#turnoff-block-status');loadField('all_off_entities',$('#all-off-entities'),'#all-off-status');updateDraftWarning();}
function updateDraftWarning(){const box=$('#repair');const refs=selectedAllEntityIds();const missing=[...new Set(refs.filter((id)=>!id.includes('.')))];const warnings=(state.ruleWarnings||[]).map((warning)=>`${warning.code?.replaceAll('_',' ')||'review needed'}${warning.entity_id?`: ${warning.entity_id}`:''}`);const messages=[...(missing.length?[`invalid entity: ${missing.join(', ')}`]:[]),...warnings];if(messages.length){box.hidden=false;box.textContent=`Review before relying on this rule: ${messages.join('; ')}`;}else{box.hidden=true;box.textContent='';}}
function applyRule(rule){state.currentId=rule?.rule_id||'';state.ruleWarnings=rule?.warnings||[];$('#delete-confirm').hidden=true;$('#delete-name').value='';resetEditor(rule?.config||rule||{});$('#delete').disabled=!state.currentId;$('#rule-select').value=state.currentId;setText('#rule-status',state.currentId?`Editing ${rule.name||'shadow rule'} (revision ${rule.revision??'unknown'})`:'New shadow rule');}
async function loadRules(){try{const response=await fetch('api/rules',{cache:'no-store'});const data=await responseJson(response);if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);state.rules=data.rules||[];$('#rule-select').replaceChildren(new Option('New shadow rule',''));$('#simulation-rule').replaceChildren(new Option('Choose a rule',''));$('#events-rule').replaceChildren(new Option('All rules',''));for(const item of state.rules){$('#rule-select').add(new Option(item.name,item.rule_id));$('#simulation-rule').add(new Option(item.name,item.rule_id));$('#events-rule').add(new Option(item.name,item.rule_id));}applyRule(null);}catch(error){$('#rule-select').replaceChildren(new Option(`Rules unavailable: ${error.message}`,''));$('#simulation-rule').replaceChildren(new Option('Rules unavailable',''));setText('#rule-status',`Rules unavailable: ${error.message}`);}}
function currentRule(){return state.rules.find((item)=>item.rule_id===state.currentId);} async function sendDraft(path,method,body){const response=await fetch(path,{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const data=await responseJson(response);if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);return data;}
async function validateDraft(){try{const data=await sendDraft('api/rules/validate','POST',{draft:draftFromForm(),...(state.currentId?{rule_id:state.currentId}:{})});state.ruleWarnings=data.warnings||[];updateDraftWarning();setText('#save-status',data.valid===false?`Draft needs repair: ${(data.errors||[]).join(', ')||'see validation result'}`:(state.ruleWarnings.length?'Draft is valid, with review warnings shown above.':'Draft is valid. Validation does not arm Command Pilot.'));}catch(error){setText('#save-status',`Validation failed: ${error.message}`);}}
async function saveDraft(){try{const draft=draftFromForm();const rule=currentRule();const data=state.currentId?await sendDraft(`api/rules/${encodeURIComponent(state.currentId)}`,'PUT',{draft,expected_revision:rule?.revision}):await sendDraft('api/rules','POST',{draft});setText('#save-status','Saved. Rule changes do not arm Command Pilot.');await loadRules();const id=data.rule_id||data.rule?.rule_id||state.currentId;const saved=state.rules.find((item)=>item.rule_id===id);if(saved)applyRule(saved);}catch(error){setText('#save-status',`Save failed: ${error.message}`);}}
function showDeleteConfirmation(){const rule=currentRule();if(!rule)return;$('#delete-confirm').hidden=false;$('#delete-name').value='';$('#delete-name').placeholder=rule.name;$('#delete-name').focus();} function cancelDelete(){ $('#delete-confirm').hidden=true;$('#delete-name').value='';setText('#save-status','Delete cancelled.');} async function confirmDelete(){const rule=currentRule();if(!rule)return;const typed=$('#delete-name').value;if(typed!==rule.name){setText('#save-status','Delete cancelled: exact name did not match.');return;}try{await sendDraft(`api/rules/${encodeURIComponent(rule.rule_id)}`,'DELETE',{confirm_name:typed,expected_revision:rule.revision});setText('#save-status','Rule deleted.');$('#delete-confirm').hidden=true;await loadRules();}catch(error){setText('#save-status',`Delete failed: ${error.message}`);}}
function entityLabel(entityId){for(const data of Object.values(state.catalogs)){const row=(data?.entities||[]).find((item)=>item.entity_id===entityId);if(row)return row.name||entityId;}return entityId;} async function loadSimulationEntities(){const rule=state.rules.find((item)=>item.rule_id===$('#simulation-rule').value);const config=rule?.config||{};const ids=[...new Set(Object.entries(config).filter(([key,value])=>key.endsWith('_entities')&&Array.isArray(value)).flatMap(([,value])=>value))];const select=$('#simulation-entity');select.replaceChildren(new Option('Choose an entity',''));for(const id of ids)select.add(new Option(entityLabel(id),id));}
function renderEvents(data){const list=$('#events-list');list.replaceChildren();const events=data.events||[];const timerNote=data.autonomous_timers?' Autonomous shadow timers are running; device effects remain suppressed.':'';if(!events.length){setText('#events-status',`No real shadow events have been recorded yet.${timerNote}`);return;}setText('#events-status',`${events.length} recent event${events.length===1?'':'s'} loaded.${timerNote}`);for(const event of events){const item=document.createElement('li');const timerTick=event.event_kind==='timer_tick'||event.input_kind==='timer_tick';const subject=timerTick?`Shadow timer ${event.timer_name||'deadline'}`:entityLabel(event.entity_id||'unknown entity');const transition=timerTick?`deadline ${event.timer_deadline??event.reducer_at??'unknown'} evaluated`:event.event_kind==='level_changed'?`brightness ${event.old_level_pct}% -> ${event.new_level_pct}%`:`${event.old_state||'unknown'} -> ${event.new_state||'unknown'}`;const decisions=(event.decisions||[]).map((decision)=>`${decision.operation||'no action'}: ${decision.reason||'completed'}`).join('; ')||'No matched action';const effects=(event.effects||[]).length?` Effects: ${event.effects.length}.`:'';const runtime=event.runtime||{};const observed=event.observed_at&&Number.isFinite(Date.parse(event.observed_at))?`${new Date(event.observed_at).toLocaleString()} — `:'';const origin=event.origin_label||event.origin||'unknown';item.textContent=`${observed}${subject}: ${transition}. Origin: ${origin} (${event.origin_confidence||'unknown'}). ${decisions}.${effects} Paused: ${Boolean(runtime.paused)}; Activation disabled: ${Boolean(runtime.activation_disabled)}; Turn Off disabled: ${Boolean(runtime.off_disabled)}; Manual-off lockout: ${Boolean(runtime.manual_off_latched)}; Manual level override: ${Boolean(runtime.manual_level_override_latched)}.`;list.append(item);}} async function loadEvents(){setText('#events-status','Loading recent events…');try{const params=new URLSearchParams({limit:'25'});if($('#events-rule').value)params.set('rule_id',$('#events-rule').value);const response=await fetch(`api/events?${params}`,{cache:'no-store'});const data=await responseJson(response);if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);renderEvents(data);}catch(error){setText('#events-status',`Recent events unavailable: ${error.message}`);$('#events-list').replaceChildren();}} const timeline=[]; function renderTimeline(){const list=$('#timeline-steps');list.replaceChildren();timeline.forEach((step,index)=>{const item=document.createElement('li');item.textContent=step.type==='advance'?`Advance clock to second ${step.at}`:step.type==='control'?`At second ${step.at}: ${step.flag==='paused'?(step.enabled?'Pause app':'Resume app'):step.flag==='activation_disabled'?(step.enabled?'Disable Activation':'Enable Activation'):(step.enabled?'Disable Turn Off':'Enable Turn Off')}`:step.event_kind==='level_changed'?`At second ${step.at}: ${entityLabel(step.entity_id)} brightness ${step.old_level_pct}% -> ${step.new_level_pct}% (${step.origin})`:`At second ${step.at}: ${entityLabel(step.entity_id)} changes from ${step.old_state||'unknown'} to ${step.new_state} (${step.origin})`;const remove=document.createElement('button');remove.type='button';remove.textContent='Remove';remove.addEventListener('click',()=>{timeline.splice(index,1);renderTimeline();});item.append(' ',remove);list.append(item);});} function timelineAt(){const value=Number($('#timeline-at').value);return Number.isFinite(value)&&value>=0?value:null;} function eventDetails(){const eventKind=$('#event-kind').value;const detail={event_kind:eventKind,old_state:eventKind==='level_changed'?'on':$('#old-state').value,new_state:eventKind==='level_changed'?'on':$('#new-state').value,origin:$('#origin').value};if(eventKind==='level_changed'){const oldRaw=$('#old-level').value.trim();const newRaw=$('#new-level').value.trim();if(!oldRaw||!newRaw)throw new Error('Enter both brightness values from 0 to 100.');const oldLevel=Number(oldRaw);const newLevel=Number(newRaw);if(!Number.isFinite(oldLevel)||!Number.isFinite(newLevel)||oldLevel<0||oldLevel>100||newLevel<0||newLevel>100)throw new Error('Enter brightness values from 0 to 100.');detail.old_level_pct=oldLevel;detail.new_level_pct=newLevel;}return detail;} function toggleLevelInputs(){const levelChange=$('#event-kind').value==='level_changed';$('#old-level-wrap').hidden=!levelChange;$('#new-level-wrap').hidden=!levelChange;$('#old-state').disabled=levelChange;$('#new-state').disabled=levelChange;if(levelChange){$('#old-state').value='on';$('#new-state').value='on';}} function queueEvent(){const entityId=$('#simulation-entity').value;const at=timelineAt();if(!entityId){setText('#trace-summary','Choose an event entity first.');return;}if(at===null){setText('#trace-summary','Enter a valid nonnegative second.');return;}try{timeline.push({type:'event',at,entity_id:entityId,...eventDetails()});timeline.sort((a,b)=>a.at-b.at);renderTimeline();}catch(error){setText('#trace-summary','Event was not queued.');setText('#trace-reason',error.message);}} function queueControl(){const choice=$('#timeline-control').value.split(':');const at=timelineAt();if(at===null){setText('#trace-summary','Enter a valid nonnegative second.');return;}timeline.push({type:'control',at,flag:choice[0],enabled:choice[1]!=='off'});timeline.sort((a,b)=>a.at-b.at);renderTimeline();} function advanceClock(){const at=timelineAt();if(at===null){setText('#trace-summary','Enter a valid nonnegative second.');return;}timeline.push({type:'advance',at});timeline.sort((a,b)=>a.at-b.at);renderTimeline();} function renderTimelineResults(data){const list=$('#trace-steps');list.replaceChildren();for(const result of data.transitions||[]){const item=document.createElement('li');const decisions=result.decisions||[];const latchOnly=decisions.length===0&&result.effects?.length===1&&result.effects[0].kind==='latch_state';const summary=decisions.length?decisions.map((decision)=>{const targets=Array.isArray(decision.targets)&&decision.targets.length?` (${decision.targets.map(entityLabel).join(', ')})`:'';return `${decision.operation}: ${decision.reason||'completed'}${targets}`;}).join('; '):result.input?.type==='control'?'control state updated':latchOnly?(result.effects[0].reason||'Manual-control latch changed'):(result.effects?.length?`${result.effects.length} timer or policy effect${result.effects.length===1?'':'s'}`:'no matched action');const stateText=result.state?` [Paused: ${Boolean(result.state.paused)}; Activation disabled: ${Boolean(result.state.activation_disabled)}; Turn Off disabled: ${Boolean(result.state.off_disabled)}; Manual-off lockout: ${Boolean(result.state.manual_off_latched)}; Manual level override: ${Boolean(result.state.manual_level_override_latched)}]`:'';item.textContent=`Second ${result.input?.at??result.state?.now??'?'}: ${summary}${stateText}`;list.append(item);}}
async function simulate(){const ruleId=$('#simulation-rule').value;const entityId=$('#simulation-entity').value;if(!ruleId||!entityId){setText('#trace-summary','Nothing was simulated.');setText('#trace-reason','Choose a shadow rule and event entity.');return;}try{const data=await sendDraft('api/simulate','POST',{rule_id:ruleId,entity_id:entityId,old_state:$('#old-state').value,new_state:$('#new-state').value,...eventDetails()});const decision=typeof data.decision==='object'?data.decision:{operation:data.decision,reason:data.reason,targets:data.targets};const summaries={activate:'Would activate in shadow mode',turn_off:'Would turn off in shadow mode',conflict:'Conflicting match — no action',none:'No action'};setText('#trace-summary',summaries[decision.operation]||'Simulation complete');setText('#trace-reason',decision.reason?`Why: ${decision.reason}`:'');setText('#trace-targets',Array.isArray(decision.targets)&&decision.targets.length?`Affected if armed later: ${decision.targets.map(entityLabel).join(', ')}`:'Affected if armed later: none');setText('#trace-json',JSON.stringify(data,null,2));}catch(error){setText('#trace-summary','Simulation unavailable');setText('#trace-reason',error.message);setText('#trace-targets','');setText('#trace-json','');}}
async function runTimeline(){const ruleId=$('#simulation-rule').value;if(!ruleId||!timeline.length){setText('#trace-summary','Add a rule and at least one timeline step.');return;}try{const data=await sendDraft('api/simulate','POST',{rule_id:ruleId,steps:timeline});setText('#trace-summary','Timeline complete');setText('#trace-reason','');setText('#trace-targets','');renderTimelineResults(data);setText('#trace-json',JSON.stringify(data,null,2));}catch(error){setText('#trace-summary','Timeline unavailable');setText('#trace-reason',error.message);}}
$('#rule-area').addEventListener('change',()=>{state.areaIds=new Set([...$('#rule-area').selectedOptions].map((item)=>item.value));state.areaId=state.areaIds.size===1?[...state.areaIds][0]:'';state.catalogs={};loadAreas();loadField($('#activation-field').value,$('#activation-entities'),'#activation-status');loadField($('#turnoff-field').value,$('#turnoff-entities'),'#turnoff-status');loadField('turn_off_block_on_entities',$('#turnoff-block-entities'),'#turnoff-block-status');loadField('all_off_entities',$('#all-off-entities'),'#all-off-status');loadSimulationEntities();});$('#activation-field').addEventListener('change',()=>loadField($('#activation-field').value,$('#activation-entities'),'#activation-status'));$('#turnoff-field').addEventListener('change',()=>loadField($('#turnoff-field').value,$('#turnoff-entities'),'#turnoff-status'));$('#rule-select').addEventListener('change',()=>applyRule(state.rules.find((item)=>item.rule_id===$('#rule-select').value)||null));$('#simulation-rule').addEventListener('change',loadSimulationEntities);$('#validate').addEventListener('click',validateDraft);$('#save').addEventListener('click',saveDraft);$('#delete').addEventListener('click',showDeleteConfirmation);$('#confirm-delete').addEventListener('click',confirmDelete);$('#cancel-delete').addEventListener('click',cancelDelete);$('#simulate').addEventListener('click',simulate);$('#event-kind').addEventListener('change',toggleLevelInputs);toggleLevelInputs();$('#queue-event').addEventListener('click',queueEvent);$('#advance-clock').addEventListener('click',advanceClock);$('#queue-control').addEventListener('click',queueControl);$('#clear-timeline').addEventListener('click',()=>{timeline.length=0;renderTimeline();});$('#run-timeline').addEventListener('click',runTimeline);$('#events-refresh').addEventListener('click',loadEvents);loadRules();
</script></body></html>"""
    page = page.replace(
        "function renderEvents(data){",
        "function continuityNote(data){const restore=data.restore_status;if(!restore||typeof restore!=='object')return '';const rules=Array.isArray(restore.rules)?restore.rules:[];const hasRestoredRule=rules.some((row)=>row&&typeof row.status==='string'&&row.status.startsWith('restored'));if(!hasRestoredRule)return ' Starting fresh; no saved rule state was restored.';if(restore.backward_clock_detected===true)return ' Saved matching rule state was restored; scheduled timers were discarded after a clock correction.';return ' Saved matching rule state was restored.';} function renderEvents(data){",
    )
    page = page.replace(
        "<label><span>Activation delay (seconds)</span>",
        '<label><span>Activation illuminance threshold (strictly below)</span><input id="activation-illuminance-below" type="number" min="0" step="0.1" placeholder="Optional"></label><label><span>Activation delay (seconds)</span>',
    )
    page = page.replace(
        "<label><span>Turn-off source</span>",
        '<label><span>Turn-off illuminance threshold (strictly above)</span><input id="turn-off-illuminance-above" type="number" min="0" step="0.1" placeholder="Optional"></label><label><span>Turn-off source</span>',
    )
    page = page.replace(
        '<p class="muted">Additional activation rules are preserved when you edit and save this shadow rule.</p>',
        '<p class="muted">Additional activation rules are preserved when you edit and save this shadow rule. Additional Home Assistant triggers are preserved but are not edited here.</p><p class="muted">Illuminance thresholds use strict below/above comparisons; equality does not match. Threshold effects are provisional in shadow mode.</p>',
    )
    page = page.replace(
        "<fieldset><legend>Event-origin policy</legend>",
        '<fieldset><legend>Direct button/device inputs</legend><p class="muted">Choose a button or device input directly as an Activate or Turn Off means. These are separate from switch state changes and physical-only origin filters.</p><div class="grid"><label><span>Button/device</span><select id="direct-device"><option value="">Choose a device</option></select></label><label><span>Input action</span><select id="direct-source"><option value="">Choose an input</option></select></label></div><button id="direct-add-activation" type="button">Add to Activate</button><button id="direct-add-turn-off" type="button">Add to Turn Off</button><p id="direct-input-status" class="muted"></p><p id="direct-input-repair" class="warning" hidden></p><div class="grid"><div><strong>Activate directly</strong><ul id="direct-activation" class="entities"></ul></div><div><strong>Turn Off directly</strong><ul id="direct-turn-off" class="entities"></ul></div></div></fieldset><fieldset><legend>Event-origin policy</legend>',
    )
    page = page.replace(
        "const $ = (id) => document.querySelector(id);",
        "const $ = (id) => document.querySelector(id);",
    )
    direct_input_script = r"""
const directInputState={activation:[],turn_off:[],devices:[],sources:[],loadedDevices:new Set(),deviceLoadGeneration:0,sourceLoadGeneration:0};
const directInputsPayload=()=>({activation:directInputState.activation.map((item)=>({device_id:item.device_id,source_id:item.source_id,catalog_revision:item.catalog_revision})),turn_off:directInputState.turn_off.map((item)=>({device_id:item.device_id,source_id:item.source_id,catalog_revision:item.catalog_revision}))});
function directInputKey(item){return `${item.device_id}|${item.source_id}`;}
function directInputNeedsRepair(item){const device=directInputState.devices.find((entry)=>entry.device_id===item.device_id);const sourceKnown=directInputState.loadedDevices.has(item.device_id);const source=directInputState.sources.find((entry)=>entry.device_id===item.device_id&&entry.source_id===item.source_id);return !device||!sourceKnown||!source||source.catalog_revision!==item.catalog_revision;}
function renderDirectInputs(){for(const [lane,id] of [['activation','#direct-activation'],['turn_off','#direct-turn-off']]){const list=$(id);list.replaceChildren();for(const item of directInputState[lane]){const row=document.createElement('li');const device=directInputState.devices.find((entry)=>entry.device_id===item.device_id);const source=directInputState.sources.find((entry)=>entry.device_id===item.device_id&&entry.source_id===item.source_id);row.textContent=`${device?.name||item.device_id} — ${source?.label||item.source_id}${directInputNeedsRepair(item)?' (Needs repair)':''}`;const remove=document.createElement('button');remove.type='button';remove.textContent='Remove';remove.addEventListener('click',()=>{directInputState[lane]=directInputState[lane].filter((entry)=>directInputKey(entry)!==directInputKey(item));renderDirectInputs();updateDraftWarning();});row.append(' ',remove);list.append(row);}}const stale=directInputState.activation.concat(directInputState.turn_off).some(directInputNeedsRepair);$('#direct-input-repair').hidden=!stale;$('#direct-input-repair').textContent=stale?'A saved button/device input is unavailable or changed. Choose it again before saving.':'';}
async function loadDirectSources(){const generation=++directInputState.sourceLoadGeneration;const deviceId=$('#direct-device').value;$('#direct-source').replaceChildren(new Option('Choose an input',''));if(!deviceId){renderDirectInputs();return;}try{const response=await fetch(`api/device-triggers?device_id=${encodeURIComponent(deviceId)}`,{cache:'no-store'});const data=await responseJson(response);if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);if(generation!==directInputState.sourceLoadGeneration||deviceId!==$('#direct-device').value)return;directInputState.sources=directInputState.sources.filter((item)=>item.device_id!==deviceId).concat((data.inputs||[]).map((item)=>({...item,device_id:deviceId,catalog_revision:data.catalog_revision})));directInputState.loadedDevices.add(deviceId);for(const lane of ['activation','turn_off'])for(const selected of directInputState[lane].filter((item)=>item.device_id===deviceId)){const current=directInputState.sources.find((item)=>item.device_id===deviceId&&item.source_id===selected.source_id);if(current)selected.catalog_revision=data.catalog_revision;}for(const item of directInputState.sources.filter((item)=>item.device_id===deviceId))$('#direct-source').add(new Option(item.label,item.source_id));setText('#direct-input-status',`${(data.inputs||[]).length} eligible direct inputs`);renderDirectInputs();}catch(error){if(generation===directInputState.sourceLoadGeneration)setText('#direct-input-status',`Inputs unavailable: ${error.message}`);}}
async function loadDirectDevices(){const generation=++directInputState.deviceLoadGeneration;const priorDeviceId=$('#direct-device').value;try{const params=new URLSearchParams({limit:'100'});if(state.areaId)params.set('area_id',state.areaId);const response=await fetch(`api/trigger-devices?${params}`,{cache:'no-store'});const data=await responseJson(response);if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);if(generation!==directInputState.deviceLoadGeneration)return;directInputState.devices=data.devices||[];const select=$('#direct-device');select.replaceChildren(new Option('Choose a device',''));for(const item of directInputState.devices)select.add(new Option(item.name,item.device_id));const retainedDeviceIds=[...new Set(directInputState.activation.concat(directInputState.turn_off).map((item)=>item.device_id))];for(const deviceId of retainedDeviceIds)if(!directInputState.devices.some((item)=>item.device_id===deviceId)){const retained={device_id:deviceId,name:`Saved device ${deviceId}`,retained:true};directInputState.devices.push(retained);select.add(new Option(retained.name,deviceId));}for(const deviceId of retainedDeviceIds){if(generation!==directInputState.deviceLoadGeneration)return;select.value=deviceId;await loadDirectSources();}if(generation!==directInputState.deviceLoadGeneration)return;const nextDeviceId=directInputState.devices.some((item)=>item.device_id===priorDeviceId)?priorDeviceId:'';select.value=nextDeviceId;if(nextDeviceId)await loadDirectSources();else $('#direct-source').replaceChildren(new Option('Choose an input',''));if(generation===directInputState.deviceLoadGeneration)renderDirectInputs();}catch(error){if(generation===directInputState.deviceLoadGeneration)setText('#direct-input-status',`Button/device inputs unavailable: ${error.message}`);}}
function addDirectInput(lane){const deviceId=$('#direct-device').value;const sourceId=$('#direct-source').value;const source=directInputState.sources.find((item)=>item.device_id===deviceId&&item.source_id===sourceId);if(!deviceId||!source){setText('#direct-input-status','Choose a device and input action first.');return;}const item={device_id:deviceId,source_id:sourceId,catalog_revision:source.catalog_revision};if(!directInputState[lane].some((entry)=>directInputKey(entry)===directInputKey(item)))directInputState[lane].push(item);renderDirectInputs();updateDraftWarning();}
function directInputsNeedRepair(){return !$('#direct-input-repair').hidden;}
function resetDirectInputs(config){const refs=config.direct_inputs||{};directInputState.deviceLoadGeneration+=1;directInputState.sourceLoadGeneration+=1;directInputState.activation=Array.isArray(refs.activation)?refs.activation.filter((item)=>item&&typeof item==='object').map((item)=>({...item})):[];directInputState.turn_off=Array.isArray(refs.turn_off)?refs.turn_off.filter((item)=>item&&typeof item==='object').map((item)=>({...item})):[];directInputState.devices=[];directInputState.sources=[];directInputState.loadedDevices=new Set();renderDirectInputs();void loadDirectDevices();}
"""
    page = page.replace(
        "function draftFromForm(){",
        f"{direct_input_script} function draftFromForm(){{",
    )
    page = page.replace(
        "resetEditor(rule?.config||rule||{});",
        "resetEditor({... (rule?.config||rule||{}),direct_inputs:rule?.direct_inputs||(rule?.config||{}).direct_inputs||{}});",
    )
    page = page.replace(
        ":await sendDraft('api/rules','POST',{draft})",
        ":await sendDraft('api/rules','POST',{draft,direct_inputs:directInputsPayload()})",
    )
    page = page.replace(
        "function resetEditor(config={}){",
        "function resetEditor(config={}){",
    )
    page = page.replace(
        "state.areaIds=new Set(config.area_ids||[]);state.areaId=state.areaIds.size===1?[...state.areaIds][0]:'';$('#rule-name')",
        "state.areaIds=new Set(config.area_ids||[]);state.areaId=state.areaIds.size===1?[...state.areaIds][0]:'';resetDirectInputs(config);$('#rule-name')",
    )
    page = page.replace(
        "function updateDraftWarning(){",
        "function updateDraftWarning(){if(directInputsNeedRepair()){$('#direct-input-repair').hidden=false;} ",
    )
    page = page.replace(
        "async function validateDraft(){try{",
        "async function validateDraft(){if(directInputsNeedRepair()){setText('#save-status','Fix unavailable button/device inputs before validating.');return;}try{",
    )
    page = page.replace(
        "{draft:draftFromForm(),...(state.currentId?{rule_id:state.currentId}:{})}",
        "{draft:draftFromForm(),direct_inputs:directInputsPayload(),...(state.currentId?{rule_id:state.currentId}:{})}",
    )
    page = page.replace(
        "async function saveDraft(){try{",
        "async function saveDraft(){if(directInputsNeedRepair()){setText('#save-status','Fix unavailable button/device inputs before saving.');return;}try{",
    )
    page = page.replace(
        "{draft,expected_revision:rule?.revision}",
        "{draft,expected_revision:rule?.revision,direct_inputs:directInputsPayload()}",
    )
    page = page.replace(
        "$('#rule-area').addEventListener('change',",
        "$('#direct-device').addEventListener('change',()=>{directInputState.deviceLoadGeneration+=1;void loadDirectSources();});$('#direct-add-activation').addEventListener('click',()=>addDirectInput('activation'));$('#direct-add-turn-off').addEventListener('click',()=>addDirectInput('turn_off'));$('#rule-area').addEventListener('change',",
    )
    page = page.replace(
        "loadField('all_off_entities',$('#all-off-entities'),'#all-off-status');loadSimulationEntities();",
        "loadField('all_off_entities',$('#all-off-entities'),'#all-off-status');loadDirectDevices();loadSimulationEntities();",
    )
    page = page.replace(
        "function draftFromForm(){",
        "function applyIlluminanceThresholds(draft){for(const [key,id] of [['activation_illuminance_below','#activation-illuminance-below'],['turn_off_illuminance_above','#turn-off-illuminance-above']]){const raw=$(id).value.trim();if(raw==='')delete draft[key];else draft[key]=Number(raw);}} function draftFromForm(){",
    )
    page = page.replace(
        "});for(const [field,set] of Object.entries(state.selected))draft[field]=[...set];",
        "});applyIlluminanceThresholds(draft);for(const [field,set] of Object.entries(state.selected))draft[field]=[...set];",
    )
    page = page.replace(
        "$('#manual-level-override').checked=Boolean(config.manual_level_override);",
        "$('#manual-level-override').checked=Boolean(config.manual_level_override);$('#activation-illuminance-below').value=config.activation_illuminance_below??'';$('#turn-off-illuminance-above').value=config.turn_off_illuminance_above??'';",
    )
    page = page.replace(
        "const timerNote=data.autonomous_timers?' Autonomous shadow timers are running; device effects remain suppressed.':'';if(!events.length",
        "const timerNote=data.autonomous_timers?' Autonomous shadow timers are running; device effects remain suppressed.':'';const restoreNote=continuityNote(data);if(!events.length",
    )
    page = page.replace("${timerNote}`", "${timerNote}${restoreNote}`")
    pilot_script = r"""
const pilotState={data:null,rules:[],blocked:true,busy:false};
function pilotRule(){return pilotState.rules.find((item)=>item.rule_id===$('#pilot-rule').value)||null;}
function pilotArmed(){return pilotState.data?.pilot?.armed===true;}
function pilotPayloadValid(data,withRules){if(!data||typeof data!=='object'||typeof data.command_dispatch_available!=='boolean'||!data.pilot||typeof data.pilot!=='object'||typeof data.pilot.armed!=='boolean')return false;if(!withRules)return true;if(!Array.isArray(data.rules))return false;return data.rules.every((item)=>{if(!item||typeof item.rule_id!=='string'||typeof item.name!=='string'||typeof item.revision!=='string'||typeof item.arm_available!=='boolean')return false;if(data.pilot.armed)return item.arm_available===false;if(item.arm_available===false)return true;return typeof item.arm_challenge==='string'&&item.arm_challenge.length>0;});}
function renderPilotRules(){const selected=$('#pilot-rule').value;$('#pilot-rule').replaceChildren(new Option('Choose a saved rule',''));for(const item of pilotState.rules)$('#pilot-rule').add(new Option(item.name,item.rule_id));if(pilotState.rules.some((item)=>item.rule_id===selected))$('#pilot-rule').value=selected;}
function pilotReady(){const rule=pilotRule();return !pilotState.blocked&&!pilotState.busy&&pilotState.data?.command_dispatch_available===true&&!pilotArmed()&&rule?.arm_available===true&&typeof rule.arm_challenge==='string'&&rule.arm_challenge.length>0&&state.rules.some((saved)=>saved.rule_id===rule.rule_id)&&$('#pilot-name').value===rule.name&&$('#pilot-ack-live').checked&&$('#pilot-ack-old').checked&&$('#pilot-ack-backup').checked;}
function updatePilotLocks(){const armed=pilotArmed();$('#pilot-arm').disabled=!pilotReady();$('#pilot-disarm').disabled=pilotState.busy||!armed;$('#save').disabled=armed;$('#delete').disabled=armed||!state.currentId;if(armed)$('#delete-confirm').hidden=true;}
function renderPilot(){const pilot=pilotState.data?.pilot;const armed=pilot?.armed===true;setText('#pilot-status',pilotState.blocked?'Command Pilot is unavailable. Arming is disabled.':armed?`ARMED for ${pilot.name||pilot.rule_id}. Live commands may be sent.`:'Unarmed. No pilot commands can be sent.');setText('#pilot-expiry',armed&&pilot.expires_at?new Date(pilot.expires_at).toLocaleString():'Not armed');setText('#pilot-count',String(Number(pilot?.command_count||0)));setText('#pilot-error',pilot?.last_error||'None');renderPilotRules();updatePilotLocks();for(const id of ['#trace-command-mode','#events-command-mode'])setText(id,armed?'Command Pilot is armed; matching live transitions for the selected rule may send device commands.':'Command Pilot is unarmed; no pilot command dispatch is active.');}
async function loadPilotStatus(preserveBlock=false){try{const response=await fetch('api/pilot',{cache:'no-store'});const data=await responseJson(response);if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);if(!pilotPayloadValid(data,true))throw new Error('Home Assistant returned malformed Command Pilot status');pilotState.data=data;pilotState.rules=data.rules;pilotState.blocked=preserveBlock;renderPilot();}catch(error){pilotState.data=null;pilotState.rules=[];pilotState.blocked=true;setText('#pilot-status',`Command Pilot unavailable: ${error.message}. Arming is disabled.`);renderPilot();}}
async function reloadRulesAndPilot(){await loadRules();await loadPilotStatus(false);}
async function armPilot(){const rule=pilotRule();if(!pilotReady()||!rule)return;pilotState.busy=true;updatePilotLocks();const payload={expected_revision:rule.revision,confirm_name:$('#pilot-name').value,arm_challenge:rule.arm_challenge,acknowledge_live_commands:true,acknowledge_old_controller_disarmed:true,acknowledge_verified_backup:true};try{const response=await fetch(`api/rules/${encodeURIComponent(rule.rule_id)}/pilot/arm`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});const data=await responseJson(response);if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);if(!pilotPayloadValid(data,false))throw new Error('Home Assistant returned a malformed arm response');pilotState.busy=false;await loadPilotStatus(false);}catch(error){pilotState.busy=false;pilotState.blocked=true;setText('#pilot-status',`Arm failed: ${error.message}. Arming remains disabled.`);await loadPilotStatus(true);}}
async function disarmPilot(){const ruleId=pilotState.data?.pilot?.rule_id;if(!pilotArmed()||typeof ruleId!=='string'||pilotState.busy)return;pilotState.busy=true;updatePilotLocks();try{const response=await fetch(`api/rules/${encodeURIComponent(ruleId)}/pilot/disarm`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirm_disarm:true})});const data=await responseJson(response);if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);if(!pilotPayloadValid(data,false))throw new Error('Home Assistant returned a malformed disarm response');pilotState.busy=false;await loadPilotStatus(false);}catch(error){pilotState.busy=false;pilotState.blocked=true;setText('#pilot-status',`Disarm failed: ${error.message}. Refreshing current status.`);await loadPilotStatus(true);}}
function pilotEditGuard(){if(!pilotArmed())return false;setText('#save-status','Disarm Command Pilot before saving or deleting a rule.');return true;}
"""
    page = page.replace(
        "const $ = (id) => document.querySelector(id);",
        "const $ = (id) => document.querySelector(id);" + pilot_script,
    )
    page = page.replace(
        "async function saveDraft(){if(directInputsNeedRepair()",
        "async function saveDraft(){if(pilotEditGuard())return;if(directInputsNeedRepair()",
    )
    page = page.replace(
        "function showDeleteConfirmation(){const rule=currentRule();",
        "function showDeleteConfirmation(){if(pilotEditGuard())return;const rule=currentRule();",
    )
    page = page.replace(
        "async function confirmDelete(){const rule=currentRule();",
        "async function confirmDelete(){if(pilotEditGuard())return;const rule=currentRule();",
    )
    page = page.replace(
        "await loadRules();const id=data.rule_id",
        "await reloadRulesAndPilot();const id=data.rule_id",
    )
    page = page.replace(
        "$('#delete-confirm').hidden=true;await loadRules();}catch(error)",
        "$('#delete-confirm').hidden=true;await reloadRulesAndPilot();}catch(error)",
    )
    page = page.replace(
        "setText('#rule-status',state.currentId?`Editing ${rule.name||'shadow rule'} (revision ${rule.revision??'unknown'})`:'New shadow rule');}",
        "setText('#rule-status',state.currentId?`Editing ${rule.name||'shadow rule'} (revision ${rule.revision??'unknown'})`:'New shadow rule');updatePilotLocks();}",
    )
    page = page.replace(
        '<p class="safe">No device command was sent.</p>',
        '<p id="trace-command-mode" class="safe">Command Pilot status is loading.</p>',
        1,
    )
    page = page.replace(
        '<p class="safe">No device command was sent.</p>',
        '<p id="events-command-mode" class="safe">Command Pilot status is loading.</p>',
        1,
    )
    page = page.replace(
        "$('#events-refresh').addEventListener('click',loadEvents);loadRules();",
        "$('#events-refresh').addEventListener('click',loadEvents);$('#pilot-rule').addEventListener('change',()=>{$('#pilot-name').value='';updatePilotLocks();});for(const id of ['#pilot-name','#pilot-ack-live','#pilot-ack-old','#pilot-ack-backup'])$(id).addEventListener('input',updatePilotLocks);$('#pilot-arm').addEventListener('click',armPilot);$('#pilot-disarm').addEventListener('click',disarmPilot);reloadRulesAndPilot();",
    )
    # The HTML is a raw Python string so JavaScript single quotes stay valid
    # JavaScript rather than being emitted with Python-style escape slashes.
    return page.replace("\\'", "'").replace("__MESSAGE__", message)


class Handler(BaseHTTPRequestHandler):
    server_version = "AutoMotionLights/0.2"

    def _network_client_allowed(self) -> bool:
        return (
            self.client_address[0] == INGRESS_PROXY
            or self.client_address[0] in LOCAL_CLIENTS
        )

    def _authenticated_user_id(self) -> str | None:
        return ingress_user_id(self.client_address[0], self.headers)

    def _send(self, body: bytes, content_type: str, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: dict[str, object], code: int = 200) -> None:
        self._send(
            json.dumps(payload).encode(), "application/json; charset=utf-8", code
        )

    def do_GET(self) -> None:
        if not self._network_client_allowed():
            self._send(b"forbidden", "text/plain; charset=utf-8", 403)
            return
        parsed = urlsplit(self.path)
        if parsed.path == "/health":
            self._send(b"ok\n", "text/plain; charset=utf-8")
            return
        user_id = self._authenticated_user_id()
        if user_id is None:
            self._send(b"admin ingress required", "text/plain; charset=utf-8", 403)
            return
        if parsed.path in {"/", ""}:
            self._send(root_page().encode(), "text/html; charset=utf-8")
            return
        if parsed.path == "/api/status":
            self._send_json(status_payload())
            return
        if parsed.path == "/api/catalog":
            code, payload = core_catalog(
                parse_qs(parsed.query, keep_blank_values=True), user_id=user_id
            )
            self._send_json(payload, code)
            return
        if parsed.path == "/api/rules":
            code, payload = core_rules(user_id=user_id)
            self._send_json(payload, code)
            return
        if parsed.path == "/api/pilot" and not parsed.query:
            code, payload = core_pilot(user_id=user_id)
            self._send_json(payload, code)
            return
        if parsed.path == "/api/trigger-devices":
            code, payload = core_trigger_devices(
                parse_qs(parsed.query, keep_blank_values=True), user_id=user_id
            )
            self._send_json(payload, code)
            return
        if parsed.path == "/api/device-triggers":
            code, payload = core_device_triggers(
                parse_qs(parsed.query, keep_blank_values=True), user_id=user_id
            )
            self._send_json(payload, code)
            return
        if parsed.path == "/api/events":
            code, payload = core_events(
                parse_qs(parsed.query, keep_blank_values=True), user_id=user_id
            )
            self._send_json(payload, code)
            return
        self._send(b"not found", "text/plain; charset=utf-8", 404)

    def do_POST(self) -> None:
        self._write_api("POST")

    def do_PUT(self) -> None:
        self._write_api("PUT")

    def do_DELETE(self) -> None:
        self._write_api("DELETE")

    def _write_api(self, method: str) -> None:
        if not self._network_client_allowed():
            self._send(b"forbidden", "text/plain; charset=utf-8", 403)
            return
        user_id = self._authenticated_user_id()
        if user_id is None:
            self._send(b"admin ingress required", "text/plain; charset=utf-8", 403)
            return
        parsed = urlsplit(self.path)
        body, error = (
            _json_body(self) if parsed.path.startswith("/api/") else (None, None)
        )
        if error:
            self._send_json({"error": error}, 400)
            return
        result: tuple[int, dict[str, object]]
        if parsed.path == "/api/simulate" and method == "POST" and body is not None:
            result = core_simulate(body, user_id=user_id)
        elif (
            parsed.path == "/api/rules/validate"
            and method == "POST"
            and body is not None
        ):
            result = core_validate(body, user_id=user_id)
        elif parsed.path == "/api/rules" and method == "POST" and body is not None:
            result = core_create(body, user_id=user_id)
        elif method == "POST" and body is not None and not parsed.query:
            match = re.fullmatch(
                r"/api/rules/([A-Za-z0-9._-]{1,128})/pilot/(arm|disarm)",
                parsed.path,
            )
            if match is None:
                self._send_json({"error": "Unsupported or disabled endpoint"}, 405)
                return
            result = core_pilot_action(
                match.group(1), match.group(2), body, user_id=user_id
            )
        elif (
            parsed.path.startswith("/api/rules/")
            and method in {"PUT", "DELETE"}
            and body is not None
        ):
            rule_id = parsed.path.removeprefix("/api/rules/")
            result = (
                core_update(rule_id, body, user_id=user_id)
                if method == "PUT"
                else core_delete(rule_id, body, user_id=user_id)
            )
        else:
            self._send_json({"error": "Unsupported or disabled endpoint"}, 405)
            return
        self._send_json(result[1], result[0])

    def log_message(self, *_args: object) -> None:
        return


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()

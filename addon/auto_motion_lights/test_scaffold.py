"""Contract tests for the bounded add-on ingress surface."""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = pathlib.Path(__file__).parent
sys.path.insert(0, str(ROOT))
import server  # noqa: E402


class Response(BytesIO):
    status = 200


class AddonScaffoldTests(unittest.TestCase):
    def test_manifest_is_ingress_admin_only_and_minimal(self):
        manifest = (ROOT / "config.yaml").read_text(encoding="utf-8")
        for expected in (
            "ingress: true",
            "ingress_port: 8099",
            "panel_admin: true",
            "homeassistant_api: true",
            "auth_api: false",
            "host_network: false",
            "full_access: false",
            "privileged: []",
            'homeassistant: "2026.6.4"',
        ):
            self.assertIn(expected, manifest)
        self.assertNotIn("map:", manifest)

    def test_status_contract_is_default_unarmed_and_pilot_capable(self):
        status = server.status_payload()
        self.assertEqual(status["mode"], "command-pilot-capable")
        self.assertEqual(status["service_calls"], "only-while-explicitly-armed")
        self.assertEqual(status["controller"], "default-unarmed")
        self.assertIn("15-minute", status["message"])
        json.dumps(status)

    def test_selector_editor_is_filtered_persistent_and_has_no_config_json_editor(self):
        page = server.root_page()
        for label in (
            "Controlled outputs",
            "Motion sensors",
            "Contact sensors",
            "Illuminance sensors",
            "activation-illuminance-below",
            "turn-off-illuminance-above",
            "activation_illuminance_below",
            "turn_off_illuminance_above",
            "strictly below",
            "strictly above",
            "equality does not match",
            "applyIlluminanceThresholds",
            "if(raw==='')delete draft[key]",
            "config.activation_illuminance_below??''",
            "config.turn_off_illuminance_above??''",
            "'activation_illuminance_below','#activation-illuminance-below'",
            "'turn_off_illuminance_above','#turn-off-illuminance-above'",
            "Additional Home Assistant triggers are preserved",
            "Means to Activate",
            "Means to Turn Off",
            "All motion stays inactive",
            "First accepted activation",
            "Event-origin policy",
            "Save shadow rule",
            "Validate draft",
            "Delete existing rule",
            "Type the exact rule name to confirm deletion",
            "Confirm deletion",
            "Default-unarmed command pilot",
            "Technical trace",
            "Additional activation rules are preserved",
            "Never turn lights on from activation means",
            "Allow vacancy cleanup of manually-on Off devices",
            "turn_off_block_on_entities",
            "all_off_entities",
            "do_not_activate",
            "turn_off_even_if_partial",
            "Keep a manual turn-off lockout",
            "manual_off_lockout",
            "Manual turn-off origin filter",
            "manual_level_override",
            "Activation level percent",
            "Brightness change",
            "brightness ${step.old_level_pct}% -> ${step.new_level_pct}%",
            "a single event starts with no prior runtime state",
            "Brightness change",
            "old_level_pct",
            "new_level_pct",
            "manual_off_latched",
            "manual_level_override_latched",
            "Voice assistant",
            "Room activator",
            "latch_state",
            "stateful",
            "Pause app",
            "Resume app",
            "Disable Activation",
            "Enable Activation",
            "Disable Turn Off",
            "Enable Turn Off",
            "Queue control change",
            "type:'control'",
            "control state updated",
            "Activation disabled:",
            "selectedOutputIds",
            "selections persist when you change filters",
            "Direct button/device inputs",
            "direct-device",
            "direct-source",
            "Add to Activate",
            "Add to Turn Off",
            "directInputsPayload",
            "directInputState.activation",
            "directInputState.turn_off",
            "Needs repair",
            "Fix unavailable button/device inputs before saving",
            "api/trigger-devices",
            "api/device-triggers",
        ):
            self.assertIn(label, page)
        self.assertIn("step.enabled?'Pause app':'Resume app'", page)
        self.assertIn("step.enabled?'Disable Activation':'Enable Activation'", page)
        self.assertIn("step.enabled?'Disable Turn Off':'Enable Turn Off'", page)
        self.assertIn("decision.targets.map(entityLabel)", page)
        self.assertNotIn("SUPERVISOR_TOKEN", page)
        self.assertNotIn("<textarea", page.lower())
        self.assertIn("typeof data.decision", page)
        self.assertIn("state.baseConfig", page)
        self.assertIn("delete draft.rule_id", page)
        self.assertIn("delete draft.device_rows", page)
        self.assertIn("level.addEventListener('input',updateLevel)", page)
        self.assertIn("responseJson", page)
        for label in (
            "Recent real shadow events",
            "Refresh events",
            "No real shadow events have been recorded yet.",
            "loadEvents",
            "observed_at",
            "Autonomous shadow timers are running; device effects remain suppressed.",
            "user or parent context is only a causality hint",
            "Saved matching rule state was restored",
            "scheduled timers were discarded after a clock correction",
            "Starting fresh; no saved rule state was restored",
            "restore_status",
            "hasRestoredRule",
            "Array.isArray(restore.rules)",
            "status.startsWith('restored')",
            "Shadow timer",
        ):
            self.assertIn(label, page)
        self.assertIn("data.transitions", page)
        for label in (
            "COMMAND PILOT — LIVE DEVICE COMMANDS",
            "Arm for 15 minutes",
            "DISARM COMMAND PILOT",
            "pilot-ack-live",
            "pilot-ack-old",
            "pilot-ack-backup",
            "command_dispatch_available",
            "arm_challenge:rule.arm_challenge",
            "acknowledge_live_commands:true",
            "acknowledge_old_controller_disarmed:true",
            "acknowledge_verified_backup:true",
            "Disarm Command Pilot before saving or deleting a rule",
            "Command Pilot is unarmed; no pilot command dispatch is active.",
            "pilotPayloadValid",
            "if(!response.ok)throw new Error",
            "await loadPilotStatus(true)",
            "pilotState.blocked=true",
        ):
            self.assertIn(label, page)
        self.assertNotIn("No device command was sent.", page)
        self.assertNotIn('id="pilot-challenge"', page)
        self.assertNotIn('id="pilot-ack-live" type="checkbox" checked', page)
        self.assertNotIn('id="pilot-ack-old" type="checkbox" checked', page)
        self.assertNotIn('id="pilot-ack-backup" type="checkbox" checked', page)
        self.assertNotIn("api/services", page)
        self.assertIn("state.ruleWarnings", page)
        self.assertIn("Review before relying on this rule", page)
        self.assertNotIn("checks.innerHTML", page)
        self.assertNotIn("window.prompt", page)
        self.assertIn("outputTarget.dataset.field='outputs'", page)
        self.assertNotIn(
            "loadField($('#turnoff-field').value,$('#turnoff-field')", page
        )
        for label in (
            "At second",
            "Queue event",
            "Advance clock",
            "Run timeline",
            "steps:timeline",
            "entityLabel",
            "new Option(entityLabel(id),id)",
        ):
            self.assertIn(label, page)

    def test_core_paths_are_exact_and_query_scoped(self):
        self.assertTrue(server._allowed_core_path("GET", "auto_motion_lights/pilot"))
        self.assertFalse(
            server._allowed_core_path("GET", "auto_motion_lights/pilot?raw=1")
        )
        self.assertTrue(
            server._allowed_core_path(
                "POST", "auto_motion_lights/rules/rule-1/pilot/arm"
            )
        )
        self.assertTrue(
            server._allowed_core_path(
                "POST", "auto_motion_lights/rules/rule-1/pilot/disarm"
            )
        )
        self.assertFalse(
            server._allowed_core_path(
                "POST", "auto_motion_lights/rules/rule-1/pilot/arm?retry=1"
            )
        )
        self.assertFalse(
            server._allowed_core_path(
                "POST", "auto_motion_lights/rules/rule-1/pilot/delete"
            )
        )
        self.assertTrue(
            server._allowed_core_path("GET", "auto_motion_lights/catalog?kind=motion")
        )
        self.assertTrue(
            server._allowed_core_path("GET", "auto_motion_lights/catalog?kind=stateful")
        )
        self.assertFalse(
            server._allowed_core_path("GET", "auto_motion_lights/catalog?token=secret")
        )
        self.assertTrue(server._allowed_core_path("GET", "auto_motion_lights/rules"))
        self.assertFalse(
            server._allowed_core_path("GET", "auto_motion_lights/rules?unexpected=1")
        )
        self.assertTrue(
            server._allowed_core_path("PUT", "auto_motion_lights/rules/rule-1")
        )
        self.assertFalse(
            server._allowed_core_path("PUT", "auto_motion_lights/rules/rule-1?x=1")
        )
        self.assertFalse(
            server._allowed_core_path("POST", "auto_motion_lights/rules/validate?x=1")
        )
        self.assertTrue(
            server._allowed_core_path(
                "GET", "auto_motion_lights/trigger_devices?limit=100"
            )
        )
        self.assertTrue(
            server._allowed_core_path(
                "GET", "auto_motion_lights/device_triggers?device_id=lutron-1"
            )
        )
        self.assertFalse(
            server._allowed_core_path(
                "GET", "auto_motion_lights/device_triggers?device_id=x&raw=1"
            )
        )

    def test_events_proxy_validates_bounded_filters(self):
        self.assertTrue(
            server._allowed_core_path("GET", "auto_motion_lights/events?limit=25")
        )
        self.assertFalse(
            server._allowed_core_path("GET", "auto_motion_lights/events?token=secret")
        )
        with patch.object(server, "urlopen") as opener:
            code, payload = server.core_events({"limit": ["0"]}, user_id="admin")
        self.assertEqual(code, 400)
        self.assertIn("limit", payload["error"])
        opener.assert_not_called()
        for query in (
            {"limit": ["25", "50"]},
            {"rule_id": ["one", ""]},
            {"rule_id": [""]},
        ):
            with patch.object(server, "urlopen") as opener:
                code, payload = server.core_events(query, user_id="admin")
            self.assertEqual(code, 400)
            self.assertTrue("filter" in payload["error"] or "blank" in payload["error"])
            opener.assert_not_called()

    def test_structured_core_errors_are_preserved(self):
        error = HTTPError(
            "http://core/auto_motion_lights/rules",
            409,
            "conflict",
            {},
            BytesIO(b'{"error":"revision conflict","current_revision":3}'),
        )
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(server, "urlopen", side_effect=error),
        ):
            code, payload = server.core_rules(user_id="admin")
        self.assertEqual(code, 409)
        self.assertEqual(payload, {"error": "revision conflict", "current_revision": 3})

    def test_identity_is_required_and_local_qa_is_explicit(self):
        self.assertIsNone(server.ingress_user_id(server.INGRESS_PROXY, {}))
        self.assertEqual(
            server.ingress_user_id(
                server.INGRESS_PROXY, {"X-Remote-User-Id": "ha-admin"}
            ),
            "ha-admin",
        )
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(server.ingress_user_id("127.0.0.1", {}))
        with patch.dict(
            os.environ, {"AML_DEV_MODE": "1", "AML_DEV_USER_ID": "qa-admin"}, clear=True
        ):
            self.assertEqual(server.ingress_user_id("127.0.0.1", {}), "qa-admin")

    def test_catalog_proxy_fails_safely_without_supervisor_token(self):
        with patch.dict(os.environ, {}, clear=True):
            code, payload = server.core_catalog(
                {"kind": ["controlled"]}, user_id="admin-user"
            )
        self.assertEqual(code, 503)
        self.assertIn("error", payload)

    def test_catalog_proxy_forwards_only_filter_and_retained_ids(self):
        catalog = Response(b'{"entities": [], "areas": []}')
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(server, "urlopen", return_value=catalog) as opener,
        ):
            code, payload = server.core_catalog(
                {
                    "kind": ["motion"],
                    "area_id": ["hall"],
                    "retained": ["binary_sensor.missing"],
                },
                user_id="admin",
            )
        self.assertEqual((code, payload), (200, {"entities": [], "areas": []}))
        request = opener.call_args.args[0]
        self.assertIn("kind=motion", request.full_url)
        self.assertIn("area_id=hall", request.full_url)
        self.assertIn("retained=binary_sensor.missing", request.full_url)

    def test_direct_input_proxies_are_bounded_and_allowlisted(self):
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(server, "urlopen", return_value=Response(b'{"devices":[]}')),
        ):
            code, payload = server.core_trigger_devices(
                {"area_id": ["hall"], "limit": ["100"]}, user_id="admin"
            )
        self.assertEqual((code, payload), (200, {"devices": []}))
        with patch.object(server, "urlopen") as opener:
            code, payload = server.core_trigger_devices(
                {"limit": ["0"]}, user_id="admin"
            )
        self.assertEqual(code, 400)
        self.assertIn("limit", payload["error"])
        opener.assert_not_called()
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(server, "urlopen", return_value=Response(b'{"inputs":[]}')),
        ):
            code, payload = server.core_device_triggers(
                {"device_id": ["lutron-1"]}, user_id="admin"
            )
        self.assertEqual((code, payload), (200, {"inputs": []}))
        with patch.object(server, "urlopen") as opener:
            code, payload = server.core_device_triggers(
                {"device_id": ["lutron-1"], "raw": ["1"]}, user_id="admin"
            )
        self.assertEqual(code, 400)
        opener.assert_not_called()

    def test_direct_inputs_are_forwarded_as_a_sibling_payload(self):
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(
                server, "urlopen", return_value=Response(b'{"valid":true}')
            ) as opener,
        ):
            code, _ = server.core_validate(
                {
                    "draft": {"name": "Hall"},
                    "direct_inputs": {
                        "activation": [
                            {
                                "device_id": "lutron-1",
                                "source_id": "tap-a",
                                "catalog_revision": "r1",
                            }
                        ],
                        "turn_off": [],
                    },
                },
                user_id="admin",
            )
        self.assertEqual(code, 200)
        self.assertIn('"direct_inputs"', opener.call_args.args[0].data.decode())

    def test_unknown_catalog_kind_and_unsupported_paths_fail_before_network(self):
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "not-exposed"}, clear=True),
            patch.object(server, "urlopen") as opener,
        ):
            code, payload = server.core_catalog(
                {"kind": ["everything"]}, user_id="admin-user"
            )
            self.assertEqual(code, 400)
            self.assertIn("Unsupported catalog kind", payload["error"])
            code, payload = server._core_json(
                "api/services/light/turn_on", user_id="admin-user", method="POST"
            )
            self.assertEqual(code, 400)
            opener.assert_not_called()

    def test_pilot_proxy_forwards_only_exact_actions_and_payloads(self):
        arm = {
            "expected_revision": "rev-1",
            "confirm_name": "Hall",
            "arm_challenge": "one-time-token",
            "acknowledge_live_commands": True,
            "acknowledge_old_controller_disarmed": True,
            "acknowledge_verified_backup": True,
        }
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(
                server,
                "urlopen",
                return_value=Response(
                    b'{"command_dispatch_available":true,"pilot":{"armed":true}}'
                ),
            ) as opener,
        ):
            code, _ = server.core_pilot_action("rule-1", "arm", arm, user_id="admin")
        self.assertEqual(code, 200)
        request = opener.call_args.args[0]
        self.assertEqual(
            request.full_url.rsplit("/", 5)[-5:],
            ["auto_motion_lights", "rules", "rule-1", "pilot", "arm"],
        )
        self.assertEqual(json.loads(request.data), arm)

        with patch.object(server, "urlopen") as opener:
            self.assertEqual(
                server.core_pilot_action(
                    "rule-1", "arm", {**arm, "service": "turn_on"}, user_id="admin"
                )[0],
                400,
            )
            self.assertEqual(
                server.core_pilot_action(
                    "rule-1", "disarm", {"confirm_disarm": True}, user_id="admin"
                )[0],
                503,
            )
            self.assertEqual(
                server.core_pilot_action(
                    "rule-1", "disarm", {"confirm_disarm": False}, user_id="admin"
                )[0],
                400,
            )
            opener.assert_not_called()

    def test_pilot_status_proxy_forwards_identity_without_query(self):
        response = Response(
            b'{"command_dispatch_available":true,"pilot":{"armed":false},"rules":[]}'
        )
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(server, "urlopen", return_value=response) as opener,
        ):
            code, payload = server.core_pilot(user_id="ha-admin")
        self.assertEqual(code, 200)
        self.assertFalse(payload["pilot"]["armed"])
        request = opener.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/auto_motion_lights/pilot"))
        self.assertEqual(request.get_header("X-auto-motion-lights-user-id"), "ha-admin")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for UI contract")
    def test_armed_pilot_without_challenge_is_valid_and_disarm_stays_enabled(self):
        page = server.root_page()
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        definitions = []
        for name in ("pilotPayloadValid", "pilotArmed", "updatePilotLocks"):
            match = re.search(rf"^function {name}\([^\n]+$", script, re.MULTILINE)
            self.assertIsNotNone(match, name)
            definitions.append(match.group(0))
        payload = {
            "command_dispatch_available": True,
            "pilot": {
                "armed": True,
                "rule_id": "hall",
                "name": "Hall",
                "expires_at": "2026-08-29T12:15:00+00:00",
            },
            "rules": [
                {
                    "rule_id": "hall",
                    "name": "Hall",
                    "revision": "rev-1",
                    "armed": True,
                    "arm_available": False,
                }
            ],
        }
        program = (
            "\n".join(definitions)
            + "\n"
            + (
                "const payload="
                + json.dumps(payload)
                + ";const pilotState={data:payload,busy:false};"
                "const state={currentId:'hall'};const elements={"
                "'#pilot-arm':{disabled:true},'#pilot-disarm':{disabled:true},"
                "'#save':{disabled:false},'#delete':{disabled:false},"
                "'#delete-confirm':{hidden:false}};"
                "const $=(id)=>elements[id];function pilotReady(){return false;}"
                "if(!pilotPayloadValid(payload,true))throw new Error('armed rejected');"
                "updatePilotLocks();if(elements['#pilot-disarm'].disabled)"
                "throw new Error('disarm disabled');"
                "const unarmed=structuredClone(payload);unarmed.pilot.armed=false;"
                "unarmed.rules[0].armed=false;unarmed.rules[0].arm_available=true;"
                "if(pilotPayloadValid(unarmed,true))"
                "throw new Error('token not required');"
                "unarmed.rules[0].arm_challenge='fresh-token';"
                "if(!pilotPayloadValid(unarmed,true))throw new Error('token rejected');"
            )
        )
        result = subprocess.run(
            [shutil.which("node"), "-e", program],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rule_and_pilot_refreshes_are_ordered_and_not_duplicated(self):
        page = server.root_page()
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        self.assertIn(
            "async function reloadRulesAndPilot(){await loadRules();await "
            "loadPilotStatus(false);}",
            script,
        )
        self.assertNotIn("loadRules();loadPilotStatus();", script)
        self.assertTrue(script.rstrip().endswith("reloadRulesAndPilot();"))
        self.assertEqual(script.count("await reloadRulesAndPilot();"), 2)
        save_start = script.index("async function saveDraft()")
        delete_start = script.index("async function confirmDelete()")
        events_start = script.index("function entityLabel(")
        self.assertIn(
            "await reloadRulesAndPilot();",
            script[save_start:delete_start],
        )
        self.assertIn(
            "await reloadRulesAndPilot();",
            script[delete_start:events_start],
        )

    def test_rules_proxy_forwards_identity_and_methods(self):
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(
                server, "urlopen", return_value=Response(b'{"rules": []}')
            ) as opener,
        ):
            code, payload = server.core_rules(user_id="ha-admin")
        request = opener.call_args.args[0]
        self.assertEqual((code, payload), (200, {"rules": []}))
        self.assertEqual(request.get_header("X-auto-motion-lights-user-id"), "ha-admin")
        self.assertNotIn("secret", server.root_page())

    def test_rule_write_payload_boundaries(self):
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(
                server, "urlopen", return_value=Response(b'{"valid": true}')
            ) as opener,
        ):
            code, _ = server.core_validate({"draft": {"name": "Hall"}}, user_id="admin")
        self.assertEqual(code, 200)
        self.assertIn(
            "/auto_motion_lights/rules/validate", opener.call_args.args[0].full_url
        )
        self.assertEqual(
            server.core_create({"unexpected": {}}, user_id="admin")[0], 400
        )
        self.assertEqual(
            server.core_update(
                "bad/id", {"draft": {}, "expected_revision": 1}, user_id="admin"
            )[0],
            400,
        )
        self.assertEqual(
            server.core_delete("rule", {"confirm_name": "Rule"}, user_id="admin")[0],
            400,
        )

    def test_simulation_proxy_rejects_extra_fields_without_network(self):
        code, payload = server.core_simulate(
            {"rule_id": "one", "entity_id": "switch.one", "service": "turn_on"},
            user_id="admin-user",
        )
        self.assertEqual(code, 400)
        self.assertIn("unsupported fields", payload["error"])

    def test_timeline_payload_is_forwarded_as_shadow_request(self):
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(
                server, "urlopen", return_value=Response(b'{"transitions": []}')
            ),
        ):
            code, payload = server.core_simulate(
                {"rule_id": "one", "steps": [{"type": "advance", "at": 30}]},
                user_id="admin",
            )
        self.assertEqual((code, payload), (200, {"transitions": []}))

    def test_timeline_control_steps_are_strictly_validated(self):
        with patch.object(server, "urlopen") as opener:
            code, payload = server.core_simulate(
                {
                    "rule_id": "one",
                    "steps": [
                        {
                            "type": "control",
                            "at": 1,
                            "flag": "unknown",
                            "enabled": True,
                        }
                    ],
                },
                user_id="admin",
            )
        self.assertEqual(code, 400)
        self.assertIn("control flag", payload["error"])
        opener.assert_not_called()

    def test_level_change_payload_range_is_validated(self):
        with patch.object(server, "urlopen") as opener:
            code, payload = server.core_simulate(
                {
                    "rule_id": "one",
                    "entity_id": "light.one",
                    "old_state": "on",
                    "new_state": "on",
                    "origin": "physical",
                    "event_kind": "level_changed",
                    "old_level_pct": 0,
                    "new_level_pct": 101,
                },
                user_id="admin",
            )
        self.assertEqual(code, 400)
        self.assertIn("finite percentage", payload["error"])
        opener.assert_not_called()

        for step, expected in (
            (
                {
                    "type": "control",
                    "at": 1,
                    "flag": "paused",
                    "enabled": "true",
                },
                "boolean",
            ),
            (
                {
                    "type": "control",
                    "at": -1,
                    "flag": "paused",
                    "enabled": True,
                },
                "time",
            ),
        ):
            with patch.object(server, "urlopen") as opener:
                code, payload = server.core_simulate(
                    {"rule_id": "one", "steps": [step]}, user_id="admin"
                )
            self.assertEqual(code, 400)
            self.assertIn(expected, payload["error"])
            opener.assert_not_called()

    def test_state_and_timeline_level_events_are_forwarded_exactly(self):
        payloads = (
            {
                "rule_id": "one",
                "entity_id": "switch.one",
                "old_state": "off",
                "new_state": "on",
                "origin": "dashboard",
                "event_kind": "state_changed",
            },
            {
                "rule_id": "one",
                "steps": [
                    {
                        "type": "event",
                        "at": 1,
                        "entity_id": "light.one",
                        "old_state": "on",
                        "new_state": "on",
                        "origin": "physical",
                        "event_kind": "level_changed",
                        "old_level_pct": 40,
                        "new_level_pct": 75,
                    }
                ],
            },
        )
        for expected in payloads:
            with (
                patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
                patch.object(
                    server, "urlopen", return_value=Response(b'{"safe": true}')
                ) as opener,
            ):
                code, response = server.core_simulate(expected, user_id="admin")
            self.assertEqual((code, response), (200, {"safe": True}))
            request = opener.call_args.args[0]
            self.assertEqual(json.loads(request.data), expected)

    def test_timeline_event_time_state_and_order_are_strict(self):
        invalid_steps = (
            (
                {
                    "type": "event",
                    "at": -1,
                    "entity_id": "switch.one",
                    "old_state": "off",
                    "new_state": "on",
                    "origin": "physical",
                },
                "time",
            ),
            (
                {
                    "type": "event",
                    "at": 1,
                    "entity_id": "light.one",
                    "old_state": "off",
                    "new_state": "on",
                    "origin": "physical",
                    "event_kind": "level_changed",
                    "old_level_pct": 40,
                    "new_level_pct": 75,
                },
                "require",
            ),
        )
        for step, expected_error in invalid_steps:
            with patch.object(server, "urlopen") as opener:
                code, response = server.core_simulate(
                    {"rule_id": "one", "steps": [step]}, user_id="admin"
                )
            self.assertEqual(code, 400)
            self.assertIn(expected_error, response["error"].lower())
            opener.assert_not_called()

        with patch.object(server, "urlopen") as opener:
            code, response = server.core_simulate(
                {
                    "rule_id": "one",
                    "steps": [
                        {"type": "advance", "at": 2},
                        {"type": "advance", "at": 1},
                    ],
                },
                user_id="admin",
            )
        self.assertEqual(code, 400)
        self.assertIn("ordered", response["error"])
        opener.assert_not_called()

    def test_dockerfile_has_pinned_base_and_home_assistant_labels(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("python:3.12-alpine@sha256:", dockerfile)
        self.assertIn('io.hass.version="${BUILD_VERSION}"', dockerfile)
        self.assertIn('io.hass.type="app"', dockerfile)
        self.assertIn('io.hass.arch="${BUILD_ARCH}"', dockerfile)


if __name__ == "__main__":
    unittest.main()

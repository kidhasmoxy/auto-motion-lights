"""Contract tests for the bounded add-on ingress surface."""

import json
import os
import pathlib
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
            'version: "0.3.1"',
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

    def test_status_contract_describes_normal_live_rules(self):
        status = server.status_payload()
        self.assertEqual(status["mode"], "live-rule-controller")
        self.assertEqual(status["service_calls"], "for-enabled-saved-rules")
        self.assertEqual(status["controller"], "enabled-rules-active")
        self.assertNotIn("pilot", json.dumps(status).lower())

    def test_ui_exposes_enabled_rules_filtered_selection_and_status(self):
        page = server.root_page()
        for expected in (
            'id="rule-enabled"',
            "Enabled — actively control selected outputs",
            "Save rule",
            "Controller status",
            "api/controller-status",
            "Area scope",
            "Search outputs",
            "Motion sensors",
            "Direct button/device inputs",
            "Physical interaction only",
            "Simulation only: no device command is sent.",
            "Recent controller events",
            "directInputsPayload",
        ):
            self.assertIn(expected, page)
        for removed in (
            "Command Pilot",
            "pilot-ack",
            "pilot/arm",
            "pilot/disarm",
            "shadow rule",
            "default-unarmed",
        ):
            self.assertNotIn(removed.lower(), page.lower())
        self.assertNotIn("api/services", page)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for UI syntax")
    def test_rendered_javascript_is_valid(self):
        page = server.root_page()
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        result = subprocess.run(
            [shutil.which("node"), "--check", "-"],
            input=script,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_core_paths_are_exact_and_query_scoped(self):
        self.assertTrue(server._allowed_core_path("GET", "auto_motion_lights/status"))
        self.assertFalse(
            server._allowed_core_path("GET", "auto_motion_lights/status?raw=1")
        )
        self.assertFalse(server._allowed_core_path("GET", "auto_motion_lights/pilot"))
        self.assertFalse(
            server._allowed_core_path(
                "POST", "auto_motion_lights/rules/rule-1/pilot/arm"
            )
        )
        self.assertTrue(
            server._allowed_core_path("GET", "auto_motion_lights/catalog?kind=motion")
        )
        self.assertFalse(
            server._allowed_core_path("GET", "auto_motion_lights/catalog?token=secret")
        )
        self.assertTrue(server._allowed_core_path("GET", "auto_motion_lights/rules"))
        self.assertTrue(
            server._allowed_core_path("PUT", "auto_motion_lights/rules/rule-1")
        )
        self.assertFalse(
            server._allowed_core_path("POST", "api/services/light/turn_on")
        )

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

    def test_status_proxy_uses_supervisor_auth_without_forwarding_identity(self):
        response = Response(
            b'{"control":{"mode":"live","enabled_rule_count":1,"command_count":2}}'
        )
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(server, "urlopen", return_value=response) as opener,
        ):
            code, payload = server.core_status(user_id="ha-admin")
        self.assertEqual(code, 200)
        self.assertEqual(payload["control"]["mode"], "live")
        request = opener.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/auto_motion_lights/status"))
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")
        self.assertIsNone(request.get_header("X-auto-motion-lights-user-id"))

    def test_catalog_proxy_is_filtered_and_requires_supervisor(self):
        with patch.dict(os.environ, {}, clear=True):
            code, payload = server.core_catalog(
                {"kind": ["controlled"]}, user_id="admin-user"
            )
        self.assertEqual(code, 503)
        self.assertIn("error", payload)

        catalog = Response(b'{"entities":[],"areas":[]}')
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
        url = opener.call_args.args[0].full_url
        self.assertIn("kind=motion", url)
        self.assertIn("area_id=hall", url)
        self.assertIn("retained=binary_sensor.missing", url)

    def test_direct_input_proxies_are_bounded(self):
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

    def test_rule_write_payload_boundaries(self):
        with (
            patch.dict(os.environ, {"SUPERVISOR_TOKEN": "secret"}, clear=True),
            patch.object(server, "urlopen", return_value=Response(b'{"valid":true}')),
        ):
            code, _ = server.core_validate(
                {"draft": {"name": "Hall", "enabled": True}}, user_id="admin"
            )
        self.assertEqual(code, 200)
        self.assertEqual(
            server.core_create({"unexpected": {}}, user_id="admin")[0], 400
        )
        self.assertEqual(
            server.core_update(
                "bad/id", {"draft": {}, "expected_revision": 1}, user_id="admin"
            )[0],
            400,
        )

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

    def test_secrets_never_reach_browser_markup(self):
        with patch.dict(
            os.environ,
            {"SUPERVISOR_TOKEN": "a-secret-token", "AML_DEV_USER_ID": "admin"},
            clear=True,
        ):
            page = server.root_page()
        self.assertNotIn("a-secret-token", page)
        self.assertNotIn("SUPERVISOR_TOKEN", page)


if __name__ == "__main__":
    unittest.main()

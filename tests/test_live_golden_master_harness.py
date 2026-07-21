"""Live golden-master harness tests with fully mocked transports."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tools.live_golden_master.adapters import HookRegistry
from tools.live_golden_master.assertions import evaluate_assertion
from tools.live_golden_master.harness import GoldenMasterRunner
from tools.live_golden_master.schema import ManifestError, file_sha256
from tools.live_golden_master.transports import HttpResult


class MockWebSocket:
    """Queue-backed WebSocket for auth/capture tests."""

    def __init__(self, initial: list[Any] | None = None) -> None:
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()
        for item in initial or []:
            self.incoming.put_nowait(item)
        self.sent: list[Any] = []
        self.closed = False

    async def send_json(self, value: Any) -> None:
        self.sent.append(value)

    async def receive(self) -> Any:
        value = await self.incoming.get()
        if value is _CLOSED:
            raise EOFError
        return value

    async def close(self) -> None:
        self.closed = True
        self.incoming.put_nowait(_CLOSED)


_CLOSED = object()


class MockTransport:
    """Deterministic transport that exposes requests only to the test."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.sockets: list[MockWebSocket] = []
        self.closed = False

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout_s: float = 30,
        verify_tls: bool = True,
    ) -> HttpResult:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": headers,
                "params": params,
                "body": json_body,
                "timeout_s": timeout_s,
                "verify_tls": verify_tls,
            }
        )
        if "/api/states/" in url:
            body: Any = {"state": "on", "attributes": {"brightness": 161}}
        elif url.endswith("/devices/982") or url.endswith("/command-log"):
            body = {"attributes": {"switch": "on", "level": "63"}}
        else:
            body = {"accepted": True}
        return HttpResult(200, {"Content-Type": "application/json"}, body)

    async def websocket(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        verify_tls: bool = True,
    ) -> MockWebSocket:
        if "/api/websocket" in url:
            socket = MockWebSocket(
                [
                    {"type": "auth_required"},
                    {"type": "auth_ok"},
                    {
                        "type": "event",
                        "event": {
                            "event_type": "state_changed",
                            "data": {"entity_id": "light.test_room"},
                        },
                    },
                ]
            )
        else:
            socket = MockWebSocket(
                [{"deviceId": "982", "name": "switch", "value": "on"}]
            )
        self.sockets.append(socket)
        return socket

    async def close(self) -> None:
        self.closed = True


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def _catalog() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "cases": [
            {
                "id": "GM-TEST-01",
                "title": "paired state",
                "priority": "P0",
                "comparison_criteria": ["PASS iff both systems settle on."],
            }
        ],
    }


def _manifest(catalog_path: Path, tmp_path: Path) -> dict[str, Any]:
    from tools.live_golden_master.schema import file_sha256

    (tmp_path / "ha_token.txt").write_text("HA-SUPER-SECRET", encoding="utf-8")
    (tmp_path / "hubitat_token.txt").write_text("HUB-SUPER-SECRET", encoding="utf-8")
    return {
        "schema_version": 1,
        "catalog_sha256": file_sha256(catalog_path),
        "max_stimulus_skew_ms": 100,
        "systems": {
            "home_assistant": {
                "adapter": "home_assistant",
                "base_url": "https://ha.example.test",
                "token_file": "ha_token.txt",
            },
            "hubitat": {
                "adapter": "hubitat",
                "base_url": "http://hubitat.example.test",
                "token_file": "hubitat_token.txt",
                "maker_api_app_id": "7",
                "websocket_url": "ws://hubitat.example.test/eventsocket",
            },
        },
        "cases": {
            "GM-TEST-01": {
                "enabled": True,
                "setup": {"home_assistant": [], "hubitat": []},
                "stimuli": [
                    {
                        "id": "turn_on",
                        "actions": {
                            "home_assistant": [
                                {
                                    "id": "ha_activate",
                                    "op": "ha_service",
                                    "domain": "room_lighting",
                                    "service": "activate",
                                    "target": {"entity_id": "light.test_room"},
                                }
                            ],
                            "hubitat": [
                                {
                                    "id": "hub_activate",
                                    "op": "hubitat_command",
                                    "device_id": "982",
                                    "command": "on",
                                }
                            ],
                        },
                    }
                ],
                "observations": {
                    "home_assistant": [
                        {
                            "id": "ha_light",
                            "op": "ha_state",
                            "entity_id": "light.test_room",
                        }
                    ],
                    "hubitat": [
                        {
                            "id": "hub_light",
                            "op": "hubitat_device",
                            "device_id": "982",
                        }
                    ],
                },
                "assertions": [
                    {
                        "id": "same_on_state",
                        "criterion": 0,
                        "operator": "equals",
                        "left": {
                            "path": (
                                "/systems/home_assistant/observations/"
                                "ha_light/body/state"
                            )
                        },
                        "right": {
                            "path": (
                                "/systems/hubitat/observations/hub_light/"
                                "body/attributes/switch"
                            )
                        },
                    },
                ],
                "cleanup": {"home_assistant": [], "hubitat": []},
            }
        },
    }


def _files(tmp_path: Path) -> tuple[Path, Path]:
    catalog_path = tmp_path / "catalog.json"
    _write_json(catalog_path, _catalog())
    manifest_path = tmp_path / "manifest.json"
    _write_json(manifest_path, _manifest(catalog_path, tmp_path))
    return catalog_path, manifest_path


@pytest.mark.asyncio
async def test_complete_paired_run_proves_case_and_retains_redacted_raw_evidence(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    transport = MockTransport()
    runner = GoldenMasterRunner(
        catalog_path=catalog_path,
        manifest_path=manifest_path,
        output_root=tmp_path / "runs",
        transport=transport,
    )

    summary = await runner.run()

    assert summary.proven == 1
    assert summary.full_catalog_proven is True
    assert transport.closed is True
    output = Path(summary.output_dir)
    case = json.loads((output / "cases" / "GM-TEST-01.json").read_text())
    assert case["status"] == "proven"
    assert case["execution"]["complete"] is True
    assert case["comparison"]["all_criteria_passed"] is True
    service_request = next(
        item for item in transport.requests if "/api/services/" in item["url"]
    )
    assert service_request["body"]["entity_id"] == "light.test_room"
    assert "target" not in service_request["body"]
    raw = (output / "raw" / "GM-TEST-01.jsonl").read_text()
    case_text = (output / "cases" / "GM-TEST-01.json").read_text()
    assert "action_started" in raw
    assert "http_request" in raw
    assert "http_response" in raw
    assert "state_changed" in raw
    assert '"deviceId":"982"' in raw
    assert "relative_ms" in raw
    assert "at_utc" in raw
    assert "HA-SUPER-SECRET" not in raw
    assert "HUB-SUPER-SECRET" not in raw
    assert "HA-SUPER-SECRET" not in case_text
    assert "HUB-SUPER-SECRET" not in case_text
    assert "<redacted>" in raw
    report = json.loads((output / "report.json").read_text())
    assert len(report["cases"][0]["raw_sha256"]) == 64
    assert len(report["cases"][0]["evidence_sha256"]) == 64


@pytest.mark.asyncio
async def test_true_evidence_assertion_cannot_prove_unexecuted_case(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    manifest = json.loads(manifest_path.read_text())
    mapping = manifest["cases"]["GM-TEST-01"]
    mapping["stimuli"] = []
    mapping["observations"] = {"home_assistant": [], "hubitat": []}
    _write_json(manifest_path, manifest)
    runner = GoldenMasterRunner(
        catalog_path=catalog_path,
        manifest_path=manifest_path,
        output_root=tmp_path / "runs",
        transport=MockTransport(),
    )

    summary = await runner.run()

    case_path = Path(summary.output_dir) / "cases" / "GM-TEST-01.json"
    result = json.loads(case_path.read_text())
    assert result["comparison"]["all_criteria_passed"] is False
    assert result["execution"]["complete"] is False
    assert result["status"] == "unproven"
    assert summary.proven == 0
    assert summary.full_catalog_proven is False


@pytest.mark.asyncio
async def test_complete_mismatch_is_failed_not_unproven(tmp_path: Path) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    manifest = json.loads(manifest_path.read_text())
    assertion = manifest["cases"]["GM-TEST-01"]["assertions"][0]
    assertion["right"] = {
        "path": ("/systems/hubitat/observations/hub_light/body/attributes/level")
    }
    _write_json(manifest_path, manifest)
    runner = GoldenMasterRunner(
        catalog_path=catalog_path,
        manifest_path=manifest_path,
        output_root=tmp_path / "runs",
        transport=MockTransport(),
    )

    summary = await runner.run()

    result = json.loads(
        (Path(summary.output_dir) / "cases" / "GM-TEST-01.json").read_text()
    )
    assert result["execution"]["complete"] is True
    assert result["status"] == "failed"
    assert summary.failed == 1


def test_enabled_mapping_rejects_separate_unilateral_assertions(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    manifest = json.loads(manifest_path.read_text())
    manifest["cases"]["GM-TEST-01"]["assertions"] = [
        {
            "id": "ha_on",
            "criterion": 0,
            "operator": "equals",
            "left": {
                "path": ("/systems/home_assistant/observations/ha_light/body/state")
            },
            "right": {"value": "on"},
        },
        {
            "id": "hub_on",
            "criterion": 0,
            "operator": "equals",
            "left": {
                "path": (
                    "/systems/hubitat/observations/hub_light/body/attributes/switch"
                )
            },
            "right": {"value": "on"},
        },
    ]
    _write_json(manifest_path, manifest)

    with pytest.raises(ManifestError, match="paired cross-system comparison"):
        GoldenMasterRunner(
            catalog_path=catalog_path,
            manifest_path=manifest_path,
            output_root=tmp_path / "runs",
            transport=MockTransport(),
        )


def test_literal_invariant_requires_each_system_and_a_paired_comparison(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    catalog = json.loads(catalog_path.read_text())
    catalog["cases"][0]["literal_invariant_criteria"] = [0]
    _write_json(catalog_path, catalog)
    manifest = json.loads(manifest_path.read_text())
    manifest["catalog_sha256"] = file_sha256(catalog_path)
    _write_json(manifest_path, manifest)

    with pytest.raises(ManifestError, match="per-system assertions"):
        GoldenMasterRunner(
            catalog_path=catalog_path,
            manifest_path=manifest_path,
            output_root=tmp_path / "runs",
            transport=MockTransport(),
        )


def test_literal_invariant_accepts_per_system_literals_plus_pairing(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    catalog = json.loads(catalog_path.read_text())
    catalog["cases"][0]["literal_invariant_criteria"] = [0]
    _write_json(catalog_path, catalog)
    manifest = json.loads(manifest_path.read_text())
    manifest["catalog_sha256"] = file_sha256(catalog_path)
    assertions = manifest["cases"]["GM-TEST-01"]["assertions"]
    assertions.extend(
        [
            {
                "id": "ha_literal_on",
                "criterion": 0,
                "operator": "equals",
                "left": {
                    "path": ("/systems/home_assistant/observations/ha_light/body/state")
                },
                "right": {"value": "on"},
            },
            {
                "id": "hubitat_literal_on",
                "criterion": 0,
                "operator": "equals",
                "left": {
                    "path": (
                        "/systems/hubitat/observations/hub_light/body/attributes/switch"
                    )
                },
                "right": {"value": "on"},
            },
        ]
    )
    _write_json(manifest_path, manifest)

    runner = GoldenMasterRunner(
        catalog_path=catalog_path,
        manifest_path=manifest_path,
        output_root=tmp_path / "runs",
        transport=MockTransport(),
    )

    assert runner.catalog_by_id["GM-TEST-01"]["literal_invariant_criteria"] == [0]


def test_enabled_mapping_rejects_same_system_binary_assertion(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    manifest = json.loads(manifest_path.read_text())
    manifest["cases"]["GM-TEST-01"]["assertions"] = [
        {
            "id": "ha_self_comparison",
            "criterion": 0,
            "operator": "equals",
            "left": {
                "path": ("/systems/home_assistant/observations/ha_light/body/state")
            },
            "right": {
                "path": ("/systems/home_assistant/observations/ha_light/body/state")
            },
        }
    ]
    _write_json(manifest_path, manifest)

    with pytest.raises(ManifestError, match="paired cross-system comparison"):
        GoldenMasterRunner(
            catalog_path=catalog_path,
            manifest_path=manifest_path,
            output_root=tmp_path / "runs",
            transport=MockTransport(),
        )


def test_enabled_mapping_rejects_unary_assertion_with_unused_opposite_operand(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    manifest = json.loads(manifest_path.read_text())
    manifest["cases"]["GM-TEST-01"]["assertions"] = [
        {
            "id": "unary_with_unused_right",
            "criterion": 0,
            "operator": "truthy",
            "left": {
                "path": ("/systems/home_assistant/observations/ha_light/body/state")
            },
            "right": {
                "path": (
                    "/systems/hubitat/observations/hub_light/body/attributes/switch"
                )
            },
        }
    ]
    _write_json(manifest_path, manifest)

    with pytest.raises(ManifestError, match="paired cross-system comparison"):
        GoldenMasterRunner(
            catalog_path=catalog_path,
            manifest_path=manifest_path,
            output_root=tmp_path / "runs",
            transport=MockTransport(),
        )


def test_enabled_mapping_rejects_unary_assertion_with_unused_timing_operand(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    manifest = json.loads(manifest_path.read_text())
    manifest["cases"]["GM-TEST-01"]["assertions"] = [
        {
            "id": "unary_with_unused_timing",
            "criterion": 0,
            "operator": "truthy",
            "left": {
                "path": ("/systems/home_assistant/observations/ha_light/body/state")
            },
            "right": {"path": "/execution/stimulus_timing/turn_on/within_limit"},
        }
    ]
    _write_json(manifest_path, manifest)

    with pytest.raises(ManifestError, match="paired cross-system comparison"):
        GoldenMasterRunner(
            catalog_path=catalog_path,
            manifest_path=manifest_path,
            output_root=tmp_path / "runs",
            transport=MockTransport(),
        )


def test_reviewed_assertion_alone_cannot_establish_pairing(tmp_path: Path) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    manifest = json.loads(manifest_path.read_text())
    manifest["cases"]["GM-TEST-01"]["assertions"] = [
        {
            "id": "human_review",
            "criterion": 0,
            "operator": "reviewed",
            "left": {"path": "/systems/home_assistant/observations/ha_light/body"},
        }
    ]
    _write_json(manifest_path, manifest)

    with pytest.raises(ManifestError, match="paired cross-system comparison"):
        GoldenMasterRunner(
            catalog_path=catalog_path,
            manifest_path=manifest_path,
            output_root=tmp_path / "runs",
            transport=MockTransport(),
        )


@pytest.mark.asyncio
async def test_explicit_paired_stimulus_timing_can_establish_pairing(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    manifest = json.loads(manifest_path.read_text())
    manifest["cases"]["GM-TEST-01"]["assertions"] = [
        {
            "id": "paired_timing",
            "criterion": 0,
            "operator": "truthy",
            "left": {"path": "/execution/stimulus_timing/turn_on/within_limit"},
        }
    ]
    _write_json(manifest_path, manifest)
    runner = GoldenMasterRunner(
        catalog_path=catalog_path,
        manifest_path=manifest_path,
        output_root=tmp_path / "runs",
        transport=MockTransport(),
    )

    summary = await runner.run()

    result = json.loads(
        (Path(summary.output_dir) / "cases" / "GM-TEST-01.json").read_text()
    )
    assert (
        result["execution"]["checks"]["every_criterion_has_paired_comparison"] is True
    )
    assert result["status"] == "proven"


def _review_assertion_result(
    evidence_refs: list[str], *, empty_ha_evidence: bool = False
) -> dict[str, Any]:
    context = {
        "systems": {
            "home_assistant": {
                "observations": {"state": {} if empty_ha_evidence else {"value": "on"}},
                "review": {
                    "reviewed": True,
                    "pass": True,
                    "reviewer": "independent-reviewer",
                    "reviewed_at": "2026-07-20T12:00:00Z",
                    "evidence_refs": evidence_refs,
                },
            },
            "hubitat": {"observations": {"state": {"value": "on"}}},
        },
        "records": [],
        "execution": {"stimulus_timing": {}},
    }
    return evaluate_assertion(
        {
            "id": "review",
            "criterion": 0,
            "operator": "reviewed",
            "left": {"path": "/systems/home_assistant/review"},
        },
        context,
        {},
    )


def test_reviewed_assertion_dereferences_nonempty_evidence_from_both_systems() -> None:
    result = _review_assertion_result(
        [
            "/systems/home_assistant/observations/state",
            "/systems/hubitat/observations/state",
        ]
    )

    assert result["evaluated"] is True
    assert result["passed"] is True


@pytest.mark.parametrize(
    ("evidence_refs", "empty_ha_evidence", "error"),
    [
        ([], False, "non-empty JSON Pointer list"),
        (
            ["/systems/home_assistant/observations/missing"],
            False,
            "does not exist",
        ),
        (
            [
                "/systems/home_assistant/observations/state",
                "/systems/hubitat/observations/state",
            ],
            True,
            "is empty",
        ),
        (
            ["/systems/home_assistant/observations/state"],
            False,
            "both systems",
        ),
    ],
)
def test_reviewed_assertion_rejects_missing_or_unpaired_evidence(
    evidence_refs: list[str],
    empty_ha_evidence: bool,
    error: str,
) -> None:
    result = _review_assertion_result(
        evidence_refs, empty_ha_evidence=empty_ha_evidence
    )

    assert result["evaluated"] is False
    assert result["passed"] is False
    assert error in result["detail"]


@pytest.mark.asyncio
async def test_capture_failure_remains_unproven_and_skips_all_actions(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    (tmp_path / "ha_token.txt").unlink()
    transport = MockTransport()
    runner = GoldenMasterRunner(
        catalog_path=catalog_path,
        manifest_path=manifest_path,
        output_root=tmp_path / "runs",
        transport=transport,
    )

    summary = await runner.run()

    result = json.loads(
        (Path(summary.output_dir) / "cases" / "GM-TEST-01.json").read_text()
    )
    assert result["status"] == "unproven"
    assert result["execution"]["checks"]["capture_started_for_both_systems"] is False
    assert transport.requests == []


@pytest.mark.asyncio
async def test_private_adapter_hook_is_recorded_and_redacts_file_secret(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    cookie = "PRIVATE-HUB-COOKIE"
    (tmp_path / "hub_cookie.txt").write_text(cookie, encoding="utf-8")
    manifest = json.loads(manifest_path.read_text())
    manifest["cases"]["GM-TEST-01"]["observations"]["hubitat"] = [
        {
            "id": "hub_light",
            "op": "command_probe",
            "path": "/apps/private/command-log",
            "cookie_file": "hub_cookie.txt",
        }
    ]
    _write_json(manifest_path, manifest)
    hooks = HookRegistry()

    async def command_probe(adapter: Any, step: dict[str, Any]) -> dict[str, Any]:
        secret = adapter.read_secret_file(step["cookie_file"])
        result = await adapter.request("GET", step["path"], headers={"Cookie": secret})
        return {**result, "echo": f"server echoed {secret}"}

    hooks.register("hubitat", "command_probe", command_probe)
    transport = MockTransport()
    runner = GoldenMasterRunner(
        catalog_path=catalog_path,
        manifest_path=manifest_path,
        output_root=tmp_path / "runs",
        transport=transport,
        hooks=hooks,
    )

    summary = await runner.run()

    output = Path(summary.output_dir)
    raw = (output / "raw" / "GM-TEST-01.jsonl").read_text()
    case = (output / "cases" / "GM-TEST-01.json").read_text()
    assert summary.proven == 1
    assert any(
        (request.get("headers") or {}).get("Cookie") == cookie
        for request in transport.requests
    )
    assert cookie not in raw
    assert cookie not in case
    assert "<redacted>" in case


def test_inline_credentials_are_rejected_before_transport_creation(
    tmp_path: Path,
) -> None:
    catalog_path, manifest_path = _files(tmp_path)
    manifest = json.loads(manifest_path.read_text())
    manifest["systems"]["home_assistant"]["token"] = "must-not-be-accepted"
    _write_json(manifest_path, manifest)

    with pytest.raises(ManifestError, match="Inline credential"):
        GoldenMasterRunner(
            catalog_path=catalog_path,
            manifest_path=manifest_path,
            output_root=tmp_path / "runs",
            transport=MockTransport(),
        )


def test_cli_help_describes_proof_gate() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "tools.live_golden_master", "--help"],
        cwd=Path(__file__).parents[1],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "No case is proven without complete" in result.stdout
    assert "catalog-hash" in result.stdout
    assert "validate" in result.stdout
    assert "run" in result.stdout


def test_cli_init_skeleton_covers_every_current_catalog_row_and_validates(
    tmp_path: Path,
) -> None:
    repository = Path(__file__).parents[1]
    catalog = json.loads(
        (repository / "tests" / "golden_master" / "cases.json").read_text()
    )
    expected_case_count = len(catalog["cases"])
    output = tmp_path / "private-manifest.json"
    initialized = subprocess.run(
        [
            sys.executable,
            "-m",
            "tools.live_golden_master",
            "init",
            "--output",
            str(output),
        ],
        cwd=repository,
        check=False,
        capture_output=True,
        text=True,
    )
    manifest = json.loads(output.read_text())

    assert initialized.returncode == 0
    assert len(manifest["cases"]) == expected_case_count
    assert all(mapping["enabled"] is False for mapping in manifest["cases"].values())

    validated = subprocess.run(
        [
            sys.executable,
            "-m",
            "tools.live_golden_master",
            "validate",
            "--manifest",
            str(output),
        ],
        cwd=repository,
        check=False,
        capture_output=True,
        text=True,
    )
    assert validated.returncode == 0, validated.stderr
    assert json.loads(validated.stdout)["catalog_cases"] == expected_case_count

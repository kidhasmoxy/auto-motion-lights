"""Read-only API contracts for passive live shadow observations."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.http import KEY_HASS
from multidict import MultiDict

import custom_components.auto_motion_lights as integration
import custom_components.auto_motion_lights.http as http_module
from custom_components.auto_motion_lights.drafts import RuleDraftError
from custom_components.auto_motion_lights.http import (
    INGRESS_USER_HEADER,
    AutoMotionLightsEventsView,
    AutoMotionLightsPilotRuleView,
    AutoMotionLightsPilotView,
    _live_events_payload,
    _parse_events_query,
    _public_live_record,
)


class _RuntimeStub:
    def __init__(self) -> None:
        self.rules = {"hall-rule": object()}

    def recent_records(
        self, limit: int, rule_id: str | None = None
    ) -> list[dict[str, object]]:
        assert limit == 25
        assert rule_id == "hall-rule"
        return [
            {
                "sequence": 7,
                "event_id": "root:event:4",
                "observed_at": "2026-08-29T12:30:00+00:00",
                "reducer_at": 4.5,
                "rule_id": "hall-rule",
                "rule_name": "Hall",
                "event": {
                    "entity_id": "light.hall",
                    "old_state": "on",
                    "new_state": "on",
                    "event_kind": "level_changed",
                    "old_level_pct": 40.0,
                    "new_level_pct": 75.0,
                    "origin": "dashboard",
                    "origin_confidence": "derived",
                    "origin_evidence": ["Home Assistant context has user_id"],
                    "origin_adapter_id": "fake_physical",
                    "origin_evidence_codes": ["local_bus"],
                    "context_id": "must-not-escape",
                    "user_id": "must-not-escape",
                    "attributes": {"access_token": "must-not-escape"},
                },
                "decisions": [
                    {
                        "operation": "none",
                        "reason": "manual level override observed",
                        "targets": [],
                    }
                ],
                "effects": [],
                "runtime_state": {
                    "logical_active": True,
                    "manual_level_override_latched": True,
                },
                "due_lateness": [],
                "raw_event": {"service_data": "must-not-escape"},
            }
        ]

    def summary_payload(self, rule_id: str | None = None) -> dict[str, object]:
        assert rule_id == "hall-rule"
        return {
            "timer_mode": "autonomous_shadow",
            "autonomous_timers": True,
            "restore_status": {
                "outcome": "restored",
                "rules": [{"rule_id": "hall-rule", "status": "restored"}],
            },
            "limitations": ["Shadow callbacks never call services."],
            "pilot_control": {"armed": False, "rule_id": None},
            "safety": {
                "reducer_effects_suppressed": True,
                "commands_enabled": False,
                "command_pilot_armed": False,
            },
        }


class _PilotRuntimeStub:
    def __init__(self) -> None:
        self.rules = {
            "hall-rule": SimpleNamespace(
                rule_id="hall-rule", config={"name": "Hall", "revision": 1}
            )
        }
        self.armed = False
        self.armed_rule_id: str | None = None
        self.arm_calls: list[tuple[str, str, str, bool]] = []
        self.disarm_calls: list[str] = []

    def pilot_status(self) -> dict[str, object]:
        return {
            "armed": self.armed,
            "rule_id": self.armed_rule_id,
            "ttl_seconds": 900,
            "command_count": 0,
        }

    def arm_pilot(
        self, rule_id: str, expected_revision: str, confirm_name: str, confirmed: bool
    ) -> dict[str, object]:
        if expected_revision != http_module.config_revision(self.rules[rule_id].config):
            raise http_module.ArmValidationError("revision does not match")
        if confirm_name != self.rules[rule_id].config["name"]:
            raise http_module.ArmValidationError("name does not match")
        self.arm_calls.append((rule_id, expected_revision, confirm_name, confirmed))
        self.armed = True
        self.armed_rule_id = rule_id
        return self.pilot_status()

    async def async_disarm_pilot(self, reason: str) -> dict[str, object]:
        self.disarm_calls.append(reason)
        self.armed = False
        self.armed_rule_id = None
        return self.pilot_status()


def _pilot_request(
    runtime: _PilotRuntimeStub,
    *,
    user_id: str = "admin-user",
    body: dict[str, object] | None = None,
    action: str | None = None,
) -> SimpleNamespace:
    request = SimpleNamespace(
        app={KEY_HASS: object()},
        headers={INGRESS_USER_HEADER: user_id},
        match_info={"rule_id": "hall-rule", "action": action},
    )
    if body is not None:
        request.json = AsyncMock(return_value=body)
    return request


async def _pilot_status(
    runtime: _PilotRuntimeStub, user_id: str = "admin-user"
) -> dict[str, object]:
    response = await AutoMotionLightsPilotView.get.__wrapped__(
        AutoMotionLightsPilotView(), _pilot_request(runtime, user_id=user_id)
    )
    assert response.status == 200
    return json.loads(response.text)


@pytest.fixture
def pilot_runtime(monkeypatch: pytest.MonkeyPatch) -> _PilotRuntimeStub:
    runtime = _PilotRuntimeStub()
    http_module._pilot_challenges.clear()
    monkeypatch.setattr(http_module, "AutoMotionLightsRuntime", _PilotRuntimeStub)
    monkeypatch.setattr(
        http_module, "_root_entry", lambda _hass: SimpleNamespace(runtime_data=runtime)
    )
    monkeypatch.setattr(http_module, "_async_require_ingress_admin", AsyncMock())
    return runtime


def test_events_query_is_bounded_and_strict() -> None:
    assert _parse_events_query(MultiDict()) == (25, None)
    assert _parse_events_query(
        MultiDict([("limit", "100"), ("rule_id", "hall-rule")])
    ) == (100, "hall-rule")

    invalid = (
        MultiDict([("limit", "0")]),
        MultiDict([("limit", "101")]),
        MultiDict([("limit", "+1")]),
        MultiDict([("limit", "1.5")]),
        MultiDict([("limit", "1"), ("limit", "2")]),
        MultiDict([("rule_id", "")]),
        MultiDict([("rule_id", "bad/id")]),
        MultiDict([("rule_id", "one"), ("rule_id", "two")]),
        MultiDict([("token", "secret")]),
    )
    for query in invalid:
        with pytest.raises(RuleDraftError):
            _parse_events_query(query)


def test_live_event_payload_is_flat_bounded_and_redacted() -> None:
    payload = _live_events_payload(
        _RuntimeStub(),
        limit=25,
        rule_id="hall-rule",  # type: ignore[arg-type]
    )

    assert payload["schema_version"] == 1
    assert payload["timer_mode"] == "autonomous_shadow"
    assert payload["autonomous_timers"] is True
    assert payload["restore_status"]["outcome"] == "restored"
    assert payload["safety"] == {
        "reducer_effects_suppressed": True,
        "commands_enabled": False,
        "command_pilot_armed": False,
    }
    assert payload["pilot_control"]["armed"] is False
    event = payload["events"][0]
    assert event["entity_id"] == "light.hall"
    assert event["event_kind"] == "level_changed"
    assert event["old_level_pct"] == 40.0
    assert event["new_level_pct"] == 75.0
    assert event["origin_adapter_id"] == "fake_physical"
    assert event["origin_evidence_codes"] == ["local_bus"]
    assert event["runtime"]["manual_level_override_latched"] is True
    assert "context_id" not in event
    assert "user_id" not in event
    assert "attributes" not in event
    assert "must-not-escape" not in repr(payload)


def test_public_record_ignores_unknown_runtime_fields() -> None:
    record = _public_live_record(
        {
            "event": {"entity_id": "binary_sensor.motion"},
            "runtime_state": {},
            "unknown": "not public",
        }
    )

    assert record["entity_id"] == "binary_sensor.motion"
    assert "unknown" not in record
    assert record["safety"] == {
        "reducer_effects_suppressed": True,
        "commands_enabled_at_observation": None,
        "scope": "historical_reducer_record",
    }


def test_public_timer_record_has_a_safe_non_entity_contract() -> None:
    record = _public_live_record(
        {
            "event": {
                "input_kind": "timer_tick",
                "entity_id": None,
                "event_kind": "timer_tick",
                "origin": "controller",
                "origin_confidence": "explicit",
                "timer_name": "off_delay",
                "generation": 3,
                "deadline": 12.5,
            },
            "runtime_state": {},
            "timer_mode": "autonomous_shadow",
            "autonomous_timers": True,
        }
    )

    assert record["input_kind"] == "timer_tick"
    assert record["entity_id"] is None
    assert record["timer_name"] == "off_delay"
    assert record["timer_generation"] == 3
    assert record["timer_deadline"] == 12.5
    assert record["autonomous_timers"] is True


def test_public_direct_trigger_record_exposes_only_safe_routing_metadata() -> None:
    record = _public_live_record(
        {
            "event": {
                "input_kind": "direct_trigger",
                "entity_id": None,
                "event_kind": "direct_trigger",
                "trigger_role": "activate",
                "trigger_platform": "device",
                "trigger_slot": 1,
                "state_provenance_established": False,
                "variables": {"access_token": "must-not-escape"},
                "context_id": "must-not-escape",
            },
            "runtime_state": {},
        }
    )

    assert record["input_kind"] == "direct_trigger"
    assert record["trigger_role"] == "activate"
    assert record["trigger_platform"] == "device"
    assert record["trigger_slot"] == 1
    assert record["state_provenance_established"] is False
    assert "must-not-escape" not in repr(record)


@pytest.mark.asyncio
async def test_events_view_returns_the_bounded_runtime_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _RuntimeStub()
    request = SimpleNamespace(
        app={KEY_HASS: object()},
        headers={INGRESS_USER_HEADER: "admin-user"},
        query=MultiDict([("limit", "25"), ("rule_id", "hall-rule")]),
    )
    require_admin = AsyncMock()
    monkeypatch.setattr(http_module, "AutoMotionLightsRuntime", _RuntimeStub)
    monkeypatch.setattr(
        http_module, "_root_entry", lambda _hass: SimpleNamespace(runtime_data=runtime)
    )
    monkeypatch.setattr(http_module, "_async_require_ingress_admin", require_admin)

    response = await AutoMotionLightsEventsView.get.__wrapped__(
        AutoMotionLightsEventsView(), request
    )
    payload = json.loads(response.text)

    assert response.status == 200
    assert payload["events"][0]["entity_id"] == "light.hall"
    assert payload["safety"]["commands_enabled"] is False
    require_admin.assert_awaited_once_with(request.app[KEY_HASS], "admin-user")


@pytest.mark.asyncio
async def test_integration_registers_the_read_only_events_view() -> None:
    registered = Mock()
    fake_hass = SimpleNamespace(data={}, http=SimpleNamespace(register_view=registered))

    assert await integration.async_setup(fake_hass, {}) is True  # type: ignore[arg-type]

    registered.assert_any_call(AutoMotionLightsEventsView)
    assert AutoMotionLightsEventsView.url == "/api/auto_motion_lights/events"


@pytest.mark.asyncio
async def test_pilot_status_registers_and_rechecks_ingress_admin(
    pilot_runtime: _PilotRuntimeStub,
) -> None:
    payload = await _pilot_status(pilot_runtime)

    assert payload["schema_version"] == 1
    assert payload["command_dispatch_available"] is True
    assert payload["mode"] == "shadow_only"
    assert payload["pilot"]["armed"] is False
    rule = payload["rules"][0]
    assert rule["rule_id"] == "hall-rule"
    assert rule["name"] == "Hall"
    assert rule["armed"] is False
    assert isinstance(rule["arm_challenge"], str)
    assert AutoMotionLightsPilotView.url == "/api/auto_motion_lights/pilot"
    assert (
        AutoMotionLightsPilotRuleView.url
        == "/api/auto_motion_lights/rules/{rule_id}/pilot/{action}"
    )
    assert http_module._async_require_ingress_admin.await_count == 1  # type: ignore[union-attr]
    assert http_module._async_require_ingress_admin.await_args.args[1] == "admin-user"  # type: ignore[union-attr]

    registered = Mock()
    fake_hass = SimpleNamespace(data={}, http=SimpleNamespace(register_view=registered))
    assert await integration.async_setup(fake_hass, {}) is True  # type: ignore[arg-type]
    registered.assert_any_call(AutoMotionLightsPilotView)
    registered.assert_any_call(AutoMotionLightsPilotRuleView)


def _arm_body(payload: dict[str, object]) -> dict[str, object]:
    rule = payload["rules"][0]
    return {
        "expected_revision": rule["revision"],
        "confirm_name": rule["name"],
        "arm_challenge": rule["arm_challenge"],
        "acknowledge_live_commands": True,
        "acknowledge_old_controller_disarmed": True,
        "acknowledge_verified_backup": True,
    }


@pytest.mark.asyncio
async def test_pilot_challenge_is_user_revision_runtime_bound_and_one_time(
    pilot_runtime: _PilotRuntimeStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = await _pilot_status(pilot_runtime)
    body = _arm_body(payload)

    wrong_user = _pilot_request(
        pilot_runtime, user_id="other-admin", body=body, action="arm"
    )
    response = await AutoMotionLightsPilotRuleView.post.__wrapped__(
        AutoMotionLightsPilotRuleView(), wrong_user
    )
    assert response.status == 409
    assert pilot_runtime.arm_calls == []

    pilot_runtime.rules["hall-rule"].config["revision"] = 2
    stale = _pilot_request(pilot_runtime, body=body, action="arm")
    response = await AutoMotionLightsPilotRuleView.post.__wrapped__(
        AutoMotionLightsPilotRuleView(), stale
    )
    assert response.status == 409
    assert pilot_runtime.arm_calls == []

    replay = _pilot_request(pilot_runtime, body=body, action="arm")
    response = await AutoMotionLightsPilotRuleView.post.__wrapped__(
        AutoMotionLightsPilotRuleView(), replay
    )
    assert response.status == 409

    new_runtime = _PilotRuntimeStub()
    monkeypatch.setattr(
        http_module,
        "_root_entry",
        lambda _hass: SimpleNamespace(runtime_data=new_runtime),
    )
    runtime_mismatch = _pilot_request(new_runtime, body=body, action="arm")
    response = await AutoMotionLightsPilotRuleView.post.__wrapped__(
        AutoMotionLightsPilotRuleView(), runtime_mismatch
    )
    assert response.status == 409
    assert new_runtime.arm_calls == []


@pytest.mark.asyncio
async def test_pilot_arm_requires_exact_acknowledgements_and_rejects_stale_arm(
    pilot_runtime: _PilotRuntimeStub,
) -> None:
    payload = await _pilot_status(pilot_runtime)
    incomplete = _arm_body(payload)
    incomplete["acknowledge_verified_backup"] = False
    response = await AutoMotionLightsPilotRuleView.post.__wrapped__(
        AutoMotionLightsPilotRuleView(),
        _pilot_request(pilot_runtime, body=incomplete, action="arm"),
    )
    assert response.status == 409
    assert pilot_runtime.arm_calls == []

    payload = await _pilot_status(pilot_runtime)
    stale = _arm_body(payload)
    pilot_runtime.rules["hall-rule"].config["revision"] = 2
    response = await AutoMotionLightsPilotRuleView.post.__wrapped__(
        AutoMotionLightsPilotRuleView(),
        _pilot_request(pilot_runtime, body=stale, action="arm"),
    )
    assert response.status == 409
    assert json.loads(response.text)["pilot"]["armed"] is False


@pytest.mark.asyncio
async def test_armed_pilot_issues_no_challenge_and_cannot_switch_rules(
    pilot_runtime: _PilotRuntimeStub,
) -> None:
    pending_arm = _arm_body(await _pilot_status(pilot_runtime))
    pilot_runtime.armed = True
    pilot_runtime.armed_rule_id = "hall-rule"

    armed_status = await _pilot_status(pilot_runtime)
    rule = armed_status["rules"][0]
    assert armed_status["mode"] == "command_pilot_armed"
    assert rule["armed"] is True
    assert rule["arm_available"] is False
    assert "arm_challenge" not in rule

    response = await AutoMotionLightsPilotRuleView.post.__wrapped__(
        AutoMotionLightsPilotRuleView(),
        _pilot_request(pilot_runtime, body=pending_arm, action="arm"),
    )
    assert response.status == 409
    assert pilot_runtime.arm_calls == []


@pytest.mark.asyncio
async def test_pilot_disarm_is_idempotent_and_emergency_friendly(
    pilot_runtime: _PilotRuntimeStub,
) -> None:
    for _ in range(2):
        response = await AutoMotionLightsPilotRuleView.post.__wrapped__(
            AutoMotionLightsPilotRuleView(),
            _pilot_request(
                pilot_runtime,
                body={"confirm_disarm": True},
                action="disarm",
            ),
        )
        assert response.status == 200
        assert json.loads(response.text)["pilot"]["armed"] is False
    assert pilot_runtime.disarm_calls == [
        "operator_http_disarm",
        "operator_http_disarm",
    ]

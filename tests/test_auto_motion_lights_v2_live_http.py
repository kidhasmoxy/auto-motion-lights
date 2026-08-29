"""HTTP contracts for live controller status and bounded event records."""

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
    AutoMotionLightsStatusView,
    _live_events_payload,
    _parse_events_query,
    _public_live_record,
)


class _RuntimeStub:
    def __init__(self) -> None:
        self.rules = {
            "hall-rule": SimpleNamespace(
                rule_id="hall-rule",
                enabled=True,
                error_count=0,
                last_error=None,
                config={"name": "Hall"},
            )
        }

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
                "commands_enabled": True,
                "due_lateness": [],
                "raw_event": {"service_data": "must-not-escape"},
            }
        ]

    def summary_payload(self, rule_id: str | None = None) -> dict[str, object]:
        assert rule_id == "hall-rule"
        return {
            "timer_mode": "autonomous",
            "autonomous_timers": True,
            "restore_status": {
                "outcome": "restored",
                "rules": [{"rule_id": "hall-rule", "status": "restored"}],
            },
            "limitations": ["Only bounded output domains are supported."],
            "control": self.control_status(),
            "execution": {"reducer_is_pure": True, "commands_enabled": True},
        }

    def control_status(self) -> dict[str, object]:
        return {
            "mode": "live",
            "commands_enabled": True,
            "enabled_rule_count": 1,
            "disabled_rule_count": 0,
            "rule_count": 1,
            "command_count": 3,
            "last_error": None,
        }


def _request(runtime: _RuntimeStub, query: MultiDict[str] | None = None):
    return SimpleNamespace(
        app={KEY_HASS: object()},
        headers={INGRESS_USER_HEADER: "admin-user"},
        query=query or MultiDict(),
        runtime=runtime,
    )


def test_events_query_is_bounded_and_strict() -> None:
    assert _parse_events_query(MultiDict()) == (25, None)
    assert _parse_events_query(
        MultiDict([("limit", "100"), ("rule_id", "hall-rule")])
    ) == (100, "hall-rule")

    invalid = (
        MultiDict([("limit", "0")]),
        MultiDict([("limit", "101")]),
        MultiDict([("limit", "25"), ("limit", "50")]),
        MultiDict([("rule_id", "bad/id")]),
        MultiDict([("token", "secret")]),
    )
    for query in invalid:
        with pytest.raises(RuleDraftError):
            _parse_events_query(query)


def test_public_live_record_is_bounded_and_redacted() -> None:
    runtime = _RuntimeStub()
    payload = _live_events_payload(runtime, limit=25, rule_id="hall-rule")
    event = payload["events"][0]

    assert payload["control"]["commands_enabled"] is True
    assert payload["timer_mode"] == "autonomous"
    assert event["execution"]["commands_enabled_at_observation"] is True
    assert event["origin"] == "dashboard"
    serialized = json.dumps(payload)
    assert "must-not-escape" not in serialized
    assert "access_token" not in serialized


def test_public_timer_record_has_non_entity_contract() -> None:
    result = _public_live_record(
        {
            "event": {
                "input_kind": "timer_tick",
                "event_kind": "timer_tick",
                "timer_name": "turn_off_delay",
                "generation": 4,
                "deadline": 10.0,
            },
            "timer_mode": "autonomous",
            "autonomous_timers": True,
        }
    )

    assert result["entity_id"] is None
    assert result["timer_name"] == "turn_off_delay"
    assert result["timer_generation"] == 4
    assert result["autonomous_timers"] is True


@pytest.mark.asyncio
async def test_events_view_returns_runtime_contract(monkeypatch) -> None:
    runtime = _RuntimeStub()
    monkeypatch.setattr(http_module, "AutoMotionLightsRuntime", _RuntimeStub)
    monkeypatch.setattr(
        http_module, "_root_entry", lambda _hass: SimpleNamespace(runtime_data=runtime)
    )
    require_admin = AsyncMock()
    monkeypatch.setattr(http_module, "_async_require_ingress_admin", require_admin)
    request = _request(runtime, MultiDict([("limit", "25"), ("rule_id", "hall-rule")]))

    response = await AutoMotionLightsEventsView.get.__wrapped__(
        AutoMotionLightsEventsView(), request
    )

    assert response.status == 200
    assert json.loads(response.text)["control"]["commands_enabled"] is True
    require_admin.assert_awaited_once()


@pytest.mark.asyncio
async def test_status_view_reports_enabled_rules_and_commands(monkeypatch) -> None:
    runtime = _RuntimeStub()
    monkeypatch.setattr(http_module, "AutoMotionLightsRuntime", _RuntimeStub)
    monkeypatch.setattr(
        http_module, "_root_entry", lambda _hass: SimpleNamespace(runtime_data=runtime)
    )
    require_admin = AsyncMock()
    monkeypatch.setattr(http_module, "_async_require_ingress_admin", require_admin)

    response = await AutoMotionLightsStatusView.get.__wrapped__(
        AutoMotionLightsStatusView(), _request(runtime)
    )
    payload = json.loads(response.text)

    assert response.status == 200
    assert payload["control"]["mode"] == "live"
    assert payload["control"]["command_count"] == 3
    assert payload["rules"] == [
        {
            "rule_id": "hall-rule",
            "name": "Hall",
            "enabled": True,
            "error_count": 0,
            "last_error": None,
        }
    ]


@pytest.mark.asyncio
async def test_integration_registers_events_and_status_views() -> None:
    hass = SimpleNamespace(
        data={},
        http=SimpleNamespace(register_view=Mock()),
        config_entries=SimpleNamespace(async_entries=Mock(return_value=[])),
    )

    assert await integration.async_setup(hass, {}) is True
    registered = {call.args[0] for call in hass.http.register_view.call_args_list}
    assert AutoMotionLightsEventsView in registered
    assert AutoMotionLightsStatusView in registered

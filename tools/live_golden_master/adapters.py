"""System-specific adapters and opt-in private hook registry."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from .recording import EvidenceRecorder
from .transports import Transport, WebSocket

Hook = Callable[["SystemAdapter", dict[str, Any]], Awaitable[dict[str, Any]]]


class HookRegistry:
    """Registry for private lab-specific operations.

    Hook modules are loaded only when explicitly supplied to the CLI. A hook receives
    its adapter plus the expanded step, and must return a JSON-serializable mapping.
    """

    def __init__(self) -> None:
        self._hooks: dict[tuple[str, str], Hook] = {}

    def register(self, system: str, operation: str, hook: Hook) -> None:
        key = (system, operation)
        if key in self._hooks:
            raise ValueError(f"Duplicate adapter hook {system}:{operation}")
        if not inspect.iscoroutinefunction(hook):
            raise TypeError("Adapter hooks must be async functions")
        self._hooks[key] = hook

    def get(self, system: str, operation: str) -> Hook | None:
        return self._hooks.get((system, operation))


class SystemAdapter:
    """Base evidence adapter."""

    meaningful_operations: frozenset[str] = frozenset()

    def __init__(
        self,
        name: str,
        config: dict[str, Any],
        *,
        manifest_dir: Path,
        transport: Transport,
        hooks: HookRegistry,
    ) -> None:
        self.name = name
        self.config = config
        self.manifest_dir = manifest_dir
        self.transport = transport
        self.hooks = hooks
        self.recorder: EvidenceRecorder | None = None
        self._socket: WebSocket | None = None
        self._capture_task: asyncio.Task[None] | None = None
        self._active_phase: str | None = None
        self._active_action_id: str | None = None

    @property
    def base_url(self) -> str:
        return str(self.config["base_url"]).rstrip("/")

    @property
    def verify_tls(self) -> bool:
        return bool(self.config.get("verify_tls", True))

    @property
    def websocket_timeout_s(self) -> float:
        return float(self.config.get("websocket_timeout_s", 30))

    def _token(self) -> str:
        token_file = self.config.get("token_file")
        if not token_file:
            raise ValueError(
                f"{self.name} requires token_file; inline tokens are forbidden"
            )
        return self.read_secret_file(str(token_file))

    def read_secret_file(self, value: str) -> str:
        """Load and register a secret referenced by a private hook."""
        path = Path(value)
        if not path.is_absolute():
            path = self.manifest_dir / path
        secret = path.read_text(encoding="utf-8").strip()
        if not secret:
            raise ValueError(f"Credential file for {self.name} is empty")
        if self.recorder is not None:
            self.recorder.register_secret(secret)
        return secret

    def _url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            requested = urlsplit(path)
            configured = urlsplit(self.base_url)
            if (requested.scheme, requested.netloc) != (
                configured.scheme,
                configured.netloc,
            ):
                raise ValueError(
                    f"{self.name} authenticated HTTP requests must stay on base_url"
                )
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    async def start_capture(self, recorder: EvidenceRecorder) -> None:
        self.recorder = recorder

    async def stop_capture(self) -> None:
        socket = self._socket
        task = self._capture_task
        self._socket = None
        self._capture_task = None
        try:
            if socket is not None:
                await asyncio.wait_for(socket.close(), timeout=5)
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, EOFError):
                    await task

    async def _capture_reader(self) -> None:
        assert self._socket is not None
        assert self.recorder is not None
        while True:
            try:
                message = await self._socket.receive()
            except EOFError:
                self.recorder.record("websocket_closed", system=self.name)
                return
            self.recorder.record(
                "websocket_in",
                system=self.name,
                phase="capture",
                payload=message,
            )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
        timeout_s: float = 30,
    ) -> dict[str, Any]:
        url = self._url(path)
        if self.recorder is not None:
            self.recorder.record(
                "http_request",
                system=self.name,
                phase=self._active_phase,
                action_id=self._active_action_id,
                payload={
                    "method": method,
                    "url": url,
                    "headers": headers,
                    "params": params,
                    "body": body,
                    "timeout_s": timeout_s,
                    "verify_tls": self.verify_tls,
                },
            )
        result = await self.transport.request(
            method,
            url,
            headers=headers,
            params=params,
            json_body=body,
            timeout_s=timeout_s,
            verify_tls=self.verify_tls,
        )
        response = {
            "status": result.status,
            "headers": result.headers,
            "body": result.body,
        }
        if self.recorder is not None:
            self.recorder.record(
                "http_response",
                system=self.name,
                phase=self._active_phase,
                action_id=self._active_action_id,
                payload=response,
            )
        return {
            "ok": 200 <= result.status < 300,
            **response,
        }

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
        timeout_s: float = 30,
    ) -> dict[str, Any]:
        """Issue an adapter-authenticated request from a private hook."""
        return await self._request(
            method,
            path,
            params=params,
            body=body,
            headers=headers,
            timeout_s=timeout_s,
        )

    async def execute(
        self,
        step: dict[str, Any],
        *,
        recorder: EvidenceRecorder,
        phase: str,
    ) -> dict[str, Any]:
        operation = str(step.get("op", ""))
        action_id = str(step.get("id", ""))
        started = recorder.record(
            "action_started",
            system=self.name,
            phase=phase,
            action_id=action_id,
            payload={"step": step},
        )
        self._active_phase = phase
        self._active_action_id = action_id
        try:
            if operation == "wait":
                await asyncio.sleep(float(step.get("milliseconds", 0)) / 1000)
                value: dict[str, Any] = {"ok": True, "waited": True}
            elif operation == "http":
                value = await self._execute_http(step)
            else:
                hook = self.hooks.get(self.name, operation)
                if hook is None:
                    value = await self._execute_native(operation, step)
                else:
                    value = await hook(self, step)
            value = dict(value)
            value.setdefault("ok", True)
            value["meaningful"] = operation in self.meaningful_operations or bool(
                value.get("meaningful")
            )
            value["started_relative_ms"] = started["relative_ms"]
            ended = recorder.record(
                "action_finished",
                system=self.name,
                phase=phase,
                action_id=action_id,
                payload=value,
            )
            value["ended_relative_ms"] = ended["relative_ms"]
            return recorder.sanitize(value)
        except Exception as err:  # evidence must survive an adapter failure
            error = {"type": type(err).__name__, "message": str(err)}
            ended = recorder.record(
                "action_error",
                system=self.name,
                phase=phase,
                action_id=action_id,
                payload=error,
            )
            return {
                "ok": False,
                "meaningful": operation in self.meaningful_operations,
                "started_relative_ms": started["relative_ms"],
                "ended_relative_ms": ended["relative_ms"],
                "error": recorder.sanitize(error),
            }
        finally:
            self._active_phase = None
            self._active_action_id = None

    async def _execute_http(self, step: dict[str, Any]) -> dict[str, Any]:
        method = str(step.get("method", "GET")).upper()
        result = await self._request(
            method,
            str(step["path"]),
            params=step.get("params"),
            body=step.get("body"),
            headers=step.get("headers"),
            timeout_s=float(step.get("timeout_s", 30)),
        )
        result["meaningful"] = bool(step.get("meaningful")) or method not in {
            "GET",
            "HEAD",
            "OPTIONS",
        }
        return result

    async def _execute_native(
        self, operation: str, step: dict[str, Any]
    ) -> dict[str, Any]:
        raise ValueError(f"Unsupported {self.name} operation: {operation}")


class HomeAssistantAdapter(SystemAdapter):
    """Home Assistant REST and native WebSocket adapter."""

    meaningful_operations = frozenset(
        {"ha_event", "ha_service", "ha_set_state", "ha_ws"}
    )

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token()}",
            "Content-Type": "application/json",
        }

    async def start_capture(self, recorder: EvidenceRecorder) -> None:
        await super().start_capture(recorder)
        if self.config.get("capture_events", True) is False:
            recorder.record(
                "capture_disabled",
                system=self.name,
                payload={"reason": "capture_events=false"},
            )
            return
        websocket_url = self.config.get("websocket_url")
        if not websocket_url:
            parts = urlsplit(self.base_url)
            scheme = "wss" if parts.scheme == "https" else "ws"
            websocket_url = urlunsplit((scheme, parts.netloc, "/api/websocket", "", ""))
        self._socket = await asyncio.wait_for(
            self.transport.websocket(str(websocket_url), verify_tls=self.verify_tls),
            timeout=self.websocket_timeout_s,
        )
        first = await asyncio.wait_for(
            self._socket.receive(), timeout=self.websocket_timeout_s
        )
        recorder.record("websocket_in", system=self.name, payload=first)
        if not isinstance(first, dict) or first.get("type") != "auth_required":
            raise ConnectionError("Home Assistant did not request WebSocket auth")
        auth = {"type": "auth", "access_token": self._token()}
        recorder.record("websocket_out", system=self.name, payload=auth)
        await self._socket.send_json(auth)
        response = await asyncio.wait_for(
            self._socket.receive(), timeout=self.websocket_timeout_s
        )
        recorder.record("websocket_in", system=self.name, payload=response)
        if not isinstance(response, dict) or response.get("type") != "auth_ok":
            raise PermissionError("Home Assistant WebSocket authentication failed")
        for message_id, event_type in enumerate(
            self.config.get("event_types", ["state_changed", "call_service"]),
            start=1,
        ):
            command = {
                "id": message_id,
                "type": "subscribe_events",
                "event_type": event_type,
            }
            recorder.record("websocket_out", system=self.name, payload=command)
            await self._socket.send_json(command)
        self._capture_task = asyncio.create_task(self._capture_reader())

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
        timeout_s: float = 30,
    ) -> dict[str, Any]:
        combined = self._auth_headers()
        combined.update(headers or {})
        return await super()._request(
            method,
            path,
            params=params,
            body=body,
            headers=combined,
            timeout_s=timeout_s,
        )

    async def _execute_native(
        self, operation: str, step: dict[str, Any]
    ) -> dict[str, Any]:
        if operation == "ha_service":
            domain = quote(str(step["domain"]), safe="")
            service = quote(str(step["service"]), safe="")
            payload: dict[str, Any] = {}
            if "target" in step:
                payload.update(step["target"])
            payload.update(step.get("data", {}))
            return await self._request(
                "POST", f"/api/services/{domain}/{service}", body=payload
            )
        if operation == "ha_event":
            event_type = quote(str(step["event_type"]), safe="")
            return await self._request(
                "POST", f"/api/events/{event_type}", body=step.get("data", {})
            )
        if operation == "ha_state":
            entity_id = quote(str(step["entity_id"]), safe="")
            return await self._request("GET", f"/api/states/{entity_id}")
        if operation == "ha_set_state":
            entity_id = quote(str(step["entity_id"]), safe="")
            body = {"state": step["state"], "attributes": step.get("attributes", {})}
            return await self._request("POST", f"/api/states/{entity_id}", body=body)
        if operation == "ha_ws":
            if self._socket is None:
                raise RuntimeError("Home Assistant WebSocket capture is not active")
            command = dict(step["command"])
            assert self.recorder is not None
            self.recorder.record("websocket_out", system=self.name, payload=command)
            await self._socket.send_json(command)
            return {"ok": True, "sent": command}
        return await super()._execute_native(operation, step)


class HubitatAdapter(SystemAdapter):
    """Hubitat Maker API plus optional event-socket adapter."""

    meaningful_operations = frozenset({"hubitat_command"})

    async def start_capture(self, recorder: EvidenceRecorder) -> None:
        await super().start_capture(recorder)
        websocket_url = self.config.get("websocket_url")
        if not websocket_url:
            recorder.record(
                "capture_not_configured",
                system=self.name,
                payload={"hint": "Set websocket_url to the Hubitat event socket"},
            )
            return
        self._socket = await asyncio.wait_for(
            self.transport.websocket(str(websocket_url), verify_tls=self.verify_tls),
            timeout=self.websocket_timeout_s,
        )
        self._capture_task = asyncio.create_task(self._capture_reader())

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
        timeout_s: float = 30,
    ) -> dict[str, Any]:
        combined = dict(params or {})
        if self.config.get("token_file"):
            combined.setdefault("access_token", self._token())
        return await super()._request(
            method,
            path,
            params=combined,
            body=body,
            headers=headers,
            timeout_s=timeout_s,
        )

    def _maker_prefix(self) -> str:
        app_id = self.config.get("maker_api_app_id")
        if app_id is None:
            return ""
        return f"/apps/api/{quote(str(app_id), safe='')}"

    async def _execute_native(
        self, operation: str, step: dict[str, Any]
    ) -> dict[str, Any]:
        if operation == "hubitat_command":
            device = quote(str(step["device_id"]), safe="")
            command = quote(str(step["command"]), safe="")
            arguments = "/".join(
                quote(str(value), safe="") for value in step.get("arguments", [])
            )
            suffix = f"/{arguments}" if arguments else ""
            return await self._request(
                "GET",
                f"{self._maker_prefix()}/devices/{device}/{command}{suffix}",
            )
        if operation == "hubitat_device":
            device = quote(str(step["device_id"]), safe="")
            return await self._request(
                "GET", f"{self._maker_prefix()}/devices/{device}"
            )
        return await super()._execute_native(operation, step)

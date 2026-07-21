"""Injectable HTTP and WebSocket transports."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    import aiohttp


@dataclass(slots=True)
class HttpResult:
    """Unmodified HTTP response data used by the evidence adapters."""

    status: int
    headers: dict[str, str]
    body: Any


class WebSocket(Protocol):
    """Small transport-neutral WebSocket surface."""

    async def send_json(self, value: Any) -> None: ...

    async def receive(self) -> Any: ...

    async def close(self) -> None: ...


class Transport(Protocol):
    """Network transport protocol used by adapters and mocked by tests."""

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
    ) -> HttpResult: ...

    async def websocket(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        verify_tls: bool = True,
    ) -> WebSocket: ...

    async def close(self) -> None: ...


class AiohttpWebSocket:
    """Adapter around aiohttp's WebSocket client."""

    def __init__(
        self, socket: aiohttp.ClientWebSocketResponse, aiohttp_module: Any
    ) -> None:
        self._socket = socket
        self._aiohttp = aiohttp_module

    async def send_json(self, value: Any) -> None:
        await self._socket.send_json(value)

    async def receive(self) -> Any:
        message = await self._socket.receive()
        if message.type is self._aiohttp.WSMsgType.TEXT:
            try:
                return json.loads(message.data)
            except json.JSONDecodeError:
                return message.data
        if message.type is self._aiohttp.WSMsgType.BINARY:
            return {"binary_hex": bytes(message.data).hex()}
        if message.type in {
            self._aiohttp.WSMsgType.CLOSE,
            self._aiohttp.WSMsgType.CLOSED,
            self._aiohttp.WSMsgType.CLOSING,
        }:
            raise EOFError("WebSocket closed")
        if message.type is self._aiohttp.WSMsgType.ERROR:
            error = self._socket.exception()
            raise ConnectionError(str(error or "WebSocket error"))
        return {"message_type": message.type.name, "data": str(message.data)}

    async def close(self) -> None:
        await self._socket.close()


class AiohttpTransport:
    """Production network transport."""

    def __init__(self) -> None:
        try:
            import aiohttp
        except ImportError as err:
            raise RuntimeError(
                "The run command requires aiohttp (included with Home Assistant)"
            ) from err
        self._aiohttp = aiohttp
        self._session = aiohttp.ClientSession()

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
        timeout = self._aiohttp.ClientTimeout(total=timeout_s)
        async with self._session.request(
            method,
            url,
            headers=headers,
            params=params,
            json=json_body,
            timeout=timeout,
            ssl=None if verify_tls else False,
        ) as response:
            text = await response.text()
            try:
                body = json.loads(text)
            except json.JSONDecodeError:
                body = text
            return HttpResult(
                status=response.status,
                headers=dict(response.headers),
                body=body,
            )

    async def websocket(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        verify_tls: bool = True,
    ) -> WebSocket:
        socket = await self._session.ws_connect(
            url,
            headers=headers,
            ssl=None if verify_tls else False,
            heartbeat=30,
        )
        return AiohttpWebSocket(socket, self._aiohttp)

    async def close(self) -> None:
        await self._session.close()

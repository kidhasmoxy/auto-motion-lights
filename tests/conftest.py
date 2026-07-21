"""Home Assistant-aware fixtures for Room Lighting tests."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from homeassistant.core import HomeAssistant, ServiceCall

from custom_components.room_lighting.controller import RoomLightingController


@pytest_asyncio.fixture
async def hass(tmp_path: Path) -> HomeAssistant:
    """Create a small but real Home Assistant core object."""
    instance = HomeAssistant(str(tmp_path))
    yield instance
    await instance.async_stop(force=True)


@pytest.fixture
def make_controller(
    hass: HomeAssistant,
) -> Callable[[Mapping[str, Any] | None], RoomLightingController]:
    """Build a controller against the real HA state and service registries."""

    def build(config: Mapping[str, Any] | None = None) -> RoomLightingController:
        entry = SimpleNamespace(entry_id="room-test")
        return RoomLightingController(hass, entry, config or {"name": "Test room"})

    return build


@dataclass
class ServiceRecorder:
    """Collect real Home Assistant service calls."""

    calls: list[ServiceCall] = field(default_factory=list)

    def register(
        self, hass: HomeAssistant, domain: str, *services: str
    ) -> ServiceRecorder:
        """Register collectors for one or more services."""

        async def record(call: ServiceCall) -> None:
            self.calls.append(call)

        for service in services:
            hass.services.async_register(domain, service, record)
        return self


@pytest.fixture
def service_recorder() -> ServiceRecorder:
    """Return a fresh service-call recorder."""
    return ServiceRecorder()


class MemoryStore:
    """Small Store-compatible fake for deterministic lifecycle tests."""

    def __init__(self, loaded: dict[str, Any] | None = None) -> None:
        self.loaded = loaded
        self.saved: list[dict[str, Any]] = []
        self.delayed: list[tuple[dict[str, Any], float]] = []

    async def async_load(self) -> dict[str, Any] | None:
        """Return configured restart data."""
        return self.loaded

    async def async_save(self, data: dict[str, Any]) -> None:
        """Capture an immediate write."""
        self.saved.append(data)

    def async_delay_save(
        self, data_func: Callable[[], dict[str, Any]], delay: float
    ) -> None:
        """Capture delayed writes immediately without filesystem I/O."""
        self.delayed.append((data_func(), delay))

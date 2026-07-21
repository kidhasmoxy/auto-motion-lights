"""Integration action registration and forwarding tests."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant

from custom_components.room_lighting import async_setup
from custom_components.room_lighting.const import DOMAIN
from custom_components.room_lighting.controller import RoomLightingRuntime


class _ConfigEntries:
    """Minimal config-entry lookup used by registered action handlers."""

    def __init__(self, entry: SimpleNamespace) -> None:
        self.entry = entry

    def async_get_entry(self, entry_id: str) -> SimpleNamespace | None:
        """Return the single configured room."""
        return self.entry if entry_id == self.entry.entry_id else None


@pytest.mark.asyncio
async def test_activate_action_forwards_validated_payload_and_context(
    hass: HomeAssistant,
) -> None:
    """The HA action schema defaults/coerces values before controller dispatch."""
    controller = SimpleNamespace(async_activate=AsyncMock())
    entry = SimpleNamespace(
        entry_id="living-room",
        domain=DOMAIN,
        title="Living room",
        state=ConfigEntryState.LOADED,
        runtime_data=RoomLightingRuntime(controller),
    )
    hass.config_entries = _ConfigEntries(entry)
    assert await async_setup(hass, {}) is True
    context = Context()

    await hass.services.async_call(
        DOMAIN,
        "activate",
        {
            "config_entry_id": "living-room",
            "force": True,
            "transition": "2.5",
        },
        blocking=True,
        context=context,
    )

    controller.async_activate.assert_awaited_once_with(
        reason="Room Lighting activate action",
        force=True,
        transition=2.5,
        context=context,
        source_kind="service",
    )


@pytest.mark.asyncio
async def test_turn_off_action_supplies_force_default(
    hass: HomeAssistant,
) -> None:
    """Omitted force is validated to false for normal Turn Off."""
    controller = SimpleNamespace(async_turn_off=AsyncMock())
    entry = SimpleNamespace(
        entry_id="living-room",
        domain=DOMAIN,
        title="Living room",
        state=ConfigEntryState.LOADED,
        runtime_data=RoomLightingRuntime(controller),
    )
    hass.config_entries = _ConfigEntries(entry)
    await async_setup(hass, {})

    await hass.services.async_call(
        DOMAIN,
        "turn_off",
        {"config_entry_id": "living-room"},
        blocking=True,
    )

    controller.async_turn_off.assert_awaited_once()
    assert controller.async_turn_off.await_args.kwargs["force"] is False
    assert controller.async_turn_off.await_args.kwargs["transition"] is None
    assert controller.async_turn_off.await_args.kwargs["source_kind"] == "service"


@pytest.mark.asyncio
async def test_test_actions_force_controller_but_normal_actions_do_not(
    hass: HomeAssistant,
) -> None:
    """Test actions bypass runtime restrictions as their Hubitat controls do."""
    controller = SimpleNamespace(async_activate=AsyncMock(), async_turn_off=AsyncMock())
    entry = SimpleNamespace(
        entry_id="room",
        domain=DOMAIN,
        title="Room",
        state=ConfigEntryState.LOADED,
        runtime_data=RoomLightingRuntime(controller),
    )
    hass.config_entries = _ConfigEntries(entry)
    await async_setup(hass, {})

    await hass.services.async_call(
        DOMAIN,
        "test_activate",
        {"config_entry_id": "room", "transition": "1.25"},
        blocking=True,
    )
    await hass.services.async_call(
        DOMAIN,
        "test_turn_off",
        {"config_entry_id": "room"},
        blocking=True,
    )

    assert controller.async_activate.await_args.kwargs["force"] is True
    assert controller.async_activate.await_args.kwargs["transition"] == 1.25
    assert controller.async_activate.await_args.kwargs["source_kind"] == "test"
    assert controller.async_turn_off.await_args.kwargs["force"] is True
    assert controller.async_turn_off.await_args.kwargs["source_kind"] == "test"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("service", "unsupported_field"),
    [
        ("toggle", {"transition": 1}),
        ("test_activate", {"force": False}),
        ("test_turn_off", {"force": True}),
    ],
)
async def test_action_schemas_reject_fields_not_exposed_by_that_action(
    hass: HomeAssistant,
    service: str,
    unsupported_field: dict[str, object],
) -> None:
    """Actions fail visibly instead of silently accepting irrelevant fields."""
    controller = SimpleNamespace(
        async_activate=AsyncMock(),
        async_turn_off=AsyncMock(),
        async_toggle=AsyncMock(),
    )
    entry = SimpleNamespace(
        entry_id="room",
        domain=DOMAIN,
        title="Room",
        state=ConfigEntryState.LOADED,
        runtime_data=RoomLightingRuntime(controller),
    )
    hass.config_entries = _ConfigEntries(entry)
    await async_setup(hass, {})

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            service,
            {"config_entry_id": "room", **unsupported_field},
            blocking=True,
        )

    controller.async_activate.assert_not_awaited()
    controller.async_turn_off.assert_not_awaited()
    controller.async_toggle.assert_not_awaited()


@pytest.mark.asyncio
async def test_toggle_action_preserves_force_without_accepting_transition(
    hass: HomeAssistant,
) -> None:
    """Toggle retains its documented force option."""
    controller = SimpleNamespace(async_toggle=AsyncMock())
    entry = SimpleNamespace(
        entry_id="room",
        domain=DOMAIN,
        title="Room",
        state=ConfigEntryState.LOADED,
        runtime_data=RoomLightingRuntime(controller),
    )
    hass.config_entries = _ConfigEntries(entry)
    await async_setup(hass, {})
    context = Context()

    await hass.services.async_call(
        DOMAIN,
        "toggle",
        {"config_entry_id": "room", "force": True},
        blocking=True,
        context=context,
    )

    controller.async_toggle.assert_awaited_once_with(
        reason="Room Lighting toggle action",
        force=True,
        context=context,
        source_kind="service",
    )

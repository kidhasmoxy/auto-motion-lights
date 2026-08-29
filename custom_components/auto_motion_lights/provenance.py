"""Strict event-origin classification for Auto Motion Lights.

Home Assistant does not expose a universal physical/digital flag.  Missing context
therefore remains unknown; it must never be promoted to a physical interaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from homeassistant.core import Context

from .const import ORIGIN_POLICY_ANY_EXTERNAL, ORIGIN_POLICY_PHYSICAL_ONLY


class OriginClass(StrEnum):
    """Canonical origins retained in decisions and diagnostics."""

    PHYSICAL = "physical"
    DASHBOARD = "dashboard"
    VOICE = "voice"
    AUTOMATION = "automation"
    CONTROLLER = "controller"
    ACTIVATOR = "activator"
    INTEGRATION = "integration"
    DIGITAL = "digital"
    UNKNOWN = "unknown"


class OriginConfidence(StrEnum):
    """Strength of the evidence used to classify an event."""

    EXPLICIT = "explicit"
    DERIVED = "derived"
    UNKNOWN = "unknown"


EXPLICIT_ORIGINS: Final[set[OriginClass]] = {
    OriginClass.PHYSICAL,
    OriginClass.DASHBOARD,
    OriginClass.VOICE,
    OriginClass.AUTOMATION,
    OriginClass.CONTROLLER,
    OriginClass.ACTIVATOR,
    OriginClass.INTEGRATION,
    OriginClass.DIGITAL,
}


@dataclass(frozen=True, slots=True)
class EventOrigin:
    """Normalized event-origin evidence."""

    origin_class: OriginClass
    confidence: OriginConfidence
    context_id: str | None
    parent_context_id: str | None
    user_id: str | None
    integration: str | None = None
    evidence: tuple[str, ...] = ()
    adapter_id: str | None = None
    evidence_codes: tuple[str, ...] = ()

    @property
    def is_internal(self) -> bool:
        """Return whether this event originated in this application."""

        return self.origin_class in {OriginClass.CONTROLLER, OriginClass.ACTIVATOR}


def classify_origin(
    context: Context | None,
    *,
    explicit_origin: OriginClass | str | None = None,
    integration: str | None = None,
    internal_controller: bool = False,
    activator: bool = False,
) -> EventOrigin:
    """Classify an event without guessing that contextless means physical."""

    context_id = context.id if context is not None else None
    parent_id = context.parent_id if context is not None else None
    user_id = context.user_id if context is not None else None

    if internal_controller:
        return EventOrigin(
            OriginClass.CONTROLLER,
            OriginConfidence.EXPLICIT,
            context_id,
            parent_id,
            user_id,
            integration,
            ("command-origin tracker matched",),
        )
    if activator:
        return EventOrigin(
            OriginClass.ACTIVATOR,
            OriginConfidence.EXPLICIT,
            context_id,
            parent_id,
            user_id,
            integration,
            ("activator command surface",),
        )
    if explicit_origin is not None:
        parsed = OriginClass(explicit_origin)
        if parsed not in EXPLICIT_ORIGINS:
            raise ValueError("unknown cannot be supplied as explicit provenance")
        return EventOrigin(
            parsed,
            OriginConfidence.EXPLICIT,
            context_id,
            parent_id,
            user_id,
            integration,
            ("integration or adapter supplied provenance",),
        )
    if user_id is not None:
        return EventOrigin(
            OriginClass.DASHBOARD,
            OriginConfidence.DERIVED,
            context_id,
            parent_id,
            user_id,
            integration,
            ("Home Assistant context has user_id",),
        )
    if parent_id is not None:
        return EventOrigin(
            OriginClass.AUTOMATION,
            OriginConfidence.DERIVED,
            context_id,
            parent_id,
            user_id,
            integration,
            ("Home Assistant context has parent_id",),
        )
    return EventOrigin(
        OriginClass.UNKNOWN,
        OriginConfidence.UNKNOWN,
        context_id,
        parent_id,
        user_id,
        integration,
        ("no trustworthy physical or digital provenance",),
    )


def origin_matches_policy(origin: EventOrigin, policy: str) -> bool:
    """Apply Hubitat-style physical-only filtering conservatively."""

    if origin.is_internal:
        return False
    if policy == ORIGIN_POLICY_ANY_EXTERNAL:
        return True
    if policy == ORIGIN_POLICY_PHYSICAL_ONLY:
        return (
            origin.origin_class is OriginClass.PHYSICAL
            and origin.confidence is OriginConfidence.EXPLICIT
        )
    raise ValueError(f"Unsupported origin policy: {policy}")

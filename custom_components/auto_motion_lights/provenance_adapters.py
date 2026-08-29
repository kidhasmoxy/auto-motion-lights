"""Dormant, fail-closed provenance-adapter contracts for live state changes."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from homeassistant.core import Event

from .provenance import EventOrigin, OriginClass, OriginConfidence

_SAFE_CODE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_MAX_EVIDENCE_CODES = 8


@dataclass(frozen=True, slots=True)
class ProvenanceAdapterKey:
    """Exact Home Assistant entity-registry ownership key."""

    platform: str
    config_entry_id: str


@dataclass(frozen=True, slots=True)
class PhysicalProof:
    """One adapter claim tied to exactly one current HA event."""

    adapter_id: str
    integration: str
    config_entry_id: str
    entity_id: str
    event_context_id: str
    origin: OriginClass
    evidence_codes: tuple[str, ...] = ()


class ProvenanceAdapter(Protocol):
    """Synchronous, in-process proof provider with no command surface."""

    adapter_id: str
    integration: str

    def physical_proof(self, event: Event) -> PhysicalProof | None:
        """Return a proof for this exact event, or None."""


class ProvenanceAdapterRegistry:
    """Exact-key adapter registry; production starts with no registrations."""

    def __init__(self) -> None:
        self._adapters: dict[ProvenanceAdapterKey, ProvenanceAdapter] = {}

    def register(self, key: ProvenanceAdapterKey, adapter: ProvenanceAdapter) -> None:
        """Register one adapter only when its public identity is safe and exact."""

        if (
            not _safe_code(key.platform)
            or not key.config_entry_id
            or len(key.config_entry_id) > 128
            or not _safe_code(adapter.adapter_id)
            or adapter.integration != key.platform
        ):
            raise ValueError("invalid provenance adapter registration")
        if key in self._adapters:
            raise ValueError("duplicate provenance adapter registration")
        self._adapters[key] = adapter

    def physical_origin(
        self,
        *,
        platform: object,
        config_entry_id: object,
        entity_id: str,
        event: Event,
    ) -> EventOrigin | None:
        """Validate one proof completely or return no origin override."""

        if (
            not isinstance(platform, str)
            or not isinstance(config_entry_id, str)
            or event.event_type != "state_changed"
            or event.context.id is None
        ):
            return None
        key = ProvenanceAdapterKey(platform, config_entry_id)
        adapter = self._adapters.get(key)
        if adapter is None:
            return None
        try:
            proof = adapter.physical_proof(event)
        except Exception:
            return None
        if not isinstance(proof, PhysicalProof):
            return None
        if (
            proof.origin is not OriginClass.PHYSICAL
            or proof.adapter_id != adapter.adapter_id
            or proof.integration != adapter.integration
            or proof.integration != platform
            or proof.config_entry_id != config_entry_id
            or proof.entity_id != entity_id
            or proof.event_context_id != event.context.id
            or not _safe_code(proof.adapter_id)
            or not _safe_evidence(proof.evidence_codes)
        ):
            return None
        return EventOrigin(
            OriginClass.PHYSICAL,
            OriginConfidence.EXPLICIT,
            event.context.id,
            event.context.parent_id,
            event.context.user_id,
            integration=proof.integration,
            evidence=("registered adapter proof matched the current event",),
            adapter_id=proof.adapter_id,
            evidence_codes=proof.evidence_codes,
        )


def _safe_code(value: object) -> bool:
    return isinstance(value, str) and _SAFE_CODE.fullmatch(value) is not None


def _safe_evidence(value: object) -> bool:
    return (
        isinstance(value, tuple)
        and len(value) <= _MAX_EVIDENCE_CODES
        and len(value) == len(set(value))
        and all(_safe_code(item) for item in value)
    )

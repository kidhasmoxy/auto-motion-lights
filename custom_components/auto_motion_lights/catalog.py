"""Capability-filtered Home Assistant catalog for the v2 management UI."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_FRIENDLY_NAME,
    ATTR_SUPPORTED_FEATURES,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from . import const

CATALOG_KINDS = {
    "controlled",
    "motion",
    "contact",
    "illuminance",
    "presence",
    "switch",
    "button",
    "lock",
    "mode",
    "stateful",
}


def _eligible_for_kind(kind: str, domain: str, device_class: str | None) -> bool:
    if kind == "controlled":
        return domain in const.CONTROLLED_DOMAINS
    if kind == "motion":
        return domain == "binary_sensor" and device_class in set(
            const.MOTION_DEVICE_CLASSES
        )
    if kind == "contact":
        return domain == "binary_sensor" and device_class in set(
            const.CONTACT_DEVICE_CLASSES
        )
    if kind == "illuminance":
        return domain == "sensor" and device_class == "illuminance"
    if kind == "presence":
        return domain in {"person", "device_tracker"} or (
            domain == "binary_sensor" and device_class in {"occupancy", "presence"}
        )
    if kind == "switch":
        return domain in {"switch", "input_boolean"}
    if kind == "stateful":
        return domain in const.STATEFUL_DOMAINS
    if kind == "button":
        return domain in {"button", "event", "input_button"}
    if kind == "lock":
        return domain == "lock"
    if kind == "mode":
        return domain in {"input_select", "select"}
    raise ValueError(f"Unsupported catalog kind: {kind}")


def _label(state: State | None, entity: er.RegistryEntry) -> str:
    if state is not None and state.attributes.get(ATTR_FRIENDLY_NAME):
        return str(state.attributes[ATTR_FRIENDLY_NAME])
    return entity.name or entity.original_name or entity.entity_id


def _retained_set(values: Iterable[str] | None) -> set[str]:
    return {item for item in (values or []) if isinstance(item, str) and "." in item}


def build_catalog(
    hass: HomeAssistant,
    *,
    kind: str = "controlled",
    area_id: str | None = None,
    retained: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build a sanitized catalog with safe default filtering and repair lanes."""

    if kind not in CATALOG_KINDS:
        raise ValueError(f"Unsupported catalog kind: {kind}")
    retained_ids = _retained_set(retained)
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    area_registry = ar.async_get(hass)

    entities: list[dict[str, Any]] = []
    seen_entity_ids: set[str] = set()
    included_device_ids: set[str] = set()

    for entity in entity_registry.entities.values():
        entity_id = entity.entity_id
        seen_entity_ids.add(entity_id)
        state = hass.states.get(entity_id)
        domain = entity_id.split(".", 1)[0]
        raw_device_class = (
            state.attributes.get(ATTR_DEVICE_CLASS) if state is not None else None
        )
        if raw_device_class is None:
            raw_device_class = entity.original_device_class
        device_class = str(raw_device_class) if raw_device_class is not None else None
        retained_item = entity_id in retained_ids
        eligible = _eligible_for_kind(kind, domain, device_class)
        device = (
            device_registry.async_get(entity.device_id) if entity.device_id else None
        )
        effective_area = entity.area_id or (
            device.area_id if device is not None else None
        )
        available = state is not None and state.state not in {
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        }
        disabled = entity.disabled_by is not None
        hidden_category = str(entity.entity_category or "") in {"config", "diagnostic"}
        area_matches = area_id is None or effective_area == area_id

        if not retained_item and (
            not eligible
            or not available
            or disabled
            or hidden_category
            or not area_matches
        ):
            continue
        needs_repair: list[str] = []
        if not eligible:
            needs_repair.append("capability_mismatch")
        if state is None:
            needs_repair.append("missing_state")
        elif not available:
            needs_repair.append("unavailable")
        if disabled:
            needs_repair.append("disabled")
        if hidden_category:
            needs_repair.append("non_primary_entity")
        if retained_item and not area_matches:
            needs_repair.append("outside_selected_area")

        if entity.device_id:
            included_device_ids.add(entity.device_id)
        entities.append(
            {
                "entity_id": entity_id,
                "name": _label(state, entity),
                "domain": domain,
                "device_class": device_class,
                "state": state.state if state is not None else None,
                "available": available,
                "disabled": disabled,
                "entity_category": (
                    str(entity.entity_category) if entity.entity_category else None
                ),
                "supported_features": (
                    int(state.attributes.get(ATTR_SUPPORTED_FEATURES, 0))
                    if state is not None
                    else 0
                ),
                "area_id": effective_area,
                "device_id": entity.device_id,
                "integration": entity.platform,
                "retained": retained_item,
                "needs_repair": needs_repair,
            }
        )

    for entity_id in sorted(retained_ids - seen_entity_ids):
        domain = entity_id.split(".", 1)[0]
        eligible = _eligible_for_kind(kind, domain, None)
        needs_repair = ["missing_registry", "missing_state"]
        if not eligible:
            needs_repair.insert(0, "capability_mismatch")
        if area_id is not None:
            needs_repair.append("outside_selected_area")
        entities.append(
            {
                "entity_id": entity_id,
                "name": entity_id,
                "domain": domain,
                "device_class": None,
                "state": None,
                "available": False,
                "disabled": False,
                "entity_category": None,
                "supported_features": 0,
                "area_id": None,
                "device_id": None,
                "integration": None,
                "retained": True,
                "needs_repair": needs_repair,
            }
        )

    entities.sort(
        key=lambda item: (
            bool(item["needs_repair"]),
            str(item["area_id"] or ""),
            str(item["name"]).casefold(),
            str(item["entity_id"]),
        )
    )

    areas = [
        {"area_id": area.id, "name": area.name}
        for area in area_registry.async_list_areas()
    ]
    areas.sort(key=lambda item: str(item["name"]).casefold())

    devices: list[dict[str, Any]] = []
    for device_id in sorted(included_device_ids):
        device = device_registry.async_get(device_id)
        if device is None:
            continue
        devices.append(
            {
                "device_id": device_id,
                "name": device.name_by_user or device.name or device_id,
                "area_id": device.area_id,
                "manufacturer": device.manufacturer,
                "model": device.model,
            }
        )
    devices.sort(key=lambda item: str(item["name"]).casefold())

    return {
        "schema_version": 1,
        "kind": kind,
        "area_id": area_id,
        "areas": areas,
        "devices": devices,
        "entities": entities,
        "safety": {
            "shadow_only": True,
            "commands_enabled": False,
            "unavailable_hidden_by_default": True,
            "retained_items_preserved_for_repair": True,
        },
    }

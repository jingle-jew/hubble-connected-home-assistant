"""Conservative entity admission based on per-camera, per-transport evidence."""

from __future__ import annotations

from collections import defaultdict

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN

# Add a tuple only after physical write verification identifies the exact
# model, transport and firmware. Reads and synthetic acknowledgements do not
# establish write support. Existing registry entities are handled separately.
_VERIFIED_WRITES: dict[tuple[str, str, str], frozenset[str]] = {}
_READ_FIELDS = {"connectivity": "wifi_connection_state"}


def admission_reason(observations, alias, backend, suffix, model, firmware, writable):
    """Return a privacy-safe reason for admitting or withholding an entity."""
    if writable:
        return (
            "confirmed"
            if suffix in _VERIFIED_WRITES.get((model, backend, firmware), ())
            else "unverified"
        )
    field = _READ_FIELDS.get(suffix, suffix)
    state = observations.latest.get((alias, backend), {}).get(field, "unknown")
    return {
        "supported": "confirmed",
        "temporarily_unavailable": "temporary_failure",
        "unsupported": "unsupported",
    }.get(state, "unverified")


def device_belongs_to_entry(device, entry_id):
    """Reject unresolved composite devices and cross-entry matches."""
    if getattr(device, "is_composite_device", False) or getattr(
        device, "has_composite_identifiers", False
    ):
        return False
    if hasattr(device, "config_entry_id"):
        return (
            device.config_entry_id == entry_id
            and getattr(device, "config_subentry_id", None) is None
        )
    return entry_id in device.config_entries


def preserve_registered_device(entity, row, devices, entry_id):
    """Use only the existing device's registry identity, without modifying it.

    Returning False leaves an orphaned or ambiguous registry row untouched.
    """
    if getattr(row, "config_subentry_id", None) is not None:
        return False
    if row.device_id is None:
        entity._preserved_device_info = None
        return True
    device = devices.async_get(row.device_id)
    if device is None or not device_belongs_to_entry(device, entry_id):
        return False
    # Resolve one existing key, never the candidate's newly inferred keys.
    for identifier in device.identifiers:
        identifiers = {identifier}
        if devices.async_get_device(identifiers=identifiers) == device:
            entity._preserved_device_info = DeviceInfo(identifiers=identifiers)
            return True
    for connection in device.connections:
        connections = {connection}
        if devices.async_get_device(connections=connections) == device:
            entity._preserved_device_info = DeviceInfo(connections=connections)
            return True
    return False


def preserve_matching_device(entity, devices, entry_id):
    """Avoid changing or joining existing devices when creating an entity."""
    info = getattr(entity, "device_info", None)
    if info is None:
        return True
    fields = info.as_dict() if hasattr(info, "as_dict") else dict(info)
    identifiers = fields.get("identifiers") or set()
    connections = fields.get("connections") or set()
    identifier_devices = {
        device.id
        for identifier in identifiers
        if (device := devices.async_get_device(identifiers={identifier})) is not None
    }
    connection_devices = {
        device.id
        for connection in connections
        if (device := devices.async_get_device(connections={connection})) is not None
    }
    all_devices = identifier_devices | connection_devices
    # A connection alone must not guess an association with a different identity.
    if len(all_devices) > 1 or (connection_devices and not identifier_devices):
        return False
    if not all_devices:
        return True
    device = devices.async_get(next(iter(all_devices)))
    if device is None or not device_belongs_to_entry(device, entry_id):
        return False
    for identifier in device.identifiers & identifiers:
        if devices.async_get_device(identifiers={identifier}) == device:
            entity._preserved_device_info = DeviceInfo(identifiers={identifier})
            return True
    return False


def setup_admitted_entities(hass, entry, add_entities, entities, domain):
    """Add existing or evidenced candidates and reconsider on coordinator updates."""
    identity = entry.runtime_data.identity
    registry = er.async_get(hass)
    rows = er.async_entries_for_config_entry(registry, entry.entry_id)
    existing = {row.unique_id: row for row in rows if row.domain == domain}
    devices = dr.async_get(hass)
    candidates = defaultdict(list)
    for entity in entities:
        if entity.unique_id not in identity.blocked_entity_ids:
            candidates[entity.unique_id].append(entity)
    added = set()
    reasons = entry.runtime_data.capabilities.entity_reasons

    def update():
        ready = []
        for unique_id, choices in candidates.items():
            for entity in choices:
                coordinator = entity.coordinator
                host = getattr(entity, "_host", None)
                if host is not None:
                    route = host
                    backend = "local_http"
                    data = coordinator.data.get(host)
                    model = data.model_code if data is not None else None
                    firmware = data.firmware_version if data is not None else None
                else:
                    registration = entity._registration_id
                    route = f"cloud:{registration}"
                    backend = (
                        "orbweb_http" if hasattr(coordinator, "bindings") else "cloud"
                    )
                    camera = coordinator.cameras[registration]
                    model = camera.model_code
                    firmware = camera.firmware_version
                alias = entry.runtime_data.camera_aliases[route]
                suffix = unique_id.rpartition(":")[2]
                reason = admission_reason(
                    entry.runtime_data.capabilities,
                    alias,
                    backend,
                    suffix,
                    model,
                    firmware,
                    domain in {"number", "select", "switch"},
                )
                reasons[alias, backend, domain, suffix] = reason
                if unique_id not in added and (
                    unique_id in existing or reason == "confirmed"
                ):
                    row = existing.get(unique_id)
                    # Never take over a registry row belonging to another entry.
                    registered_id = registry.async_get_entity_id(
                        domain, DOMAIN, unique_id
                    )
                    if row is None and registered_id is not None:
                        continue
                    if row is not None:
                        if not preserve_registered_device(
                            entity, row, devices, entry.entry_id
                        ):
                            continue
                    elif not preserve_matching_device(entity, devices, entry.entry_id):
                        continue
                    ready.append(entity)
                    added.add(unique_id)
                    break
        if ready:
            add_entities(ready)

    update()
    coordinators = {
        entity.coordinator for choices in candidates.values() for entity in choices
    }
    for coordinator in coordinators:
        entry.async_on_unload(coordinator.async_add_listener(update))

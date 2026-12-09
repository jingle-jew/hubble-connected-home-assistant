"""Plan reversible registry ID changes without removing entities or devices."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field

from .identity import Anchor, Resolution, device_identifier, normalize_hardware_mac


@dataclass(frozen=True)
class RegistryRow:
    entity_id: str = field(repr=False)
    unique_id: str = field(repr=False)
    device_id: str | None = field(repr=False)
    disabled: bool = False

    @property
    def prefix(self) -> str:
        return self.unique_id.rpartition(":")[0]

    @property
    def suffix(self) -> str:
        return self.unique_id.rpartition(":")[2]


@dataclass(frozen=True)
class RegistryDevice:
    device_id: str = field(repr=False)
    keys: frozenset[str] = field(repr=False)
    shared: bool = False


@dataclass(frozen=True)
class MigrationAction:
    entity_id: str = field(repr=False)
    old_unique_id: str = field(repr=False)
    new_unique_id: str = field(repr=False)
    device_id: str = field(repr=False)


@dataclass
class MigrationPlan:
    actions: tuple[MigrationAction, ...] = field(default=(), repr=False)
    conflicts: int = 0

    def serialize(self) -> list[dict]:
        """Private storage only; never include this payload in diagnostics."""
        return [asdict(action) for action in self.actions]


def registry_anchors(
    rows: Iterable[RegistryRow], devices: Mapping[str, RegistryDevice]
) -> tuple[Anchor, ...]:
    """Prefer camera identities; never infer hardware from an old IP."""
    by_device = defaultdict(list)
    for row in rows:
        if row.device_id in devices:
            by_device[row.device_id].append(row)
    anchors = []
    for device_id, related in by_device.items():
        device = devices[device_id]
        if not device.keys or device.shared:
            continue
        cameras = [row for row in related if row.suffix == "camera"]
        selected = cameras or related
        for prefix in sorted({row.prefix for row in selected}):
            same = [row for row in selected if row.prefix == prefix]
            anchors.append(
                Anchor(
                    prefix,
                    device.keys,
                    any(not row.disabled for row in same),
                    any(row.suffix == "camera" and not row.disabled for row in same),
                )
            )
    return tuple(anchors)


def plan_migration(
    resolution: Resolution,
    rows: Iterable[RegistryRow],
    devices: Mapping[str, RegistryDevice],
) -> MigrationPlan:
    """Retain live legacy IDs until a noncolliding same-device plan is approved.

    Different registry devices are never merged here. Even confirmed duplicate
    cameras remain in the registry for explicit user review.
    """
    rows = tuple(rows)
    actions = []
    conflicts = 0
    by_device = defaultdict(list)
    for row in rows:
        by_device[row.device_id].append(row)
    existing = {(row.entity_id.split(".", 1)[0], row.unique_id) for row in rows}
    prefixes = {
        prefix
        for route, prefix in resolution.prefixes.items()
        if route not in resolution.blocked and route not in resolution.conflicted
    }
    for prefix in sorted(prefixes):
        canonical_devices = {
            row.device_id
            for row in rows
            if row.prefix == prefix
            and row.device_id in devices
            and not devices[row.device_id].shared
        }
        if len(canonical_devices) != 1:
            if len(canonical_devices) > 1:
                conflicts += 1
            continue
        device_id = next(iter(canonical_devices))
        if not devices[device_id].keys:
            continue
        # An IP prefix with no matching physical evidence must not migrate.
        if not any(
            resolution.aliases.get(key) == prefix for key in devices[device_id].keys
        ):
            continue
        related = by_device[device_id]
        targets = defaultdict(list)
        for row in related:
            if row.prefix == prefix:
                continue
            target = f"{prefix}:{row.suffix}"
            domain = row.entity_id.split(".", 1)[0]
            targets[(domain, target)].append(row)
        for (domain, target), candidates in sorted(targets.items()):
            if (domain, target) in existing or len(candidates) != 1:
                conflicts += 1
                if (domain, target) not in existing:
                    resolution.blocked_entity_ids.add(target)
                continue
            row = candidates[0]
            resolution.retained_ids[target] = row.unique_id
            actions.append(
                MigrationAction(row.entity_id, row.unique_id, target, device_id)
            )
    return MigrationPlan(
        tuple(sorted(actions, key=lambda action: action.entity_id)), conflicts
    )


def exclusively_owned(device, entry_id: str) -> bool:
    """Use the single-owner registry API when available, with an older HA fallback."""
    if hasattr(device, "config_entry_id"):
        return device.config_entry_id == entry_id
    return device.config_entries == {entry_id}


def can_remove_residual_device(
    device, entry_id: str, identity: Resolution, devices, entities_for_device
) -> bool:
    """Allow only empty, hardware-free records with verified surviving aliases."""
    from .const import DOMAIN

    if (
        not exclusively_owned(device, entry_id)
        or device.connections
        or device.serial_number
        or device.via_device_id
        or getattr(device, "config_subentry_id", None)
        or entities_for_device(device.id)
        or not device.identifiers
    ):
        return False
    if any(getattr(other, "via_device_id", None) == device.id for other in devices):
        return False
    for domain, identifier in device.identifiers:
        if domain != DOMAIN:
            return False
        route = identifier.removeprefix("camera:")
        target = identity.aliases.get(route)
        if (
            target is None
            or route == target
            or route in identity.conflicted
            or route in identity.blocked
            or target in identity.conflicted
            or target in identity.blocked
            or route in identity.prefixes.values()
            or route in identity.aliases.values()
        ):
            return False
        canonical = [
            other
            for other in devices
            if other.id != device.id
            and exclusively_owned(other, entry_id)
            and (DOMAIN, device_identifier(target)) in other.identifiers
        ]
        if len(canonical) != 1:
            return False
        survivor = canonical[0]
        if not entities_for_device(survivor.id):
            return False
        # The retained record must still corroborate the saved hardware alias.
        if not any(
            kind == "mac"
            and (mac := normalize_hardware_mac(value))
            and identity.aliases.get(f"mac:{mac}") == target
            for kind, value in survivor.connections
        ):
            return False
    return True


def snapshot_registry(hass, entry):
    """Read only the integration's registry records via HA's public APIs."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from .const import DOMAIN

    registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    rows = tuple(
        RegistryRow(
            entity.entity_id,
            entity.unique_id,
            entity.device_id,
            entity.disabled,
        )
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        if entity.platform == DOMAIN
    )
    devices = {}
    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        keys = {
            identifier
            for domain, identifier in device.identifiers
            if domain == DOMAIN and identifier.startswith("cloud:")
        }
        keys.update(
            f"mac:{mac}"
            for kind, value in device.connections
            if kind == dr.CONNECTION_NETWORK_MAC
            and (mac := normalize_hardware_mac(value))
        )
        # Old cloud-only entities may have a registration but no MAC.
        keys.update(
            row.prefix
            for row in rows
            if row.device_id == device.id and row.prefix.startswith("cloud:")
        )
        devices[device.id] = RegistryDevice(
            device.id, frozenset(keys), not exclusively_owned(device, entry.entry_id)
        )
    return rows, devices


def apply_approved_migration(
    hass, entry, plan: MigrationPlan, approved: list[dict]
) -> bool:
    """Apply only the exact approved fresh plan, before platforms are loaded."""
    from homeassistant.helpers import entity_registry as er

    from .const import DOMAIN

    if not approved or approved != plan.serialize():
        return False
    registry = er.async_get(hass)
    for action in plan.actions:
        entity = registry.async_get(action.entity_id)
        if (
            entity is None
            or entity.config_entry_id != entry.entry_id
            or entity.platform != DOMAIN
            or entity.device_id != action.device_id
            or entity.unique_id != action.old_unique_id
            or registry.async_get_entity_id(
                action.entity_id.split(".", 1)[0], DOMAIN, action.new_unique_id
            )
            is not None
        ):
            return False
    for action in plan.actions:
        registry.async_update_entity(
            action.entity_id, new_unique_id=action.new_unique_id
        )
    return True


def review_counts(runtime, rows: tuple[RegistryRow, ...]) -> dict[str, int]:
    """Report historical entries without declaring offline cameras deleted."""
    identity = runtime.identity
    routes = set(runtime.direct_rtsp_endpoints)
    expected = {identity.entity_id(route, "camera") for route in routes}
    expected.update(binding.unique_id for binding in runtime.orbweb_streams)
    live_prefixes = {identity.prefix(route) for route in routes}
    live_prefixes.update(
        binding.unique_id.rpartition(":")[0] for binding in runtime.orbweb_streams
    )
    duplicates = 0
    historical = 0
    for row in rows:
        if row.suffix != "camera" or row.unique_id in expected:
            continue
        if identity.historical_prefixes.get(row.prefix) in live_prefixes:
            duplicates += 1
        else:
            historical += 1
    return {
        "confirmed_duplicate_entries": duplicates,
        "historical_camera_entries": historical,
        "identity_conflicts": identity.conflicts + runtime.identity_migration.conflicts,
        "blocked_routes": len(identity.blocked),
        "provisional_routes": identity.provisional,
        "proposed_registry_updates": len(runtime.identity_migration.actions),
    }

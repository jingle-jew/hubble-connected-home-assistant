"""Persistent camera identity, independent of a video or command route."""

from __future__ import annotations

import ipaddress
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256


def normalize_hardware_mac(value: str | None) -> str:
    """Accept only complete unicast, non-placeholder hardware addresses."""
    if not value:
        return ""
    compact = re.sub(r"[:-]", "", value.strip().lower())
    if not re.fullmatch(r"[0-9a-f]{12}", compact):
        return ""
    if compact in {"000000000000", "ffffffffffff"} or int(compact[:2], 16) & 1:
        return ""
    return compact


def udid_alias(value: str | None) -> str:
    """Hash a plausible UDID; never persist or log the raw vendor value."""
    if not value:
        return ""
    value = value.strip().lower()
    if (
        not re.fullmatch(r"[a-z0-9._-]{8,128}", value)
        or len(set(re.sub(r"[^a-z0-9]", "", value))) < 4
        or value in {"unknown", "undefined", "notavailable", "default", "unsupported"}
    ):
        return ""
    return f"udid:{sha256(value.encode()).hexdigest()}"


def unique_index[T](items: Iterable[tuple[str, T]]) -> dict[str, T]:
    """Do not silently choose between two records claiming the same key."""
    groups = defaultdict(list)
    for key, item in items:
        if key:
            groups[key].append(item)
    return {key: values[0] for key, values in groups.items() if len(values) == 1}


def device_identifier(prefix: str) -> str:
    """Preserve existing HA device identifiers for legacy local prefixes."""
    try:
        ipaddress.ip_address(prefix)
    except ValueError:
        return prefix if ":" in prefix else f"camera:{prefix}"
    return f"camera:{prefix}"


@dataclass(frozen=True)
class Observation:
    route: str = field(repr=False)
    keys: frozenset[str] = field(repr=False)
    ambiguous: bool = False
    unverified_manual_link: bool = False


@dataclass(frozen=True)
class Anchor:
    prefix: str = field(repr=False)
    keys: frozenset[str] = field(repr=False)
    enabled: bool = True
    camera_enabled: bool = False


@dataclass
class Resolution:
    prefixes: dict[str, str] = field(default_factory=dict, repr=False)
    aliases: dict[str, str] = field(default_factory=dict, repr=False)
    macs: dict[str, str] = field(default_factory=dict, repr=False)
    retained_ids: dict[str, str] = field(default_factory=dict, repr=False)
    blocked_entity_ids: set[str] = field(default_factory=set, repr=False)
    historical_prefixes: dict[str, str] = field(default_factory=dict, repr=False)
    blocked: set[str] = field(default_factory=set, repr=False)
    blocked_reasons: dict[str, str] = field(default_factory=dict, repr=False)
    conflicted: set[str] = field(default_factory=set, repr=False)
    conflicts: int = 0
    provisional: int = 0
    orbweb_video_prefixes: dict[str, str] = field(default_factory=dict, repr=False)

    def prefix(self, route: str) -> str:
        return self.prefixes.get(route, route)

    def block(self, route: str, reason: str) -> None:
        self.blocked.add(route)
        self.blocked_reasons[route] = reason

    def entity_id(self, route: str, suffix: str) -> str:
        """Return the registry unique ID, not the user-visible entity ID."""
        target = f"{self.prefix(route)}:{suffix}"
        return self.retained_ids.get(target, target)


def resolve(
    observations: Iterable[Observation],
    saved: Mapping[str, str],
    anchors: Iterable[Anchor] = (),
) -> Resolution:
    """Resolve strong evidence; IP and names are never matching evidence.

    Existing registry prefixes are retained as opaque identifiers. When two
    enabled identities disagree, retain only independently proven legacy routes.
    A disabled historical alias cannot displace a single enabled identity.
    """
    observations = tuple(observations)
    anchors = tuple(anchors)

    def known_prefixes(item: Observation) -> set[str]:
        return {saved[key] for key in item.keys if key in saved} | {
            anchor.prefix
            for anchor in anchors
            if anchor.keys & item.keys and anchor.enabled
        }

    groups: list[list[Observation]] = []
    for observation in observations:
        matches = [
            group
            for group in groups
            if any(
                observation.keys & item.keys
                or known_prefixes(observation) & known_prefixes(item)
                for item in group
            )
        ]
        merged = [observation]
        for group in matches:
            merged.extend(group)
            groups.remove(group)
        groups.append(merged)

    result = Resolution(
        aliases=dict(saved),
        conflicts=sum(item.ambiguous for item in observations),
    )
    for group in groups:
        keys = frozenset().union(*(item.keys for item in group))
        known = {saved[key] for key in keys if key in saved}
        matched = [a for a in anchors if a.keys & keys]
        active = {a.prefix for a in matched if a.enabled}
        candidates = known | active
        historical = {a.prefix for a in matched}
        macs = {key[4:] for key in keys if key.startswith("mac:")}
        cloud = {key for key in keys if key.startswith("cloud:")}
        local_routes = {
            item.route
            for item in group
            if not item.route.startswith(("cloud:", "manual:"))
        }
        stored_macs = {
            key[4:]
            for key, value in saved.items()
            if key.startswith("mac:") and value in candidates
        }
        hardware_conflict = len(macs) > 1 or bool(
            macs and stored_macs and macs != stored_macs
        )
        if (
            len(candidates) > 1
            or hardware_conflict
            or len(cloud) > 1
            or len(local_routes) > 1
        ):
            if hardware_conflict:
                reason = "conflicting_hardware_evidence"
            elif len(cloud) > 1:
                reason = "multiple_cloud_registrations"
            elif len(local_routes) > 1:
                reason = "multiple_lan_routes"
            else:
                reason = "competing_registry_identities"
            result.conflicts += 1
            for item in group:
                result.conflicted.add(item.route)
                # In a proven LAN/cloud overlap, retain existing independent
                # registry records until the owner resolves the conflict.
                # Never assign a new ID or share a MAC in an ambiguous group.
                evidence = (
                    {item.route}
                    if item.route.startswith("cloud:")
                    else {key for key in item.keys if key.startswith("mac:")}
                )
                exact = {
                    anchor.prefix
                    for anchor in matched
                    if anchor.enabled and anchor.keys & evidence
                }
                safe_overlap = (
                    len(candidates) > 1
                    and len(macs) == 1
                    and len(cloud) == 1
                    and len(local_routes) <= 1
                    and (not stored_macs or stored_macs == macs)
                )
                if safe_overlap and len(exact) == 1:
                    result.prefixes[item.route] = next(iter(exact))
                else:
                    result.prefixes[item.route] = item.route
                    result.block(item.route, reason)
            if (
                len(group) == 2
                and len(cloud) == len(macs) == len(local_routes) == 1
                and len(candidates) == 2
                and not any(item.ambiguous for item in group)
                and (not stored_macs or stored_macs == macs)
            ):
                cloud_route = next(iter(cloud))
                local_route = next(iter(local_routes))
                hardware_key = f"mac:{next(iter(macs))}"
                local_evidence = [
                    a for a in matched if a.camera_enabled and hardware_key in a.keys
                ]
                cloud_evidence = [
                    a
                    for a in matched
                    if a.camera_enabled
                    and a.prefix == cloud_route
                    and cloud_route in a.keys
                ]
                if (
                    any(item.route == cloud_route for item in group)
                    and any(
                        item.route == local_route and item.unverified_manual_link
                        for item in group
                    )
                    and len(local_evidence) == len(cloud_evidence) == 1
                    and local_evidence[0].prefix == local_route
                    and candidates == {cloud_route, local_route}
                    and local_evidence[0].keys <= keys
                    and cloud_evidence[0].keys <= keys
                ):
                    # The owned Orbweb target is independent of the unverified IP.
                    # Keep both registry identities; only resume the legacy video.
                    result.prefixes[cloud_route] = cloud_route
                    result.blocked.discard(cloud_route)
                    result.blocked_reasons.pop(cloud_route, None)
                    result.prefixes[local_route] = local_route
                    result.block(local_route, "manual_lan_hardware_unverified")
                    result.orbweb_video_prefixes[cloud_route] = local_route
            continue
        if candidates:
            prefix = next(iter(candidates))
        elif len(historical) == 1:
            prefix = next(iter(historical))
        elif len(historical) > 1:
            result.conflicts += 1
            for item in group:
                result.prefixes[item.route] = item.route
                result.block(item.route, "multiple_historical_identities")
                result.conflicted.add(item.route)
            continue
        elif cloud:
            prefix = next(iter(cloud))
        elif macs:
            prefix = f"mac:{next(iter(macs))}"
        elif keys:
            prefix = sorted(keys)[0]
        else:
            prefix = group[0].route
            result.provisional += 1
            # An unverified IP cannot impersonate a previously verified camera.
            if prefix in saved.values() or any(a.prefix == prefix for a in anchors):
                for item in group:
                    result.block(item.route, "unverified_existing_identity")
        for item in group:
            result.prefixes[item.route] = prefix
            if len(macs) == 1:
                result.macs[item.route] = next(iter(macs))
        for key in keys:
            result.aliases[key] = prefix
        for old in historical:
            result.historical_prefixes[old] = prefix
    # Distinct physical observations must not share a previously reused prefix.
    by_prefix: dict[str, list[list[Observation]]] = defaultdict(list)
    for group in groups:
        for prefix in {result.prefixes[item.route] for item in group}:
            by_prefix[prefix].append(group)
    for prefix, owners in by_prefix.items():
        if len(owners) <= 1:
            continue
        result.orbweb_video_prefixes = {
            route: video_prefix
            for route, video_prefix in result.orbweb_video_prefixes.items()
            if video_prefix != prefix
        }
        result.conflicts += 1
        for group in owners:
            for item in group:
                if result.prefixes[item.route] == prefix:
                    result.prefixes[item.route] = item.route
                    result.block(item.route, "shared_saved_identity")
                    result.conflicted.add(item.route)
                    result.macs.pop(item.route, None)
                    result.orbweb_video_prefixes.pop(item.route, None)
                    for key in item.keys:
                        if key not in saved:
                            result.aliases.pop(key, None)
    return result


def observations_for_cameras(
    cloud_cameras, local_specs, local_macs, local_udids=None, saved=None
):
    """Link only a unique cloud MAC or an explicitly associated registration."""
    counts = Counter(
        mac
        for camera in cloud_cameras
        if (mac := normalize_hardware_mac(camera.mac_address))
    )
    cloud_keys = {}
    models = {}
    for camera in cloud_cameras:
        route = f"cloud:{camera.registration_id}"
        mac = normalize_hardware_mac(camera.mac_address)
        keys = {route}
        if mac and counts[mac] == 1:
            keys.add(f"mac:{mac}")
        cloud_keys[camera.registration_id] = keys
        models[camera.registration_id] = getattr(camera, "model_code", None)
        yield Observation(route, frozenset(keys), bool(mac and counts[mac] > 1))
    udids = {host: udid_alias(value) for host, value in (local_udids or {}).items()}
    udid_counts = Counter(key for key in udids.values() if key)
    for spec in local_specs:
        measured = normalize_hardware_mac(local_macs.get(spec.host))
        declared = normalize_hardware_mac(spec.cloud_mac)
        keys = set()
        mac = measured or declared
        contradictory = bool(measured and declared and measured != declared)
        if spec.source == "cloud_manual" and not measured:
            # A cloud-provided MAC is not a measurement of the configured IP.
            mac = normalize_hardware_mac(getattr(spec, "verified_mac", None))
        if mac:
            keys.add(f"mac:{mac}")
        udid = udids.get(spec.host, "")
        if udid and udid_counts[udid] == 1 and (mac or udid in (saved or {})):
            keys.add(udid)
        registration = spec.cloud_registration_id
        if registration and not contradictory:
            known = cloud_keys.get(registration, set())
            declared_cloud_macs = {key for key in known if key.startswith("mac:")}
            if mac and declared_cloud_macs and f"mac:{mac}" not in declared_cloud_macs:
                contradictory = True
            else:
                keys.add(f"cloud:{registration}")
        yield Observation(
            spec.host,
            frozenset(keys),
            contradictory
            or getattr(spec, "identity_conflict", False)
            or bool(udid and udid_counts[udid] > 1),
            unverified_manual_link=(
                spec.source == "cloud_manual"
                and models.get(registration) == "4855"
                and not mac
                and registration is not None
                and keys == {f"cloud:{registration}"}
            ),
        )

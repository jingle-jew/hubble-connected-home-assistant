"""Diagnostics for Hubble Connected."""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .discovery import normalize_mac
from .probe_registry import safe_value
from .probe_report import Schema
from .runtime_diagnostics import safe_firmware, safe_model

if TYPE_CHECKING:
    from . import HubbleConfigEntry

_LOGGER = logging.getLogger(__name__)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HubbleConfigEntry
) -> dict[str, Any]:
    """Return diagnostics without credentials."""
    direct_endpoints = entry.runtime_data.direct_rtsp_endpoints
    orbweb_mappings = entry.runtime_data.orbweb_mappings
    coordinator = entry.runtime_data.local_coordinator
    cloud_coordinator = entry.runtime_data.cloud_coordinator
    orbweb_command_coordinator = entry.runtime_data.orbweb_command_coordinator
    aliases = entry.runtime_data.camera_aliases
    registry_aliases = getattr(entry.runtime_data, "registry_aliases", aliases)
    registered = Counter[str]()
    disabled = Counter[str]()
    registry_devices: defaultdict[str, set[str]] = defaultdict(set)
    for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        key = entity.unique_id.rpartition(":")[0]
        if (alias := registry_aliases.get(key)) is not None:
            registered[alias] += 1
            disabled[alias] += int(entity.disabled)
            if entity.device_id is not None:
                registry_devices[entity.device_id].add(alias)
    aliases_sharing_registry_device = {
        alias
        for associated_aliases in registry_devices.values()
        if len(associated_aliases) > 1
        for alias in associated_aliases
    }
    cameras = {
        alias: {
            **details,
            "registry_entities_now": registered[alias],
            "registry_entities_disabled": disabled[alias],
            "registry_device_shared": alias in aliases_sharing_registry_device,
        }
        for alias, details in entry.runtime_data.camera_routes.items()
    }
    cloud_macs = {
        normalize_mac(camera.mac_address)
        for camera in entry.runtime_data.cloud_cameras
        if camera.mac_address
    }
    discovered_cloud_macs = {
        normalize_mac(spec.cloud_mac or "")
        for spec in entry.runtime_data.local_camera_specs
        if spec.cloud_mac
    }
    local_cameras: list[dict[str, Any]] = []
    if coordinator is not None:
        for index, data in enumerate(coordinator.data.values(), start=1):
            local_cameras.append(
                {
                    "camera_index": index,
                    "camera_alias": aliases[data.spec.host],
                    "discovery_source": data.spec.source,
                    "cloud_match": (
                        normalize_mac(data.spec.cloud_mac or data.mac or "")
                        in cloud_macs
                    ),
                    "available": data.available,
                    "temperature_c": data.temperature,
                    "has_wifi_connection_state": data.wifi_connection_state is not None,
                    "wifi_strength_percent": data.wifi_strength,
                    "video_bitrate_kbit_s": data.video_bitrate,
                    "brightness": data.brightness,
                    "contrast": data.contrast,
                    "indicator_led": data.blink_led,
                    "ceiling_mount": data.flipup,
                    "firmware_version": safe_firmware(data.firmware_version),
                    "default_version": safe_firmware(data.default_version),
                    "model_code": safe_model(data.model_code),
                    "night_vision": data.night_vision,
                    "speaker_volume": data.speaker_volume,
                    "has_error": data.error is not None,
                }
            )
    backends: list[str] = []
    if direct_endpoints:
        backends.append("local_rtsp")
    if orbweb_mappings is not None:
        backends.append("orbweb_lan")
    backend = "+".join(backends) if backends else "local_only"
    return {
        "backend": backend,
        "cameras": cameras,
        "capability_observations": [
            {"camera_alias": alias, "backend": source, "getters": states}
            for (
                alias,
                source,
            ), states in entry.runtime_data.capabilities.latest.items()
        ],
        "capability_discovery": list(entry.runtime_data.probe.reports.values()),
        "identity_review": entry.runtime_data.identity_review,
        "manual_orbweb": (
            {
                "configured": True,
                "model": entry.runtime_data.manual_orbweb_camera.model,
                "owner_authentication": True,
                "rtsp_port": entry.runtime_data.manual_orbweb_camera.rtsp_port,
                "rtsp_path": entry.runtime_data.manual_orbweb_camera.rtsp_path,
            }
            if entry.runtime_data.manual_orbweb_camera is not None
            else {"configured": False}
        ),
        "direct_rtsp_camera_count": len(direct_endpoints),
        "orbweb_lan_camera_count": (
            len(orbweb_mappings.hosts) if orbweb_mappings is not None else 0
        ),
        "verified_controls": {
            "ceiling_mount": {"off": 0, "on": 1},
            "indicator_led": {"off": 0, "on": 1},
            "night_vision": {"auto": 0, "on": 1, "off": 2},
            "video_bitrate_kbit_s": [100, 200, 300, 400, 600, 800, 1000],
            "brightness": {"minimum": 1, "maximum": 8, "step": 1},
            "contrast": {"minimum": 1, "maximum": 8, "step": 1},
        },
        "local_cameras": local_cameras,
        "cloud_command_cameras": [
            {
                "camera_index": index,
                "camera_alias": aliases[f"cloud:{data.camera.registration_id}"],
                "model_code": safe_model(data.camera.model_code),
                "available": data.available,
                "temperature_c": data.temperature,
                "wifi_strength_percent": data.wifi_strength,
                "video_bitrate_kbit_s": data.video_bitrate,
                "has_error": data.error is not None,
            }
            for index, data in enumerate(
                cloud_coordinator.data.values() if cloud_coordinator else (),
                start=1,
            )
        ],
        "orbweb_command_cameras": [
            {
                "camera_index": index,
                "camera_alias": aliases[f"cloud:{data.camera.registration_id}"],
                "model_code": safe_model(data.camera.model_code),
                "available": data.available,
                "temperature_c": data.temperature,
                "wifi_strength_percent": data.wifi_strength,
                "video_bitrate_kbit_s": data.video_bitrate,
                "brightness": data.brightness,
                "contrast": data.contrast,
                "night_vision": data.night_vision,
                "ceiling_mount": data.flipup,
                "has_error": data.error is not None,
                "source": "local_orbweb_http",
            }
            for index, data in enumerate(
                orbweb_command_coordinator.data.values()
                if orbweb_command_coordinator
                else (),
                start=1,
            )
        ],
        "cloud_inventory": [
            {
                "camera_index": index,
                "camera_alias": aliases[f"cloud:{camera.registration_id}"],
                "discovery_source": camera.discovery_source,
                "device_model_id": safe_value(
                    "device_model_id", camera.device_model_id
                ),
                "firmware_version": safe_firmware(camera.firmware_version),
                "is_available": camera.is_available,
                "has_network_strength": camera.network_strength is not None,
                "cloud_temperature_c": safe_value(
                    "temperature", camera.cloud_temperature
                ),
                "setting_count": len(camera.settings),
                "setting_keys": _setting_keys(camera.settings),
                "has_snapshot": bool(camera.snapshot_url),
                "has_mac": bool(normalize_mac(camera.mac_address or "")),
                "arp_match": (
                    normalize_mac(camera.mac_address or "") in discovered_cloud_macs
                ),
                "has_orbweb_credentials": camera.has_orbweb_credentials,
            }
            for index, camera in enumerate(entry.runtime_data.cloud_cameras, start=1)
        ],
    }


def record_camera_routes(
    hass: HomeAssistant,
    entry: HubbleConfigEntry,
    binding_conflicts: frozenset[str],
) -> None:
    """Record setup decisions and pre-existing registry counts by camera alias."""
    runtime = entry.runtime_data
    aliases = runtime.camera_aliases
    registry_aliases = getattr(runtime, "registry_aliases", aliases)
    cameras = runtime.camera_routes
    inventory_macs = Counter(
        mac
        for camera in runtime.cloud_cameras
        if (mac := normalize_mac(camera.mac_address or ""))
    )
    for alias in aliases.values():
        cameras[alias] = {
            "video_backend": "none",
            "local_command_entities": False,
            "image_level_entities": False,
            "orbweb_command_entities": False,
            "cloud_command_entities": False,
            "video_binding": False,
            "command_binding": False,
            "binding_conflict": False,
            "shared_target": False,
        }
    for camera in runtime.cloud_cameras:
        details = cameras[aliases[f"cloud:{camera.registration_id}"]]
        details.update(
            model=safe_model(camera.model_code),
            firmware=safe_firmware(camera.firmware_version),
            discovery=camera.discovery_source,
            has_orbweb_credentials=camera.has_orbweb_credentials,
            shared_mac=inventory_macs[normalize_mac(camera.mac_address or "")] > 1,
        )

    local_data = runtime.local_coordinator.data if runtime.local_coordinator else {}
    local_hosts = {spec.host for spec in runtime.local_entity_specs}
    image_hosts = {spec.host for spec in runtime.image_level_entity_specs}
    for spec in runtime.local_camera_specs:
        details = cameras[aliases[spec.host]]
        details.update(
            lan_discovery=spec.source,
            local_command_entities=spec.host in local_hosts,
            image_level_entities=spec.host in image_hosts,
            direct_rtsp_probe=(
                "supported" if spec.host in runtime.direct_rtsp_endpoints else "unknown"
            ),
        )
        if data := local_data.get(spec.host):
            details["model"] = safe_model(data.model_code) or details.get("model")
            details["firmware"] = safe_firmware(data.firmware_version) or details.get(
                "firmware"
            )
        if spec.host in runtime.direct_rtsp_endpoints:
            details["video_backend"] = "local_rtsp"
    if camera := runtime.manual_orbweb_camera:
        cameras[aliases[camera.key]].update(model=camera.model, discovery="manual")

    targets = {
        binding.key: binding.target_id
        for binding in (*runtime.orbweb_streams, *runtime.orbweb_command_bindings)
    }
    target_counts = Counter(targets.values())
    for key, target in targets.items():
        cameras[aliases[key]]["shared_target"] = target_counts[target] > 1
    for binding in runtime.orbweb_streams:
        cameras[aliases[binding.key]].update(
            video_backend="orbweb_lan",
            video_binding=True,
            normalized=(
                binding.key in runtime.rtsp_normalization_keys
                and runtime.rtsp_restream is not None
            ),
        )
    for binding in runtime.orbweb_command_bindings:
        cameras[aliases[binding.key]].update(
            command_binding=True, orbweb_command_entities=True
        )
    for camera in runtime.cloud_command_cameras:
        cameras[aliases[f"cloud:{camera.registration_id}"]][
            "cloud_command_entities"
        ] = True
    for key in binding_conflicts:
        cameras[aliases[key]]["binding_conflict"] = True

    registry_counts = Counter(
        registry_aliases[prefix]
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
        if (prefix := entity.unique_id.rpartition(":")[0]) in registry_aliases
    )
    for alias, details in cameras.items():
        details["registry_entities_before_setup"] = registry_counts[alias]
        details["mapping_shared"] = (
            details["video_binding"] and details["command_binding"]
        )
        details["command_backends"] = [
            backend
            for backend, field in (
                ("local_http", "local_command_entities"),
                ("orbweb_http", "orbweb_command_entities"),
                ("cloud", "cloud_command_entities"),
            )
            if details[field]
        ]
        details["video_selection"] = {
            "local_rtsp": "direct_probe_passed",
            "orbweb_lan": "orbweb_binding_selected",
            "none": "no_video_route",
        }[str(details["video_backend"])]
        _LOGGER.debug("Hubble camera=%s setup=%s", alias, details)


def _setting_keys(settings):
    schema = Schema()
    return [schema.key(key) for key in sorted(settings)[:64]]

"""Hubble Connected integration."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

from go2rtc_client import Go2RtcRestClient
from homeassistant.components.go2rtc import _DATA_GO2RTC
from homeassistant.components.go2rtc.const import HA_MANAGED_URL
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .cloud import (
    DEFAULT_CLOUD_PROFILE,
    HubbleCloudCamera,
    HubbleCloudClient,
    HubbleCloudError,
    parse_cloud_camera_ids,
)
from .const import (
    CONF_CLOUD_CAMERA_HOSTS,
    CONF_CLOUD_CAMERA_IDS,
    CONF_CLOUD_LOGIN,
    CONF_CLOUD_PASSWORD,
    CONF_LOCAL_CAMERAS,
    CONF_ORBWEB_ACCOUNT,
    CONF_ORBWEB_HOST,
    CONF_ORBWEB_PASSWORD,
    CONF_ORBWEB_SID,
    CONF_PROVIDER,
    CONF_RTSP_PASSWORD,
    CONF_RTSP_USERNAME,
    DIRECT_RTSP_PASSWORD,
    DIRECT_RTSP_PATH,
    DIRECT_RTSP_PORT,
    DIRECT_RTSP_USERNAME,
    DOMAIN,
    PLATFORMS,
    PROVIDER_HUBBLE,
    PROVIDER_MANUAL_VM85,
)
from .coordinator import (
    HubbleCloudCoordinator,
    HubbleLocalCoordinator,
    HubbleOrbwebCommandCoordinator,
)
from .diagnostics import record_camera_routes
from .discovery import (
    async_discover_cloud_cameras,
    select_image_level_entity_specs,
    select_local_entity_specs,
)
from .identity import Observation, Resolution, observations_for_cameras, resolve
from .local import (
    HubbleLocalCameraSpec,
    parse_local_camera_specs,
)
from .manual_orbweb import ManualOrbwebCamera, build_manual_orbweb_camera
from .migration import (
    MigrationPlan,
    apply_approved_migration,
    can_remove_residual_device,
    plan_migration,
    registry_anchors,
    snapshot_registry,
)
from .orbweb import OrbwebLanMappingPool
from .readings_7101 import Hubble7101ReadCoordinator, is_confirmed_7101
from .restream import HubbleRestreamError, HubbleRtspRestreamManager
from .rtsp import HubbleRtspEndpoint, async_probe_rtsp_candidates
from .runtime_diagnostics import (
    CapabilityObservations,
    new_camera_alias,
)
from .stream_bindings import (
    HubbleOrbwebCommandBinding,
    HubbleOrbwebStreamBinding,
    build_manual_orbweb_stream_binding,
    build_orbweb_command_bindings,
    build_orbweb_stream_bindings,
    reconcile_orbweb_command_bindings,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class HubbleRuntimeData:
    """Runtime state shared by Hubble Connected entities."""

    local_camera_specs: tuple[HubbleLocalCameraSpec, ...]
    local_entity_specs: tuple[HubbleLocalCameraSpec, ...]
    image_level_entity_specs: tuple[HubbleLocalCameraSpec, ...]
    local_coordinator: HubbleLocalCoordinator | None
    cloud_coordinator: HubbleCloudCoordinator | None
    orbweb_command_coordinator: HubbleOrbwebCommandCoordinator | None
    readings_7101: Hubble7101ReadCoordinator | None
    cloud_cameras: tuple[HubbleCloudCamera, ...]
    cloud_command_cameras: tuple[HubbleCloudCamera, ...]
    orbweb_command_cameras: tuple[HubbleCloudCamera, ...]
    orbweb_command_bindings: tuple[HubbleOrbwebCommandBinding, ...]
    direct_rtsp_endpoints: dict[str, HubbleRtspEndpoint]
    orbweb_streams: tuple[HubbleOrbwebStreamBinding, ...]
    orbweb_mappings: OrbwebLanMappingPool | None
    rtsp_normalization_keys: frozenset[str]
    rtsp_restream: HubbleRtspRestreamManager | None
    manual_orbweb_camera: ManualOrbwebCamera | None
    camera_aliases: dict[str, str]
    camera_routes: dict[str, dict[str, object]]
    registry_aliases: dict[str, str]
    capabilities: CapabilityObservations
    identity: Resolution
    identity_store: Store
    identity_storage: dict
    identity_migration: MigrationPlan
    identity_review: dict[str, int]


type HubbleConfigEntry = ConfigEntry[HubbleRuntimeData]

_LEGACY_BRIDGE_KEYS = frozenset(
    {"host", "port", "path", "username", "password", "stream_camera_host"}
)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Expose the experimental action without executing any diagnostic."""
    from .validation_7101 import register_validation_action

    register_validation_action(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: HubbleConfigEntry) -> bool:
    """Remove unsupported development-bridge settings from older entries."""
    if entry.version >= 2:
        return True
    data = {
        key: value
        for key, value in entry.data.items()
        if key not in _LEGACY_BRIDGE_KEYS
    }
    options = {
        key: value
        for key, value in entry.options.items()
        if key not in _LEGACY_BRIDGE_KEYS
    }
    hass.config_entries.async_update_entry(
        entry,
        data=data,
        options=options,
        version=2,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HubbleConfigEntry) -> bool:
    """Set up Hubble Connected from a config entry."""
    provider = entry.options.get(
        CONF_PROVIDER, entry.data.get(CONF_PROVIDER, PROVIDER_HUBBLE)
    )
    manual_orbweb_camera: ManualOrbwebCamera | None = None
    if provider == PROVIDER_MANUAL_VM85:

        def value(key: str, default: str = "") -> str:
            return str(entry.options.get(key, entry.data.get(key, default)))

        manual_orbweb_camera = build_manual_orbweb_camera(
            name=entry.title,
            host=value(CONF_ORBWEB_HOST),
            target_id=value(CONF_ORBWEB_SID),
            auth_account=value(CONF_ORBWEB_ACCOUNT),
            auth_password=value(CONF_ORBWEB_PASSWORD),
            rtsp_username=value(CONF_RTSP_USERNAME),
            rtsp_password=value(CONF_RTSP_PASSWORD),
        )
        configured_camera_specs = ()
    else:
        configured_camera_specs = parse_local_camera_specs(
            entry.options.get(
                CONF_LOCAL_CAMERAS, entry.data.get(CONF_LOCAL_CAMERAS, "")
            )
        )
    configured_cloud_camera_ids = parse_cloud_camera_ids(
        entry.options.get(
            CONF_CLOUD_CAMERA_IDS,
            entry.data.get(CONF_CLOUD_CAMERA_IDS, ""),
        )
    )
    cloud_cameras: tuple[HubbleCloudCamera, ...] = ()
    command_camera_candidates: tuple[HubbleCloudCamera, ...] = ()
    cloud_command_cameras: tuple[HubbleCloudCamera, ...] = ()
    orbweb_command_cameras: tuple[HubbleCloudCamera, ...] = ()
    cloud_coordinator = None
    orbweb_command_coordinator = None
    cloud_client = None
    cloud_session = None
    cloud_login = entry.options.get(
        CONF_CLOUD_LOGIN, entry.data.get(CONF_CLOUD_LOGIN, "")
    )
    cloud_password = entry.options.get(
        CONF_CLOUD_PASSWORD, entry.data.get(CONF_CLOUD_PASSWORD, "")
    )
    if cloud_login and cloud_password:
        _LOGGER.debug("Checking Hubble cloud account during integration startup")
        cloud_client = HubbleCloudClient(async_get_clientsession(hass))
        try:
            cloud_session = await cloud_client.async_authenticate(
                cloud_login, cloud_password
            )
        except HubbleCloudError:
            _LOGGER.debug(
                "Continuing Hubble integration startup in local mode "
                "after cloud authentication failed"
            )
        else:
            (
                cloud_cameras,
                command_camera_candidates,
            ) = await cloud_client.async_get_account_cameras(
                cloud_session, configured_cloud_camera_ids
            )

            diagnostic_path = Path(hass.config.path("hubble_cloud_structure.json"))
            diagnostic_payload = [
                {
                    "device_model_id": camera.device_model_id,
                    "root_key_count": len(camera.structure_root_keys),
                    "orbweb_key_count": len(camera.structure_orbweb_keys),
                    "device_status_key_count": len(camera.structure_device_status_keys),
                    "device_key_count": len(camera.structure_device_keys),
                    "has_mac": bool(camera.mac_address),
                    "has_orbweb": camera.has_orbweb_credentials,
                }
                for camera in cloud_cameras
            ]
            await hass.async_add_executor_job(
                diagnostic_path.write_text,
                json.dumps(diagnostic_payload, indent=2, sort_keys=True),
                "utf-8",
            )
    elif manual_orbweb_camera is None:
        _LOGGER.debug(
            "Skipping Hubble cloud authentication during integration startup "
            "because account credentials are not configured"
        )

    cameras_7101 = (
        tuple(camera for camera in cloud_cameras if is_confirmed_7101(camera))
        if cloud_session is not None and cloud_session.profile == DEFAULT_CLOUD_PROFILE
        else ()
    )
    camera_ids_7101 = {camera.registration_id for camera in cameras_7101}
    command_camera_candidates = tuple(
        camera
        for camera in command_camera_candidates
        if camera.registration_id not in camera_ids_7101
    )
    if manual_orbweb_camera is None:
        local_camera_specs = await async_discover_cloud_cameras(
            hass,
            cloud_cameras,
            configured_camera_specs,
            entry.options.get(
                CONF_CLOUD_CAMERA_HOSTS, entry.data.get(CONF_CLOUD_CAMERA_HOSTS, {})
            ),
        )
        local_entity_specs = select_local_entity_specs(
            local_camera_specs, command_camera_candidates, cloud_cameras
        )
    else:
        local_camera_specs = ()
        local_entity_specs = ()
    # Exclude these cameras from legacy direct HTTP polling while preserving
    # their existing video bindings and entity registry entries for rollback.
    local_entity_specs = tuple(
        spec
        for spec in local_entity_specs
        if spec.cloud_registration_id not in camera_ids_7101
    )
    camera_aliases = {
        f"cloud:{camera.registration_id}": new_camera_alias()
        for camera in cloud_cameras
    }
    for spec in local_camera_specs:
        camera_aliases[spec.host] = (
            camera_aliases.get(f"cloud:{spec.cloud_registration_id}")
            or new_camera_alias()
        )
    if manual_orbweb_camera is not None:
        camera_aliases[manual_orbweb_camera.key] = new_camera_alias()
    capabilities = CapabilityObservations()
    coordinator = None
    if local_entity_specs:
        coordinator = HubbleLocalCoordinator(
            hass, local_entity_specs, camera_aliases, capabilities
        )
        await coordinator.async_config_entry_first_refresh()
    direct_candidates = (
        HubbleRtspEndpoint(
            host=spec.host,
            port=DIRECT_RTSP_PORT,
            path=DIRECT_RTSP_PATH,
            username=DIRECT_RTSP_USERNAME,
            password=DIRECT_RTSP_PASSWORD,
        )
        for spec in local_camera_specs
    )
    direct_rtsp_endpoints = {
        endpoint.host: endpoint
        for endpoint in await async_probe_rtsp_candidates(direct_candidates)
    }
    coordinator_data = coordinator.data if coordinator is not None else {}
    image_level_entity_specs = select_image_level_entity_specs(
        local_entity_specs,
        coordinator_data,
        cloud_cameras,
    )
    local_macs = {
        spec.host: (
            coordinator_data[spec.host].mac if spec.host in coordinator_data else None
        )
        for spec in local_camera_specs
    }
    identity_store = Store(
        hass, 1, f"{DOMAIN}.{entry.entry_id}.identities", private=True
    )
    identity_storage = await identity_store.async_load() or {}
    saved = identity_storage.get("aliases", {})
    observations = list(
        observations_for_cameras(
            cloud_cameras,
            local_camera_specs,
            local_macs,
            {host: data.udid for host, data in coordinator_data.items()},
            saved,
        )
    )
    if manual_orbweb_camera is not None:
        key = manual_orbweb_camera.key
        observations.append(Observation(key, frozenset({key})))
    rows, devices = snapshot_registry(hass, entry)
    identity = resolve(observations, saved, registry_anchors(rows, devices))
    migration = plan_migration(identity, rows, devices)
    approved = identity_storage.get("approved_migration")
    if approved:
        if apply_approved_migration(hass, entry, migration, approved):
            identity.retained_ids.clear()
            identity.blocked_entity_ids.clear()
            rows, devices = snapshot_registry(hass, entry)
            migration = plan_migration(identity, rows, devices)
        else:
            _LOGGER.warning(
                "Approved Hubble identity migration no longer matches the registry"
            )
        # Approval applies to one exact preview and one setup attempt only.
        identity_storage.pop("approved_migration", None)
    if identity.aliases != saved or approved:
        identity_storage["aliases"] = identity.aliases
        await identity_store.async_save(identity_storage)

    # Keep transport keys private and distinct from persistent registry prefixes.
    aliases_by_prefix = {}
    used_aliases = set()
    for route, alias in tuple(camera_aliases.items()):
        prefix = identity.prefix(route)
        if route in identity.blocked:
            camera_aliases[route] = new_camera_alias()
            continue
        if prefix not in aliases_by_prefix:
            aliases_by_prefix[prefix] = (
                new_camera_alias() if alias in used_aliases else alias
            )
            used_aliases.add(aliases_by_prefix[prefix])
        camera_aliases[route] = aliases_by_prefix[prefix]
    registry_aliases = dict(aliases_by_prefix)
    for target, retained in identity.retained_ids.items():
        prefix = target.rpartition(":")[0]
        if prefix in registry_aliases:
            registry_aliases[retained.rpartition(":")[0]] = registry_aliases[prefix]
    local_camera_specs = tuple(
        spec for spec in local_camera_specs if spec.host not in identity.blocked
    )
    known_3667 = {
        prefix
        for key, prefix in identity.aliases.items()
        if key.startswith("cloud:") and key[8:12] == "3667"
    }
    local_entity_specs = tuple(
        spec
        for spec in local_entity_specs
        if spec.host not in identity.blocked
        and identity.prefix(spec.host) not in known_3667
    )
    local_entity_hosts = {spec.host for spec in local_entity_specs}
    image_level_entity_specs = tuple(
        spec for spec in image_level_entity_specs if spec.host in local_entity_hosts
    )
    direct_rtsp_endpoints = {
        host: endpoint
        for host, endpoint in direct_rtsp_endpoints.items()
        if host not in identity.blocked
    }
    eligible_cloud_cameras = tuple(
        camera
        for camera in cloud_cameras
        if f"cloud:{camera.registration_id}" not in identity.blocked
    )
    command_camera_candidates = tuple(
        camera
        for camera in command_camera_candidates
        if f"cloud:{camera.registration_id}" not in identity.blocked
    )
    if coordinator is not None:
        coordinator.identity = identity
    orbweb_streams = build_orbweb_stream_bindings(
        eligible_cloud_cameras,
        local_camera_specs,
        local_macs,
        direct_rtsp_endpoints,
        identity,
    )
    if manual_orbweb_camera is not None:
        orbweb_streams = (
            *orbweb_streams,
            build_manual_orbweb_stream_binding(manual_orbweb_camera),
        )
    orbweb_command_bindings = build_orbweb_command_bindings(
        command_camera_candidates,
        local_camera_specs,
        identity,
    )
    orbweb_command_bindings, binding_conflicts = reconcile_orbweb_command_bindings(
        orbweb_streams, orbweb_command_bindings
    )
    orbweb_target_ids = {binding.key: binding.target_id for binding in orbweb_streams}
    orbweb_auth_passwords = {
        binding.key: binding.auth_password for binding in orbweb_streams
    }
    orbweb_auth_accounts = {
        binding.key: binding.auth_account
        for binding in orbweb_streams
        if binding.auth_account is not None
    }
    orbweb_route_hosts = {binding.key: binding.route_host for binding in orbweb_streams}
    for binding in orbweb_command_bindings:
        orbweb_target_ids.setdefault(binding.key, binding.target_id)
        orbweb_auth_passwords.setdefault(binding.key, binding.auth_password)
        orbweb_route_hosts.setdefault(binding.key, binding.route_host)
    orbweb_mappings = (
        OrbwebLanMappingPool(
            async_get_clientsession(hass),
            orbweb_target_ids,
            auth_accounts=orbweb_auth_accounts,
            auth_passwords=orbweb_auth_passwords,
            source_route_hosts=orbweb_route_hosts,
            camera_aliases=camera_aliases,
        )
        if orbweb_target_ids
        else None
    )
    orbweb_command_registration_ids = {
        binding.registration_id for binding in orbweb_command_bindings
    }
    orbweb_command_cameras = tuple(
        camera
        for camera in command_camera_candidates
        if camera.registration_id in orbweb_command_registration_ids
    )
    cloud_command_cameras = tuple(
        camera
        for camera in command_camera_candidates
        if camera.registration_id not in orbweb_command_registration_ids
    )
    if orbweb_command_cameras and orbweb_mappings is not None:
        orbweb_command_coordinator = HubbleOrbwebCommandCoordinator(
            hass,
            orbweb_mappings,
            orbweb_command_cameras,
            orbweb_command_bindings,
            camera_aliases,
            capabilities,
        )
        await orbweb_command_coordinator.async_config_entry_first_refresh()
        orbweb_command_coordinator.identity = identity
    if cloud_command_cameras and cloud_client is not None and cloud_session is not None:
        cloud_coordinator = HubbleCloudCoordinator(
            hass,
            cloud_client,
            cloud_session,
            cloud_command_cameras,
            camera_aliases,
            capabilities,
        )
        await cloud_coordinator.async_config_entry_first_refresh()
        cloud_coordinator.identity = identity
    cameras_7101 = tuple(
        camera
        for camera in cameras_7101
        if f"cloud:{camera.registration_id}" not in identity.blocked
    )
    readings_7101 = None
    if cameras_7101 and cloud_client is not None and cloud_session is not None:
        readings_7101 = Hubble7101ReadCoordinator(
            hass,
            entry,
            cloud_client,
            cloud_session,
            cameras_7101,
            cloud_cameras,
            orbweb_streams,
            orbweb_mappings,
        )
    model_by_registration = {
        camera.registration_id: camera.model_code for camera in cloud_cameras
    }
    rtsp_normalization_keys = frozenset(
        binding.key
        for binding in orbweb_streams
        if model_by_registration.get(binding.registration_id or "") in {"1844", "3667"}
    )
    rtsp_restream = _create_rtsp_restream(hass, rtsp_normalization_keys)
    entry.runtime_data = HubbleRuntimeData(
        local_camera_specs=local_camera_specs,
        local_entity_specs=local_entity_specs,
        image_level_entity_specs=image_level_entity_specs,
        local_coordinator=coordinator,
        cloud_coordinator=cloud_coordinator,
        orbweb_command_coordinator=orbweb_command_coordinator,
        readings_7101=readings_7101,
        cloud_cameras=cloud_cameras,
        cloud_command_cameras=cloud_command_cameras,
        orbweb_command_cameras=orbweb_command_cameras,
        orbweb_command_bindings=orbweb_command_bindings,
        direct_rtsp_endpoints=direct_rtsp_endpoints,
        orbweb_streams=orbweb_streams,
        orbweb_mappings=orbweb_mappings,
        rtsp_normalization_keys=rtsp_normalization_keys,
        rtsp_restream=rtsp_restream,
        manual_orbweb_camera=manual_orbweb_camera,
        camera_aliases=camera_aliases,
        camera_routes={},
        registry_aliases=registry_aliases,
        capabilities=capabilities,
        identity=identity,
        identity_store=identity_store,
        identity_storage=identity_storage,
        identity_migration=migration,
        identity_review={},
    )
    from .repairs import update_identity_issues

    update_identity_issues(hass, entry, rows)
    record_camera_routes(hass, entry, binding_conflicts)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: HubbleConfigEntry) -> None:
    """Remove private identity storage only when the user removes the integration."""
    await Store(
        hass, 1, f"{DOMAIN}.{entry.entry_id}.identities", private=True
    ).async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: HubbleConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Authorize HA's manual removal of a verified residual device only."""
    if entry.state is not ConfigEntryState.LOADED:
        return False
    registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    current = device_registry.async_get(device.id)
    if current is None:
        return False
    return can_remove_residual_device(
        current,
        entry.entry_id,
        entry.runtime_data.identity,
        tuple(dr.async_entries_for_config_entry(device_registry, entry.entry_id)),
        lambda device_id: er.async_entries_for_device(
            registry, device_id, include_disabled_entities=True
        ),
    )


async def async_unload_entry(hass: HomeAssistant, entry: HubbleConfigEntry) -> bool:
    """Unload a Hubble Connected config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        if entry.runtime_data.readings_7101 is not None:
            await entry.runtime_data.readings_7101.async_shutdown()
        if entry.runtime_data.rtsp_restream is not None:
            try:
                await entry.runtime_data.rtsp_restream.async_close()
            except HubbleRestreamError as err:
                _LOGGER.warning(
                    "Normalized RTSP cleanup failed: %s", type(err).__name__
                )
        if entry.runtime_data.orbweb_mappings is not None:
            await entry.runtime_data.orbweb_mappings.async_close()
    return unloaded


async def _async_reload_entry(hass: HomeAssistant, entry: HubbleConfigEntry) -> None:
    """Reload entities when local camera options change."""
    await hass.config_entries.async_reload(entry.entry_id)


def _create_rtsp_restream(
    hass: HomeAssistant,
    normalization_keys: frozenset[str],
) -> HubbleRtspRestreamManager | None:
    """Use HA-managed go2rtc when a model needs a shared RTSP source."""
    if not normalization_keys:
        return None
    config = hass.data.get(_DATA_GO2RTC)
    if config is None or config.url != HA_MANAGED_URL:
        _LOGGER.warning(
            "Hubble RTSP restreaming requires Home Assistant-managed go2rtc"
        )
        return None

    client = Go2RtcRestClient(config.session, config.url)

    async def async_delete_stream(name: str) -> None:
        async with config.session.delete(
            urljoin(config.url, "api/streams"), params={"src": name}
        ) as response:
            response.raise_for_status()

    return HubbleRtspRestreamManager(client.streams, async_delete_stream)

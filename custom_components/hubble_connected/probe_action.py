"""Home Assistant entry point for a single owner-authorized camera."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.loader import async_get_integration

from .capability_probe import ProbeBusy, RouteUnavailable, Target
from .const import DOMAIN
from .discovery import ARP_PATH, normalize_mac, parse_arp_table
from .identity import device_identifier
from .local import HubbleLocalClient
from .orbweb.commands import HubbleOrbwebCommandClient
from .probe_registry import TRANSPORTS

ACTION = "discover_capabilities"


def resolve_camera(runtime, identifiers):
    """Join registry IDs to a single account-listed camera and its existing bindings."""
    matches = []
    identity = getattr(runtime, "identity", None)
    for camera in runtime.cloud_cameras:
        route = f"cloud:{camera.registration_id}"
        if not camera.account_listed or (
            identity is not None and route in identity.blocked
        ):
            continue
        specs = [
            s
            for s in runtime.local_camera_specs
            if s.cloud_registration_id == camera.registration_id
        ]
        keys = {f"cloud:{camera.registration_id}", *(f"camera:{s.host}" for s in specs)}
        streams = [
            s
            for s in runtime.orbweb_streams
            if camera.orbweb_sid and s.target_id == camera.orbweb_sid
        ]
        keys.update(s.device_identifier for s in streams)
        if identity is not None:
            # Only select the canonical device; do not revive residual aliases.
            keys = {device_identifier(identity.prefix(route))}
            specs = [s for s in specs if s.host not in identity.blocked]
        if identifiers & keys:
            matches.append((camera, specs, streams))
    return matches


def build_target(hass, runtime, camera, specs, streams):
    spec = specs[0] if len(specs) == 1 else None
    local_read = orbweb_read = None
    mac = normalize_mac(camera.mac_address or "")
    if spec and mac:
        clients = runtime.local_coordinator.clients if runtime.local_coordinator else {}
        local = clients.get(spec.host) or HubbleLocalClient(spec)

        async def verify_address():
            try:
                table = await hass.async_add_executor_job(ARP_PATH.read_text, "utf-8")
            except OSError as err:
                raise RouteUnavailable from err
            if parse_arp_table(table).get(mac) != spec.host:
                raise RouteUnavailable

        async def local_read(command, reserve):
            async def admit():
                await verify_address()
                reserve()

            return await local.async_read_reply(command, admit)

    mappings = runtime.orbweb_mappings
    keys = {s.key for s in streams}
    keys.update(
        b.key
        for b in runtime.orbweb_command_bindings
        if b.registration_id == camera.registration_id
    )
    unique_identity = (
        sum(c.orbweb_sid == camera.orbweb_sid for c in runtime.cloud_cameras) == 1
    )
    if mappings and len(keys) == 1 and unique_identity:
        key = next(iter(keys))
        if key in mappings.hosts and camera.has_orbweb_credentials:
            clients = (
                runtime.orbweb_command_coordinator.clients
                if runtime.orbweb_command_coordinator
                else {}
            )
            orbweb = clients.get(camera.registration_id) or HubbleOrbwebCommandClient(
                mappings, key
            )

            async def orbweb_read(command, reserve):
                return await orbweb.async_read_reply(command, reserve)

    video = (
        "local_rtsp"
        if spec and spec.host in runtime.direct_rtsp_endpoints
        else "orbweb_lan"
        if streams
        else "unknown"
    )
    session = runtime.cloud_session
    return Target(
        camera,
        session.profile if session else "unavailable",
        video,
        runtime.cloud_client,
        session,
        local_read,
        orbweb_read,
    )


def register_probe_action(hass):
    locks = set()

    async def discover(call):
        integration = await async_get_integration(hass, DOMAIN)
        device = dr.async_get(hass).async_get(call.data["device_id"])
        matches = []
        if device:
            ids = {key for domain, key in device.identifiers if domain == DOMAIN}
            entry_ids = (
                (device.config_entry_id,)
                if hasattr(device, "config_entry_id")
                else device.config_entries
            )
            for entry_id in entry_ids:
                entry = hass.config_entries.async_get_entry(entry_id)
                if (
                    entry
                    and entry.domain == DOMAIN
                    and entry.state == ConfigEntryState.LOADED
                ):
                    matches.extend(
                        (entry, *match)
                        for match in resolve_camera(entry.runtime_data, ids)
                    )
        if len(matches) != 1:
            raise ServiceValidationError(
                "Select one loaded Hubble camera listed in the authenticated account."
            )
        entry, camera, specs, streams = matches[0]
        if entry.state != ConfigEntryState.LOADED:
            raise ServiceValidationError("The selected Hubble entry is unloading.")
        runtime = entry.runtime_data
        target = build_target(hass, runtime, camera, specs, streams)
        try:
            report = await runtime.probe.discover(
                target,
                str(integration.version),
                call.data.get("transports", TRANSPORTS),
                locks,
            )
        except ProbeBusy as err:
            raise ServiceValidationError(
                "A discovery is already running for this camera."
            ) from err
        return {
            key: report[key]
            for key in (
                "device_alias",
                "session",
                "build",
                "outcome",
                "request_count",
                "tested_transports",
                "conclusions",
            )
        }

    async_register_admin_service(
        hass,
        DOMAIN,
        ACTION,
        discover,
        schema=vol.Schema(
            {
                vol.Required("device_id"): cv.string,
                vol.Optional("transports"): vol.All(
                    cv.ensure_list, [vol.In(TRANSPORTS)], vol.Length(min=1)
                ),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )

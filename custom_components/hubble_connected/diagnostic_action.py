"""Admin-only opt-in diagnostic action for one account camera."""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .diagnostic_0864 import select_camera, select_routes

_LOGGER = logging.getLogger(__name__)
ACTION = "diagnose_camera"


def register_diagnostic_action(hass):
    async def diagnose(call):
        device = dr.async_get(hass).async_get(call.data["device_id"])
        matches = []
        if device is not None:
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
                    and entry.state is ConfigEntryState.LOADED
                ):
                    camera = select_camera(entry.runtime_data, ids)
                    if camera is not None:
                        matches.append((entry, camera))
        if len(matches) != 1:
            raise ServiceValidationError(
                "Select one loaded account-listed 0864 camera."
            )
        entry, camera = matches[0]

        runtime = entry.runtime_data
        _, binding = select_routes(runtime, camera)
        alias = runtime.camera_aliases[f"cloud:{camera.registration_id}"]
        pool = runtime.orbweb_mappings
        if (
            binding is None
            or pool is None
            or binding.key not in pool.hosts
            or binding.key in runtime.rtsp_normalization_keys
            or runtime.camera_routes.get(alias, {}).get("video_backend") != "orbweb_lan"
            or any(
                runtime.identity.prefix(host) == runtime.identity.prefix(binding.key)
                for host in runtime.direct_rtsp_endpoints
            )
        ):
            raise ServiceValidationError(
                "No uniquely selected observable Orbweb video route for this camera."
            )
        # No active probes, sockets or new readers. Arm and return immediately.
        try:
            report = pool.arm_playback_capture(binding.key, binding.rtsp_port, alias)
        except RuntimeError:
            raise ServiceValidationError(
                "Observation busy or active views present. Close views before arming."
            ) from None
        _LOGGER.info(
            "0864 playback observation camera=%s session=%s state=%s",
            report["camera_alias"],
            report["session"],
            report["state"],
        )
        return report

    async_register_admin_service(
        hass,
        DOMAIN,
        ACTION,
        diagnose,
        schema=vol.Schema({vol.Required("device_id"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )

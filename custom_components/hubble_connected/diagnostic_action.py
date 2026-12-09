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
from .diagnostic_0864 import select_camera
from .discovery import ARP_PATH, parse_arp_table
from .identity import normalize_hardware_mac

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

        async def verify_lan(spec, selected):
            if entry.state is not ConfigEntryState.LOADED:
                return False
            try:
                text = await hass.async_add_executor_job(ARP_PATH.read_text, "utf-8")
            except OSError:
                return False
            mac = normalize_hardware_mac(selected.mac_address)
            return bool(mac and parse_arp_table(text).get(mac) == spec.host)

        try:
            report = await entry.runtime_data.diagnostic_0864.run(
                entry.runtime_data, camera, verify_lan
            )
        except RuntimeError:
            raise ServiceValidationError(
                "Diagnostic unavailable or cooling down."
            ) from None
        _LOGGER.info(
            "0864 diagnostic camera=%s session=%s outcome=%s",
            report["camera_alias"],
            report["session"],
            report["outcome"],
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

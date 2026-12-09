"""Verify the actual Home Assistant action registry with a synthetic config entry."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


@unittest.skipUnless(
    importlib.util.find_spec("homeassistant"), "Home Assistant runtime not installed"
)
class ProbeActionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from homeassistant.config_entries import ConfigEntryState
        from homeassistant.core import HomeAssistant

        from custom_components.hubble_connected import async_setup, probe_action
        from custom_components.hubble_connected.capability_probe import ProbeStore
        from custom_components.hubble_connected.cloud import parse_camera
        from custom_components.hubble_connected.local import HubbleLocalCameraSpec

        self.action = probe_action
        self.hass = HomeAssistant(self.enterContext(tempfile.TemporaryDirectory()))
        self.camera = replace(
            parse_camera(
                {
                    "data": {
                        "registration_id": "AA7101-fixture",
                        "mac_address": "02:00:00:00:00:27",
                        "device_model_id": 15101,
                        "firmware_version": "03.60.32",
                        "name": "reviewer@example.invalid",
                        "device_settings": [
                            {"key": "secret-key-fixture", "value": "explicit-secret"}
                        ],
                    }
                }
            ),
            account_listed=True,
        )
        self.spec = HubbleLocalCameraSpec(
            "fixture",
            "192.0.2.39",
            "cloud_arp",
            self.camera.mac_address,
            self.camera.registration_id,
        )
        self.runtime = SimpleNamespace(
            probe=ProbeStore(),
            identity_review={},
            cloud_cameras=(self.camera,),
            local_camera_specs=(self.spec,),
            orbweb_streams=(),
            orbweb_command_bindings=(),
            orbweb_mappings=None,
            cloud_session=None,
            cloud_client=None,
            orbweb_command_coordinator=None,
            cloud_coordinator=None,
            local_coordinator=None,
            direct_rtsp_endpoints={},
            manual_orbweb_camera=None,
        )
        self.entry = SimpleNamespace(
            domain=probe_action.DOMAIN,
            state=ConfigEntryState.LOADED,
            runtime_data=self.runtime,
        )
        self.hass.config_entries = SimpleNamespace(async_get_entry=lambda _: self.entry)
        self.device = SimpleNamespace(
            identifiers={(probe_action.DOMAIN, "camera:" + self.spec.host)},
            config_entries={"fixture-entry"},
        )
        self.enterContext(
            patch.object(
                probe_action.dr,
                "async_get",
                return_value=SimpleNamespace(
                    async_get=lambda device: (
                        self.device if device == "fixture-device" else None
                    )
                ),
            )
        )
        self.enterContext(
            patch.object(
                probe_action,
                "async_get_integration",
                new=AsyncMock(return_value=SimpleNamespace(version="0.1.2-beta.2")),
            )
        )
        self.assertTrue(await async_setup(self.hass, {}))
        self.assertFalse(self.runtime.probe.reports)

    async def call(self, device="fixture-device", **extra):
        return await self.hass.services.async_call(
            self.action.DOMAIN,
            self.action.ACTION,
            {"device_id": device, **extra},
            blocking=True,
            return_response=True,
        )

    async def test_action_and_downloadable_entry_diagnostics(self):
        from custom_components.hubble_connected.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        with patch.object(
            self.hass, "async_add_executor_job", new=AsyncMock(return_value="")
        ):
            response = await self.call(transports=["lan_http"])
        diagnostic = await async_get_config_entry_diagnostics(self.hass, self.entry)
        report = diagnostic["capability_discovery"][0]
        self.assertEqual(report["session"], response["session"])
        self.assertEqual(report["request_count"], 0)
        self.assertTrue(
            any(
                row.get("reason") == "identity_unverified"
                for row in report["observations"]
            )
        )
        self.assertEqual(report["model"], "7101")
        output = json.dumps(diagnostic, allow_nan=False)
        for secret in (
            "reviewer@example.invalid",
            "secret-key-fixture",
            "explicit-secret",
            self.spec.host,
            self.camera.registration_id,
            self.camera.mac_address,
        ):
            self.assertNotIn(secret, output)

    async def test_refuses_missing_unlisted_and_ambiguous_devices(self):
        from homeassistant.exceptions import ServiceValidationError

        with self.assertRaises(ServiceValidationError):
            await self.call(device="wrong-device")
        self.runtime.cloud_cameras = (replace(self.camera, account_listed=False),)
        with self.assertRaises(ServiceValidationError):
            await self.call()
        self.runtime.cloud_cameras = (self.camera, self.camera)
        with self.assertRaises(ServiceValidationError):
            await self.call()
        self.assertFalse(self.runtime.probe.reports)

    async def test_rejects_free_form_commands_and_foreign_routes(self):
        import voluptuous as vol

        for fields in (
            {"command": "set_brightness"},
            {"url": "https://example.invalid/"},
            {"transports": ["relay"]},
        ):
            with self.assertRaises(vol.Invalid):
                await self.call(**fields)
        self.assertFalse(self.runtime.probe.reports)

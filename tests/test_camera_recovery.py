"""Exercise camera recovery and diagnostics with a minimal Home Assistant API."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


class _Stream:
    def __init__(self, source: str) -> None:
        self.source = source
        self.available = False
        self.update_callback = None
        self.source_updates: list[str] = []

    def set_update_callback(self, callback) -> None:
        self.update_callback = callback

    def update_source(self, source: str) -> None:
        self.source = source
        self.source_updates.append(source)


class _Camera:
    def __init__(self) -> None:
        self.stream_options = {}
        self.stream = None
        self.hass = SimpleNamespace(async_create_task=asyncio.create_task)
        self.async_write_ha_state = Mock()

    async def async_create_stream(self):
        if self.stream is None and (source := await self.stream_source()):
            self.stream = _Stream(source)
            self.stream.set_update_callback(self.async_write_ha_state)
        return self.stream

    async def async_will_remove_from_hass(self) -> None:
        return None


class _Coordinator:
    def __class_getitem__(cls, _item):
        return cls

    def __init__(self, *_args, **_kwargs) -> None:
        pass


class _CoordinatorEntity(_Coordinator):
    def __init__(self, coordinator) -> None:
        self.coordinator = coordinator


def _module(name: str, **attributes):
    module = ModuleType(name)
    vars(module).update(attributes)
    return module


_PACKAGE = "hubble_camera_test"
_PACKAGE_PATH = Path(__file__).parents[1] / "custom_components" / "hubble_connected"
with patch.dict(
    sys.modules,
    {
        _PACKAGE: _module(
            _PACKAGE, __path__=[str(_PACKAGE_PATH)], HubbleConfigEntry=object
        ),
        "homeassistant.components.camera": _module(
            "homeassistant.components.camera",
            Camera=_Camera,
            CameraEntityFeature=SimpleNamespace(STREAM=1),
        ),
        "homeassistant.components.stream": _module(
            "homeassistant.components.stream", Stream=_Stream
        ),
        "homeassistant.core": _module(
            "homeassistant.core",
            callback=lambda function: function,
            HomeAssistant=object,
        ),
        "homeassistant.helpers": _module(
            "homeassistant.helpers",
            entity_registry=SimpleNamespace(
                async_get=lambda hass: hass.registry,
                async_entries_for_config_entry=lambda registry, _entry_id: registry,
            ),
        ),
        "homeassistant.helpers.device_registry": _module(
            "homeassistant.helpers.device_registry", DeviceInfo=dict
        ),
        "homeassistant.helpers.entity_platform": _module(
            "homeassistant.helpers.entity_platform",
            AddConfigEntryEntitiesCallback=object,
        ),
        "homeassistant.helpers.update_coordinator": _module(
            "homeassistant.helpers.update_coordinator",
            DataUpdateCoordinator=_Coordinator,
            CoordinatorEntity=_CoordinatorEntity,
        ),
    },
):
    camera = importlib.import_module(f"{_PACKAGE}.camera")
    coordinator = importlib.import_module(f"{_PACKAGE}.coordinator")
    local = importlib.import_module(f"{_PACKAGE}.local")
    entities = importlib.import_module(f"{_PACKAGE}.entity")
    inventory = importlib.import_module(f"{_PACKAGE}.cloud")
    diagnostics = importlib.import_module(f"{_PACKAGE}.diagnostics")
    runtime = importlib.import_module(f"{_PACKAGE}.runtime_diagnostics")
    capture_module = importlib.import_module(f"{_PACKAGE}.orbweb.playback_diagnostic")


class HubbleCameraRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.listener = SimpleNamespace(host="127.0.0.1", port=39000, is_closed=False)
        self.get_listener = AsyncMock(return_value=self.listener)
        self.camera = camera.HubbleConnectedCamera(
            None,
            stream_key="cloud:private-registration",
            name="Private camera",
            unique_id="private-camera-id",
            device_identifier="private-device-id",
            backend="orbweb_lan",
            orbweb_mappings=SimpleNamespace(async_get_stable_mapping=self.get_listener),
            rtsp_username="private-user",
            rtsp_password="private-password",
            camera_alias="CAM-test",
        )
        self.addAsyncCleanup(self.camera.async_will_remove_from_hass)

    async def test_cached_source_kept_when_only_upstream_transport_failed(self):
        stream = await self.camera.async_create_stream()
        self.get_listener.reset_mock()
        stream.update_callback()
        self.assertIsNone(self.camera._orbweb_refresh_task)
        self.get_listener.assert_not_awaited()
        self.assertEqual(stream.source_updates, [])

    async def test_stale_source_is_replaced_after_transient_open_failure(self):
        stream = await self.camera.async_create_stream()
        first_source = stream.source
        self.listener.is_closed = True
        replacement = SimpleNamespace(host="127.0.0.1", port=39001, is_closed=False)
        failure = OSError(first_source)
        self.get_listener.reset_mock()
        self.get_listener.side_effect = [failure, self.listener, replacement]

        with (
            self.assertLogs(camera.__name__, "DEBUG") as logs,
            patch.object(camera, "RTSP_RECONNECT_DELAYS", (0, 0, 0)),
        ):
            stream.update_callback()
            task = self.camera._orbweb_refresh_task
            stream.update_callback()
            self.assertIs(self.camera._orbweb_refresh_task, task)
            await asyncio.wait_for(task, 1)

        self.assertEqual(self.get_listener.await_count, 3)
        self.assertEqual(len(stream.source_updates), 1)
        self.assertIn(":39001/", stream.source)
        self.assertIsNone(self.camera._orbweb_refresh_task)
        output = "\n".join(logs.output)
        self.assertIn("attempt=3 source_changed=True", output)
        self.assertNotIn("rtsp://", output)
        self.assertNotIn("private-password", output)
        self.assertNotIn("private-registration", output)

    async def test_unload_disarms_callback_and_cancels_inflight_recovery(self):
        stream = await self.camera.async_create_stream()
        self.listener.is_closed = True
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def wait_for_listener(*_args):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        self.get_listener.side_effect = wait_for_listener
        original_callback = stream.update_callback
        original_callback()
        await asyncio.wait_for(started.wait(), 1)
        await self.camera.async_will_remove_from_hass()
        original_callback()
        stream.update_callback()
        self.assertTrue(cancelled.is_set())
        self.assertIsNone(self.camera._orbweb_refresh_task)
        self.assertEqual(stream.source_updates, [])

    async def test_recreated_stream_gets_a_new_callback(self):
        original = await self.camera.async_create_stream()
        self.camera.stream = None
        current = await self.camera.async_create_stream()
        original.update_callback()
        self.camera.async_write_ha_state.assert_not_called()
        current.update_callback()
        self.camera.async_write_ha_state.assert_called_once()


class HubbleDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_control_availability_depends_on_its_own_getter(self):
        class IndicatorControl(entities.HubbleLocalEntity):
            _value_field = "blink_led"

        host = "192.0.2.20"
        controller = SimpleNamespace(
            data={host: SimpleNamespace(available=True, blink_led=None, temperature=21)}
        )
        control = IndicatorControl(controller, host)
        self.assertFalse(control.available)
        controller.data[host].blink_led = 0
        self.assertTrue(control.available)
        controller.data[host].available = False
        self.assertFalse(control.available)

    async def test_local_probe_retries_and_keeps_unknown_distinct_from_unavailable(
        self,
    ):
        spec = local.HubbleLocalCameraSpec("Private name", "192.0.2.20")
        capability = runtime.CapabilityObservations()
        device = coordinator.HubbleLocalCoordinator(
            object(), (spec,), {spec.host: "CAM-test"}, capability
        )
        client = device.clients[spec.host]
        failure = local.HubbleLocalCannotConnect("192.0.2.20 private payload")
        failure.__cause__ = TimeoutError()
        client._async_command = AsyncMock(side_effect=failure)
        with self.assertLogs(runtime.__name__, "DEBUG") as logs:
            first = (await device._async_update_data())[spec.host]
            self.assertFalse(first.available)
            self.assertEqual(
                capability.latest["CAM-test", "local_http"]["temperature"],
                "temporarily_unavailable",
            )

            client._async_command.side_effect = lambda command: (
                "value_temperature: 21.6"
                if command == "value_temperature"
                else "unrecognized private payload"
            )
            second = (await device._async_update_data())[spec.host]
            self.assertEqual(second.temperature, 21.6)
            self.assertEqual(
                capability.latest["CAM-test", "local_http"]["temperature"],
                "supported",
            )
            self.assertEqual(
                capability.latest["CAM-test", "local_http"]["contrast"], "unknown"
            )
            await device._async_update_data()
            client._async_command.side_effect = failure
            third = (await device._async_update_data())[spec.host]
            self.assertFalse(third.available)
            self.assertEqual(
                capability.latest["CAM-test", "local_http"]["temperature"],
                "temporarily_unavailable",
            )
        self.assertEqual(len(logs.output), 3)
        self.assertNotIn("192.0.2.20", "\n".join(logs.output))
        self.assertNotIn("private payload", "\n".join(logs.output))

    async def test_diagnostic_export_redacts_untrusted_vendor_strings(self):
        secret = "rtsp://camera-user:camera-secret@192.0.2.4/blinkhd"
        key = "cloud:AA0864-private-registration"
        cloud = inventory.parse_camera(
            {
                "data": {
                    "registration_id": key.removeprefix("cloud:"),
                    "name": secret,
                    "mac_address": "02:00:00:00:00:09",
                    "orbweb": {"sid": "private-sid", "password": "orbweb-secret"},
                }
            }
        )
        self.assertEqual(cloud.mac_address, "02:00:00:00:00:09")
        alias = "CAM-test"
        capability = runtime.CapabilityObservations()
        capability.update(
            alias, "orbweb_http", {"contrast": None}, unsupported=("contrast",)
        )
        cloud = replace(
            cloud,
            firmware_version="192.0.2.4",
            status=secret,
            network_strength=secret,
            settings={secret: secret},
        )
        other_key = "cloud:AA0864-other-private-registration"
        other_camera = replace(cloud, registration_id=other_key.removeprefix("cloud:"))
        other_alias = "CAM-other"
        data = SimpleNamespace(
            direct_rtsp_endpoints={},
            orbweb_mappings=None,
            local_coordinator=None,
            cloud_coordinator=None,
            orbweb_command_coordinator=None,
            cloud_cameras=(cloud, other_camera),
            cloud_command_cameras=(),
            local_camera_specs=(),
            local_entity_specs=(),
            image_level_entity_specs=(),
            manual_orbweb_camera=None,
            camera_aliases={key: alias, other_key: other_alias},
            camera_routes={},
            identity_review={"historical_camera_entries": 1},
            capabilities=capability,
            orbweb_streams=(
                SimpleNamespace(key=key, target_id="private-sid"),
                SimpleNamespace(key=other_key, target_id="private-sid"),
            ),
            orbweb_command_bindings=(),
            rtsp_normalization_keys=(),
            rtsp_restream=None,
        )
        registry = [
            SimpleNamespace(
                unique_id=f"{key}:camera", disabled=False, device_id="hidden-device"
            ),
            SimpleNamespace(
                unique_id=f"{other_key}:camera",
                disabled=True,
                device_id="hidden-device",
            ),
        ]
        hass = SimpleNamespace(registry=registry)
        entry = SimpleNamespace(runtime_data=data, entry_id="private-entry")
        with self.assertLogs(diagnostics.__name__, "DEBUG") as logs:
            diagnostics.record_camera_routes(hass, entry, frozenset({key}))
        capture = capture_module.PlaybackCapture()
        capture.arm(key, 6667, "CAM-1234567890")
        attempt = capture.begin(key, 6667)
        attempt.tunnel_failed("timeout")
        capture.finish()
        data.orbweb_mappings = SimpleNamespace(hosts={key}, playback_capture=capture)
        result = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
        playback = result["diagnostic_0864_playback"]
        self.assertEqual(playback["build"], "0864-diagnostic-02")
        self.assertEqual(playback["attempts"][0]["outcome"], "tunnel_unavailable")
        self.assertEqual(result["identity_review"], {"historical_camera_entries": 1})
        self.assertEqual(result["cameras"][alias]["registry_entities_now"], 1)
        self.assertTrue(result["cameras"][alias]["binding_conflict"])
        self.assertTrue(result["cameras"][alias]["shared_target"])
        self.assertTrue(result["cameras"][other_alias]["registry_device_shared"])
        self.assertEqual(
            result["cameras"][other_alias]["registry_entities_disabled"], 1
        )
        self.assertEqual(result["cloud_inventory"][0]["camera_alias"], alias)
        self.assertIsNone(result["cloud_inventory"][0]["firmware_version"])
        self.assertEqual(runtime.safe_firmware("3.60.64"), "3.60.64")
        self.assertEqual(
            result["capability_observations"][0]["getters"]["contrast"], "unsupported"
        )
        serialized = json.dumps(result) + "\n".join(logs.output)
        for private in (
            secret,
            key,
            "private-entry",
            "hidden-device",
            other_key,
            "camera-secret",
            "private-sid",
            "orbweb-secret",
            "192.0.2.4",
            "02:00:00:00:00:09",
        ):
            self.assertNotIn(private, serialized)

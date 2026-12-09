"""Synthetic 0864 diagnostics; never use a physical camera or account."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

PACKAGE = "hubble_diagnostic_0864_test"
package = ModuleType(PACKAGE)
package.__path__ = [
    str(Path(__file__).parents[1] / "custom_components" / "hubble_connected")
]
sys.modules[PACKAGE] = package
diag = importlib.import_module(f"{PACKAGE}.diagnostic_0864")
identity = importlib.import_module(f"{PACKAGE}.identity")
cloud = importlib.import_module(f"{PACKAGE}.cloud")
local = importlib.import_module(f"{PACKAGE}.local")
bindings = importlib.import_module(f"{PACKAGE}.stream_bindings")

REG = "AA0864-private-fixture"
MAC = "02:00:00:00:00:08"
HOST = "192.0.2.8"
ROUTE = f"cloud:{REG}"


def fixture(firmware="15.60.36", profile="hubble_partner"):
    camera = replace(
        cloud.parse_camera(
            {
                "data": {
                    "registration_id": REG,
                    "name": "private-name",
                    "mac_address": MAC,
                    "firmware_version": firmware,
                    "orbweb": {"sid": "private-sid", "password": "private-password"},
                }
            }
        ),
        discovery_source="subscription",
    )
    spec = local.HubbleLocalCameraSpec("private-name", HOST, "cloud_arp", MAC, REG, MAC)
    resolved = identity.resolve(
        [
            identity.Observation(ROUTE, frozenset({ROUTE, "mac:020000000008"})),
            identity.Observation(HOST, frozenset({ROUTE, "mac:020000000008"})),
        ],
        {},
    )
    stream = bindings.HubbleOrbwebStreamBinding(
        key=HOST,
        name="private-name",
        unique_id=f"{ROUTE}:camera",
        device_identifier=ROUTE,
        route_host=HOST,
        target_id=camera.orbweb_sid,
        auth_password=camera.orbweb_password,
        registration_id=REG,
    )
    pool = SimpleNamespace(
        hosts={HOST},
        async_get_stable_mapping=AsyncMock(
            side_effect=lambda key, port: SimpleNamespace(host="127.0.0.1", port=port)
        ),
    )
    client = SimpleNamespace(
        async_get_camera=AsyncMock(return_value=camera),
        async_get_temperature=AsyncMock(return_value=21.0),
        async_get_wifi_strength=AsyncMock(return_value=80),
        async_get_video_bitrate=AsyncMock(return_value=300),
    )
    runtime = SimpleNamespace(
        identity=resolved,
        cloud_cameras=(camera,),
        local_camera_specs=(spec,),
        orbweb_streams=(stream,),
        orbweb_mappings=pool,
        direct_rtsp_endpoints={},
        diagnostic_cloud_client=client,
        diagnostic_cloud_session=SimpleNamespace(
            profile=profile, token="private-token"
        ),
        camera_aliases={ROUTE: "CAM-fixture"},
    )
    return runtime, camera


class SelectionTests(unittest.TestCase):
    def test_canonical_only_and_both_firmware_variants(self):
        for firmware, profile in (
            ("15.60.36", "hubble_partner"),
            ("3.60.64", "hubble"),
        ):
            runtime, camera = fixture(firmware, profile)
            self.assertIs(diag.select_camera(runtime, {ROUTE}), camera)
            self.assertIsNone(diag.select_camera(runtime, {"camera:wrong"}))
            spec, stream = diag.select_routes(runtime, camera)
            self.assertEqual(spec.host, HOST)
            self.assertEqual(stream.registration_id, REG)

    def test_non_account_and_blocked_rejected(self):
        runtime, camera = fixture()
        runtime.cloud_cameras = (replace(camera, discovery_source="manual_id"),)
        self.assertIsNone(diag.select_camera(runtime, {ROUTE}))
        runtime.cloud_cameras = (camera,)
        runtime.identity.blocked.add(ROUTE)
        self.assertIsNone(diag.select_camera(runtime, {ROUTE}))

    def test_shared_sid_and_conflicting_lan_rejected(self):
        runtime, camera = fixture()
        runtime.cloud_cameras += (replace(camera, registration_id="AA0864-second"),)
        runtime.local_camera_specs = (
            replace(runtime.local_camera_specs[0], identity_conflict=True),
        )
        self.assertEqual(diag.select_routes(runtime, camera), (None, None))

    def test_malformed_and_nonmatching_http(self):
        self.assertEqual(diag.parse_http(b"not HTTP"), (None, None))
        self.assertEqual(
            diag.parse_http(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nfoo"),
            (200, None),
        )


class ReadTests(unittest.IsolatedAsyncioTestCase):
    async def answer(self, response, command="value_temperature", proxy=False):
        async def handle(reader, writer):
            try:
                request = await reader.readuntil(b"\r\n\r\n")
                self.assertIn(f"command={command}".encode(), request)
                self.assertNotIn(b"&value=", request)
                writer.write(response)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            return await diag.read_http("127.0.0.1", port, command, proxy=proxy)

    async def test_valid_getter(self):
        result = await self.answer(b"HTTP/1.1 200 OK\r\n\r\nvalue_temperature: 21.5")
        self.assertEqual(result["status"], "readable")
        self.assertEqual(result["value"], 21.5)
        self.assertEqual(result["connection"], "tcp_connected")

    async def test_proxy_connect_is_not_remote_evidence(self):
        result = await self.answer(b"", proxy=True)
        self.assertEqual(result["connection"], "proxy_connected")
        self.assertEqual(result["status"], "invalid_http")
        self.assertNotIn("value", result)

    async def test_html_and_redirect_are_not_readable(self):
        for response in (
            b"HTTP/1.1 200 OK\r\n\r\n<html>private-token</html>",
            b"HTTP/1.1 302 Found\r\nLocation: http://private-host/\r\n\r\n",
        ):
            result = await self.answer(response)
            self.assertNotEqual(result["status"], "readable")
            self.assertNotIn("private", json.dumps(result))

    async def test_setter_refused_before_connect(self):
        with patch.object(diag.asyncio, "open_connection", AsyncMock()) as connect:
            with self.assertRaises(ValueError):
                await diag.read_http("127.0.0.1", 80, "set_brightness")
            connect.assert_not_called()

    async def test_8080_variant_and_privacy(self):
        for firmware, profile in (
            ("15.60.36", "hubble_partner"),
            ("3.60.64", "hubble"),
        ):
            runtime, camera = fixture(firmware, profile)

            async def read(host, port, command, *, proxy):
                if port == 80:
                    return {
                        "connection": "not_established",
                        "status": "connection_refused",
                    }
                return {
                    "connection": "proxy_connected" if proxy else "tcp_connected",
                    "status": "readable",
                    "value": 1,
                }

            with (
                patch.object(diag, "read_http", side_effect=read) as getter,
                patch.object(diag, "async_probe_rtsp", AsyncMock()),
            ):
                report = await diag.DiagnosticStore().run(
                    runtime, camera, AsyncMock(return_value=True)
                )
            self.assertEqual(report["http"]["lan:80"]["status"], "connection_refused")
            self.assertEqual(report["http"]["lan:8080"]["status"], "completed")
            self.assertEqual(
                report["http"]["orbweb:8080"]["temperature"]["status"], "readable"
            )
            self.assertEqual(report["cloud_profile"], profile)
            self.assertEqual(report["firmware"], firmware)
            self.assertEqual(report["outcome"], "complete")
            self.assertLessEqual(report["operation_count"], 34)
            self.assertTrue(
                all(
                    c.args[2] in {g[1] for g in diag.GETTERS}
                    for c in getter.call_args_list
                )
            )
            for secret in (REG, MAC, HOST, "private", "127.0.0.1"):
                self.assertNotIn(secret, json.dumps(report))

    async def test_unverified_lan_never_contacted(self):
        runtime, camera = fixture()
        runtime.orbweb_mappings = None
        with (
            patch.object(diag, "read_http", AsyncMock()) as getter,
            patch.object(diag, "async_probe_rtsp", AsyncMock()) as rtsp,
        ):
            result = await diag.DiagnosticStore().run(
                runtime, camera, AsyncMock(return_value=False)
            )
        getter.assert_not_called()
        rtsp.assert_not_called()
        self.assertEqual(result["http"]["lan:8080"]["status"], "no_verified_lan_route")

    async def test_cooldown_and_cancel(self):
        runtime, camera = fixture()
        store = diag.DiagnosticStore()
        entered = asyncio.Event()

        async def run(*args):
            entered.set()
            await asyncio.Future()

        with patch.object(diag, "run_diagnostic", side_effect=run):
            task = asyncio.create_task(store.run(runtime, camera, AsyncMock()))
            await entered.wait()
            with self.assertRaises(RuntimeError):
                await store.run(runtime, camera, AsyncMock())
            await store.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertIsNone(store.task)
            with self.assertRaises(RuntimeError):
                await store.run(runtime, camera, AsyncMock())


if __name__ == "__main__":
    unittest.main()

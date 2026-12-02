"""Exercise the issue #6 discovery boundary with synthetic identities and replies."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PACKAGE = "hubble_probe_tests"
package = types.ModuleType(PACKAGE)
package.__path__ = [
    str(Path(__file__).parents[1] / "custom_components/hubble_connected")
]
sys.modules[PACKAGE] = package
probe = importlib.import_module(f"{PACKAGE}.capability_probe")
cloud = importlib.import_module(f"{PACKAGE}.cloud")
local = importlib.import_module(f"{PACKAGE}.local")
pool = importlib.import_module(f"{PACKAGE}.orbweb.pool")
registry = importlib.import_module(f"{PACKAGE}.probe_registry")

CAMERA = "AA7101-synthetic-device"
TOKEN = "synthetic-account-token"
PRIVATE = "reviewer@example.invalid"
PASSWORD = "private-camera-password"
ADDRESS = "192.0.2.39"
LINK = f"https://api.hubble.in/v6/devices/{CAMERA}/capabilities.json?secret={TOKEN}"
RECORD = {
    "registration_id": CAMERA,
    "name": PRIVATE,
    "mac_address": "02:00:00:00:00:27",
    "device_model_id": 15101,
    "firmware_version": "03.60.32",
    "status": "online",
    "orbweb": {"sid": "synthetic-sid", "password": PASSWORD},
    "device_settings": [
        {"key": "brightness", "value": "4", "min": 1, "max": 8},
        {"key": "pan", "value": None},
        {"key": "zoom", "value": False},
        {"key": PRIVATE, "value": TOKEN},
    ],
    "device_status": {
        "environment": {"temperature": None},
        "device": {"network_strength": None, "remote_ip": ADDRESS},
    },
    "device_capabilities": {"microphone": {"modes": ["on", PRIVATE]}},
    "links": {"href": LINK},
    PRIVATE: {TOKEN: [{"other": PRIVATE}]},
}


class Reply:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status
        self.content_type = "application/json"
        self.content = self

    async def iter_chunked(self, size):
        body = json.dumps(self.payload).encode()
        for start in range(0, len(body), 7):
            yield body[start : start + 7]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class HTTP:
    def __init__(self):
        self.calls = []
        self.last_job = None
        self.overrides = {}

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if url in self.overrides:
            return self.overrides[url]
        if url.endswith("own.json"):
            return Reply({"data": []})
        if url.endswith("subscriptions"):
            return Reply({"data": {"devices": [{"registration_id": CAMERA}]}})
        if "/v1/jobs/" in url:
            values = {
                "VALUE_TEMPERATURE": 21.5,
                "GET_WIFI_STRENGTH": 88,
                "GET_VIDEO_BITRATE": 600,
            }
            message = f"{self.last_job}: {values[self.last_job]}"
            return Reply(
                {
                    "data": {
                        "status": 200,
                        "output": {"DeviceResponseMessage": message},
                    }
                }
            )
        return Reply({"data": RECORD})

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        self.last_job = kwargs["json"]["command"]
        return Reply(
            {"responsePojo": {"status": 202}, "id": "synthetic-job-token"}, 202
        )


def target():
    http = HTTP()

    async def read(name, reserve):
        reserve()
        if name == "value_temperature":
            return local.CommandReply(200, "text/plain", "21.5")
        if name == "get_wifi_strength":
            return local.CommandReply(200, "text/plain", "get_wifi_strength: 91")
        if name == "get_brightness":
            return local.CommandReply(200, "text/plain", "get_brightness: 2")
        return local.CommandReply(204, "text/plain", "")

    t = probe.Target(
        cloud.parse_camera({"data": RECORD}),
        "hubble",
        "orbweb_lan",
        cloud.HubbleCloudClient(http, job_poll_interval=0),
        cloud.HubbleCloudSession(TOKEN),
        read,
        read,
    )
    return t, http


class CapabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.target, self.http = target()
        self.store = probe.ProbeStore()
        self.locks = set()
        self.enterContext(patch.object(probe, "SPACING", 0))

    async def run_probe(self, *routes):
        return await self.store.discover(
            self.target, "0.1.2-beta.2", routes or registry.TRANSPORTS, self.locks
        )

    async def test_7101_full_report_privacy_and_read_only_wire(self):
        with self.assertLogs(probe._LOGGER, level="DEBUG") as logs:
            report = await self.run_probe()
        text = json.dumps(report, allow_nan=False) + " ".join(logs.output)
        for secret in (
            CAMERA,
            TOKEN,
            PRIVATE,
            PASSWORD,
            ADDRESS,
            "synthetic-sid",
            "synthetic-job-token",
            LINK,
            "02:00:00:00:00:27",
        ):
            self.assertNotIn(secret, text)
        self.assertTrue(report["device_alias"].startswith("CAM-"))
        self.assertEqual(report["firmware"], "03.60.32")
        self.assertIn("pan", report["conclusions"]["advertised"])
        self.assertIn("microphone", report["conclusions"]["advertised"])
        self.assertNotIn("pan", report["conclusions"]["confirmed_readable"])
        self.assertEqual(report["conclusions"]["confirmed_writable"], [])
        self.assertIn("/v6/devices/{opaque}/capabilities.json", text)
        self.assertTrue(report["unknown_fields"])
        temp = [v for v in report["capabilities"] if v["capability"] == "temperature"]
        self.assertTrue(
            any(v.get("presence") == "null" and v["status"] == "no_data" for v in temp)
        )
        self.assertEqual(
            {v["transport"] for v in temp if v["status"] == "confirmed_readable"},
            {"orbweb_lan_http", "cloud_jobs", "lan_http"},
        )
        self.assertTrue(
            any(v["agreement"] == "different_values" for v in report["comparisons"])
        )
        self.assertLessEqual(report["request_count"], 32)
        self.assertEqual(
            [
                args["json"]["command"]
                for verb, _, args in self.http.calls
                if verb == "POST"
            ],
            ["VALUE_TEMPERATURE", "GET_WIFI_STRENGTH", "GET_VIDEO_BITRATE"],
        )
        self.assertTrue(all(not kw["allow_redirects"] for _, _, kw in self.http.calls))
        self.assertEqual(
            report["request_count"],
            sum(len(o["requests"]) for o in report["observations"]),
        )
        self.assertIs(self.store.reports[report["device_alias"]], report)
        self.assertFalse(
            any("set_" in v.get("command", "").lower() for v in report["observations"])
        )

    async def test_empty_partial_and_explicit_rejection(self):
        for reply, expected in (
            (local.CommandReply(200, "text/plain", ""), "no_data"),
            (local.CommandReply(200, "text/html", "login"), "invalid_response"),
            (local.CommandReply(200, "text/plain", "unknown command"), "unsupported"),
            (
                local.CommandReply(200, "text/plain", "value_temperature: 180"),
                "invalid_response",
            ),
            (local.CommandReply(404, "text/plain", ""), "endpoint_responding"),
            (local.CommandReply(403, "text/plain", ""), "permission_error"),
        ):
            with self.subTest(expected=expected):

                async def read(name, reserve):
                    reserve()
                    return reply

                self.target.local_read = read
                report = await self.run_probe("lan_http")
                first = next(
                    v for v in report["observations"] if v["transport"] == "lan_http"
                )
                self.assertEqual(first["status"], expected)

    async def test_cloud_permission_and_authentication(self):
        for code, status in (
            (401, "authentication_error"),
            (403, "permission_error"),
            (429, "rate_limited"),
        ):
            self.http.overrides[cloud.API_BASE_URL + cloud.CAMERAS_PATH] = Reply(
                {"data": []}, code
            )
            report = await self.run_probe("cloud_inventory")
            first = report["observations"][0]
            self.assertEqual(first["status"], status)
            self.assertEqual(first["requests"][0]["http_status"], code)

    async def test_wrong_identity_and_other_account_records(self):
        self.http.overrides[cloud.API_BASE_URL + cloud.CAMERAS_PATH] = Reply(
            {
                "data": [
                    {
                        **RECORD,
                        "registration_id": "other-camera",
                        "device_model_id": 99999,
                    }
                ]
            }
        )
        self.http.overrides[cloud.API_BASE_URL + f"/v6/devices/{CAMERA}.json"] = Reply(
            {
                "data": {
                    **RECORD,
                    "registration_id": "other-camera",
                    "device_model_id": 99999,
                }
            }
        )
        report = await self.run_probe("cloud_inventory")
        self.assertNotIn("99999", json.dumps(report))
        self.assertEqual(report["observations"][2]["status"], "invalid_response")

    async def test_read_failures(self):
        for error, status in (
            (OSError(PRIVATE), "transport_error"),
            (TimeoutError(PRIVATE), "timeout"),
            (local.HubbleLocalProtocolError(PRIVATE), "protocol_error"),
            (probe.OrbwebMediaBusy(), "not_tested"),
        ):

            async def read(name, reserve):
                if not isinstance(error, probe.OrbwebMediaBusy):
                    reserve()
                raise error

            self.target.orbweb_read = read
            report = await self.run_probe("orbweb_lan_http")
            rows = [
                v for v in report["observations"] if v["transport"] == "orbweb_lan_http"
            ]
            self.assertEqual(rows[0]["status"], status)
            self.assertNotIn(PRIVATE, json.dumps(rows))

    async def test_concurrent_cancel_and_retry(self):
        entered = asyncio.Event()

        async def read(cmd, reserve):
            reserve()
            entered.set()
            await asyncio.Future()

        self.target.local_read = read
        first = asyncio.create_task(self.run_probe("lan_http"))
        await entered.wait()
        other = probe.ProbeStore()
        with self.assertRaises(probe.ProbeBusy):
            await other.discover(self.target, "1", ["lan_http"], self.locks)
        await self.store.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        partial = next(iter(self.store.reports.values()))
        self.assertEqual(partial["outcome"], "cancelled")
        self.assertFalse(self.locks)
        retry = await self.run_probe("cloud_inventory")
        self.assertEqual(partial["device_alias"], retry["device_alias"])
        self.assertNotEqual(partial["session"], retry["session"])

    async def test_budget_counts_each_job_request_and_global_timeout(self):
        with patch.object(probe, "MAX_REQUESTS", 1):
            report = await self.run_probe("cloud_jobs")
        self.assertEqual(report["request_count"], 1)
        self.assertEqual(len(self.http.calls), 1)
        self.assertEqual(report["outcome"], "partial")
        with patch.object(probe, "MAX_SECONDS", 0):
            report = await self.run_probe("lan_http")
        self.assertEqual(report["outcome"], "timeout")

    async def test_video_has_priority_during_mapping_read(self):
        mappings = pool.OrbwebLanMappingPool(None, {"alias": "target"})
        mapping = SimpleNamespace(
            host="127.0.0.1", local_port=lambda _: 1, async_close=AsyncMock()
        )
        mappings.async_get_mapping = AsyncMock(return_value=mapping)
        mappings._stable_ports[("alias", 6667)] = SimpleNamespace(in_use=True)
        read = AsyncMock()
        with self.assertRaises(pool.OrbwebMediaBusy):
            await mappings.async_probe_command("alias", read)
        read.assert_not_awaited()
        mappings._stable_ports[("alias", 6667)].in_use = False
        waiting = asyncio.Event()

        async def read_mapping(mapping):
            waiting.set()
            await asyncio.Future()

        pending = asyncio.create_task(
            mappings.async_probe_command("alias", read_mapping)
        )
        await waiting.wait()
        with patch.object(
            asyncio, "open_connection", new=AsyncMock(return_value=("reader", "writer"))
        ):
            self.assertEqual(
                await mappings._async_connect_upstream("alias", 6667),
                ("reader", "writer"),
            )
        with self.assertRaises(pool.OrbwebMediaBusy):
            await pending
        mapping.async_close.assert_not_awaited()
        self.assertFalse(mappings._probe_tasks)

    async def test_fragmented_reply(self):
        reader = asyncio.StreamReader()

        async def feed():
            for part in (b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n", b"\r\n2", b"1.5"):
                reader.feed_data(part)
                await asyncio.sleep(0)
            reader.feed_eof()

        writer = SimpleNamespace(
            write=lambda _: None,
            drain=AsyncMock(),
            close=lambda: None,
            wait_closed=AsyncMock(),
        )
        task = asyncio.create_task(feed())
        with patch.object(
            asyncio, "open_connection", new=AsyncMock(return_value=(reader, writer))
        ):
            reply = await local.async_command_reply(
                "example.invalid", 80, "camera", "value_temperature"
            )
        await task
        self.assertEqual(reply.body, "21.5")

    async def test_current_account_membership_overrides_setup_cache(self):
        self.http.overrides[cloud.API_BASE_URL + cloud.SUBSCRIPTIONS_PATH] = Reply(
            {"data": {"devices": []}}
        )
        report = await self.run_probe()
        self.assertEqual(len(self.http.calls), 2)
        self.assertEqual(report["request_count"], 2)
        detail = next(
            o for o in report["observations"] if o["endpoint"] == probe.DETAIL
        )
        self.assertEqual(detail["reason"], "account_membership_changed")
        self.assertTrue(
            any(x.get("source") == "setup_cache" for x in report["capabilities"])
        )

    async def test_getter_value_validation_and_content_length_without_close(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b"HTTP/1.0 200 OK\r\nContent-Length: 3\r\n\r\n123")
        reply = await asyncio.wait_for(local._async_read_command_reply(reader), 0.1)
        self.assertEqual(reply.body, "123")
        reader = asyncio.StreamReader()
        reader.feed_data(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\n123")
        reader.feed_eof()
        with self.assertRaises(local.HubbleLocalProtocolError):
            await local._async_read_command_reply(reader)

    async def test_nested_field_names_and_reference_urls(self):
        schema = probe.Schema()
        record = {
            "ambient_light_level": 25,
            "links": {"href": f"https://{PRIVATE}/private/{TOKEN}"},
            "device_settings": [{"key": "pan", "value": "25"}],
            "device_status": {"environment": {"humidity": 57.3, "sound_level": 48}},
        }
        result = schema.inventory(record)
        flat = json.dumps(result)
        self.assertIn("ambient_light_level", flat)
        self.assertNotIn(PRIVATE, flat)
        self.assertNotIn(TOKEN, flat)
        self.assertEqual(result["settings"][0]["value"], 25)
        self.assertTrue(
            any(
                x["capability"] == "humidity" and x["value"] == 57.3
                for x in result["readings"]
            )
        )

    async def test_video_bytes_continue_after_probe_yields_to_real_loopback_viewer(
        self,
    ):
        """Use a loopback echo server to stand in for an RTSP viewer."""

        async def echo(reader, writer):
            try:
                while data := await reader.read(128):
                    writer.write(data)
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        upstream = await asyncio.start_server(echo, "127.0.0.1", 0)
        upstream_port = upstream.sockets[0].getsockname()[1]
        mappings = pool.OrbwebLanMappingPool(None, {"alias": "target"})
        mapping = SimpleNamespace(
            host="127.0.0.1",
            local_port=lambda _: upstream_port,
            async_close=AsyncMock(),
        )
        mappings.async_get_mapping = AsyncMock(return_value=mapping)
        entered = asyncio.Event()

        async def read(mapping):
            entered.set()
            await asyncio.Future()

        async with upstream:
            try:
                stable = await mappings.async_get_stable_mapping("alias", 6667)
                pending = asyncio.create_task(
                    mappings.async_probe_command("alias", read)
                )
                await asyncio.wait_for(entered.wait(), 2)
                reader, writer = await asyncio.open_connection(stable.host, stable.port)
                try:
                    with self.assertRaises(pool.OrbwebMediaBusy):
                        await asyncio.wait_for(pending, 2)
                    for chunk in (b"frame-one", b"frame-two"):
                        with self.assertRaises(pool.OrbwebMediaBusy):
                            await mappings.async_probe_command("alias", read)
                        writer.write(chunk)
                        await writer.drain()
                        self.assertEqual(
                            await asyncio.wait_for(reader.readexactly(len(chunk)), 2),
                            chunk,
                        )
                    mapping.async_close.assert_not_awaited()
                finally:
                    writer.close()
                    await writer.wait_closed()
            finally:
                await mappings.async_close()

    async def test_accepted_cloud_job_can_return_no_data_or_stay_pending(self):
        url = cloud.API_BASE_URL + "/v1/jobs/synthetic-job-token"
        for payload, expected in (
            ({"status": 200, "output": {"DeviceResponseMessage": ""}}, "no_data"),
            ({"status": 202}, "timeout"),
            ({"status": 403}, "permission_error"),
        ):
            with self.subTest(expected=expected):
                self.http.overrides[url] = Reply({"data": payload})
                with patch.object(cloud, "JOB_POLL_ATTEMPTS", 2):
                    report = await self.run_probe("cloud_jobs")
                row = next(
                    o for o in report["observations"] if o["transport"] == "cloud_jobs"
                )
                self.assertEqual(row["status"], expected)

    async def test_unexpected_json_getter_records_only_its_schema(self):
        async def read(command, reserve):
            reserve()
            return local.CommandReply(
                200, "application/json", json.dumps({PRIVATE: {"value": TOKEN}})
            )

        self.target.local_read = read
        report = await self.run_probe("lan_http")
        row = next(v for v in report["observations"] if v["transport"] == "lan_http")
        req = row["requests"][0]
        self.assertEqual(row["status"], "invalid_response")
        self.assertEqual(req["body_shape"], "object")
        self.assertTrue(any(v["path"].endswith(".value") for v in req["schema"]))
        self.assertNotIn(PRIVATE, json.dumps(report))
        self.assertNotIn(TOKEN, json.dumps(report))

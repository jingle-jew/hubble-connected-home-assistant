"""Load the 7101 integration in HA with synthetic cloud jobs and mapped sockets."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from test_cloud import FakeResponse

REGISTRATION_ID = "AA7101-synthetic-camera"
CAMERA_NAME = "Fixture camera"
SID = "fixture-orbweb-sid"
PASSWORD = "fixture-orbweb-password"
TOKEN = "fixture-private-api-token"
ADDRESS = "192.168.0.231"
TEMPERATURE = "VALUE_TEMPERATURE"
BITRATE = "GET_VIDEO_BITRATE"


class SyntheticCloud:
    """Exercise the production inventory, authentication and job protocol parsers."""

    def __init__(self):
        self.record = {
            "registration_id": REGISTRATION_ID,
            "name": CAMERA_NAME,
            "device_model_id": 15101,
            "firmware_version": "03.60.32",
            "orbweb": {"sid": SID, "password": PASSWORD},
            "snaps_url": "https://example.invalid/private-snapshot",
            "device_status": {"environment": {"temperature": 99}},
        }
        self.profile = "hubble"
        self.extra_records = []
        self.published = []
        self.published_targets = []
        self.jobs = {}
        self.polls = []
        self.results = {
            TEMPERATURE: ("200", "value_temperature: 20.0"),
            BITRATE: ("200", "get_video_bitrate: 300"),
        }

    def post(self, url, **kwargs):
        if url.endswith("/authentication_token.json"):
            if kwargs["headers"]["X-Auth-Tenant"] != self.profile:
                return FakeResponse(401, None)
            return FakeResponse(200, {"data": {"authentication_token": TOKEN}})
        targets = [
            record["registration_id"]
            for record in [self.record, *self.extra_records]
            if url.endswith(f"/{record['registration_id']}/publish_command.json")
        ]
        assert len(targets) == 1
        assert kwargs["params"] == {"api_key": TOKEN}
        assert kwargs["json"]["attributes"] is None
        command = kwargs["json"]["command"]
        self.published.append(command)
        self.published_targets.append(targets[0])
        job_id = f"fixture-job-{len(self.published)}"
        self.jobs[job_id] = command
        return FakeResponse(202, {"id": job_id, "responsePojo": {"status": 202}})

    def get(self, url, **kwargs):
        path = urlsplit(url).path
        if path == "/v6/devices/own.json":
            return FakeResponse(200, {"data": []})
        if path == "/v2/devices/subscriptions":
            return FakeResponse(
                200, {"data": {"devices": [self.record, *self.extra_records]}}
            )
        for record in [self.record, *self.extra_records]:
            if path == f"/v6/devices/{record['registration_id']}.json":
                return FakeResponse(200, {"data": record})
        assert path.startswith("/v1/jobs/")
        assert kwargs["params"] == {"api_key": TOKEN}
        job = path.rsplit("/", 1)[1]
        command = self.jobs[job]
        if job not in self.polls:
            self.polls.append(job)
            return FakeResponse(202, {"data": {"status": "202"}})
        status, value = self.results[command]
        return FakeResponse(
            200,
            {"data": {"status": status, "output": {"DeviceResponseMessage": value}}},
        )


class SyntheticMapping:
    """Provide loopback sockets in place of the hardware's authenticated tunnel."""

    host = "127.0.0.1"
    is_closed = False
    terminal_error = None

    def __init__(self):
        self.commands = []
        self.writes = []
        self.write_behavior = "apply"
        self.block_after_first_write = False
        self.write_applied = asyncio.Event()
        self.ports_requested = []
        self.replies = {
            "get_brightness": (200, "get_brightness: 5"),
            "get_night_vision": (200, "get_night_vision: 0"),
            "value_flipup": (200, "value_flipup: 0"),
        }
        self.command_started = asyncio.Event()
        self.command_closed = asyncio.Event()
        self.block_command = False
        self.media_closed = asyncio.Event()

    async def async_start(self):
        self.http = await asyncio.start_server(self._reply, self.host, 0)
        self.media = await asyncio.start_server(self._stream, self.host, 0)

    def local_port(self, remote_port):
        self.ports_requested.append(remote_port)
        assert remote_port in {80, 6667}
        server = self.http if remote_port == 80 else self.media
        return server.sockets[0].getsockname()[1]

    async def _reply(self, reader, writer):
        try:
            request = (await reader.readuntil(b"\r\n\r\n")).decode()
            target = request.split(" ")[1]
            prefix = "/?action=command&command="
            assert target.startswith(prefix)
            query = parse_qs(urlsplit(target).query)
            getter = query["command"][0]
            self.commands.append(getter)
            self.command_started.set()
            if self.block_command:
                await reader.read()
                return
            if getter.startswith("set_"):
                requested = int(query["value"][0])
                self.writes.append((getter, requested))
                read_command = {
                    "set_brightness": "get_brightness",
                    "set_night_vision": "get_night_vision",
                    "set_flipup": "value_flipup",
                }[getter]
                if self.write_behavior == "apply" or (
                    self.write_behavior == "fail_restore" and len(self.writes) == 1
                ):
                    self.replies[read_command] = (200, f"{read_command}: {requested}")
                if self.block_after_first_write and len(self.writes) == 1:
                    self.write_applied.set()
                    await reader.read()
                    return
                status, value = 200, f"{getter}: 0"
            else:
                status, value = self.replies[getter]
            writer.write(f"HTTP/1.1 {status} Response\r\n\r\n{value}".encode())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            self.command_closed.set()

    async def _stream(self, reader, writer):
        try:
            while data := await reader.readline():
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            self.media_closed.set()

    async def async_close(self):
        self.is_closed = True
        self.http.close()
        self.media.close()
        await self.http.wait_closed()
        await self.media.wait_closed()


@unittest.skipUnless(
    importlib.util.find_spec("homeassistant"), "Home Assistant runtime not installed"
)
class Test7101HomeAssistant(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from homeassistant import bootstrap, loader
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import entity_registry

        from custom_components import hubble_connected
        from custom_components.hubble_connected import discovery, readings_7101
        from custom_components.hubble_connected.cloud import HubbleCloudClient
        from custom_components.hubble_connected.orbweb.pool import OrbwebLanMappingPool

        self.integration = hubble_connected
        self.readings = readings_7101
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.directory / "custom_components").symlink_to(
            Path(__file__).resolve().parents[1] / "custom_components",
            target_is_directory=True,
        )
        self.hass = HomeAssistant(str(self.directory))
        self.addAsyncCleanup(self.hass.async_stop, force=True)
        self.hass.config.skip_pip = True
        loader.async_setup(self.hass)
        self.assertIs(await bootstrap.async_from_config_dict({}, self.hass), self.hass)
        self.registry = entity_registry.async_get(self.hass)

        self.clock = 1000.0
        self.enterContext(patch.object(readings_7101, "monotonic", lambda: self.clock))
        self.cloud = SyntheticCloud()
        self.mapping = SyntheticMapping()
        await self.mapping.async_start()
        self.addAsyncCleanup(self.mapping.async_close)
        self.open_mapping = AsyncMock(return_value=self.mapping)
        self.direct = self.enterContext(
            patch.object(
                self.integration,
                "async_probe_rtsp_candidates",
                AsyncMock(return_value=()),
            )
        )

        self.enterContext(
            patch.object(
                self.integration,
                "HubbleCloudClient",
                side_effect=lambda _: HubbleCloudClient(
                    self.cloud, job_poll_interval=0
                ),
            )
        )
        self.enterContext(
            patch.object(
                self.integration,
                "OrbwebLanMappingPool",
                side_effect=lambda *args, **kwargs: OrbwebLanMappingPool(
                    *args,
                    **kwargs,
                    rendezvous_client=SimpleNamespace(
                        async_get_servers=AsyncMock(
                            return_value=SimpleNamespace(tat_server="fixture.invalid")
                        )
                    ),
                    source_address_resolver=AsyncMock(return_value=ADDRESS),
                    mapping_opener=self.open_mapping,
                ),
            )
        )
        arp = self.directory / "arp"
        arp.write_text("", encoding="utf-8")
        self.enterContext(patch.object(discovery, "ARP_PATH", arp))

    async def setup_camera(self, *, manual=False, host=None, legacy_temperature=False):
        from homeassistant.config_entries import (
            ConfigEntry,
            ConfigEntryDisabler,
            ConfigEntryState,
        )

        self.entry = ConfigEntry(
            data={
                "cloud_login": "fixture@example.invalid",
                "cloud_password": "fixture-cloud-password",
                "cloud_camera_ids": REGISTRATION_ID if manual else "",
                "cloud_camera_hosts": {REGISTRATION_ID: host} if host else {},
            },
            disabled_by=ConfigEntryDisabler.USER if legacy_temperature else None,
            discovery_keys=MappingProxyType({}),
            domain=self.integration.DOMAIN,
            minor_version=1,
            options={},
            source="user",
            subentries_data=(),
            title="Fixture account",
            unique_id=None,
            version=2,
        )
        await self.hass.config_entries.async_add(self.entry)
        if legacy_temperature:
            self.old_temperature = self.registry.async_get_or_create(
                "sensor",
                self.integration.DOMAIN,
                f"{host}:temperature",
                config_entry=self.entry,
                suggested_object_id="existing_temperature",
            )
            self.assertTrue(
                await self.hass.config_entries.async_set_disabled_by(
                    self.entry.entry_id, None
                )
            )
        self.assertEqual(self.entry.state, ConfigEntryState.LOADED)
        self.addAsyncCleanup(self.unload)
        self.coordinator = self.entry.runtime_data.readings_7101
        await self.hass.async_block_till_done()

    async def unload(self):
        from homeassistant.config_entries import ConfigEntryState

        if self.entry.state == ConfigEntryState.LOADED:
            self.assertTrue(
                await self.hass.config_entries.async_unload(self.entry.entry_id)
            )

    def sensor_state(self, field):
        entity_id = self.registry.async_get_entity_id(
            "sensor", self.integration.DOMAIN, f"cloud:{REGISTRATION_ID}:{field}"
        )
        self.assertIsNotNone(entity_id)
        return self.hass.states.get(entity_id)

    async def refresh(self, advance=15):
        self.clock += advance
        await self.coordinator.async_refresh()

    async def read_all(self):
        for _ in range(5):
            await self.refresh()

    async def validate_camera(self, device_id=None, **options):
        if device_id is None:
            camera_id = self.hass.states.async_all("camera")[0].entity_id
            device_id = self.registry.async_get(camera_id).device_id
        return await self.hass.services.async_call(
            self.integration.DOMAIN,
            "validate_camera",
            {"device_id": device_id, **options},
            blocking=True,
            return_response=True,
        )

    async def test_manual_validation_default_is_read_only_and_updates_ha(self):
        from custom_components.hubble_connected.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        await self.setup_camera()
        self.assertEqual(self.mapping.commands, [])
        self.assertEqual(self.cloud.published, [])
        before = {entry.entity_id for entry in self.registry.entities.values()}
        report = await self.validate_camera()
        self.assertEqual(report["build"], "7101-validation-01")
        self.assertEqual(len(report["readings"]), 5)
        for item in report["readings"].values():
            self.assertEqual(item["read"], "fresh")
            self.assertEqual(item["entity"], "matches")
        for item in report["writes"].values():
            self.assertEqual(item["reason"], "not_authorized")
        self.assertEqual(self.mapping.writes, [])
        self.assertEqual(self.cloud.published, [TEMPERATURE, BITRATE])
        self.assertEqual(
            before, {entry.entity_id for entry in self.registry.entities.values()}
        )
        diagnostics = await async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertEqual(diagnostics["validation_7101"], report)
        for secret in (
            REGISTRATION_ID,
            CAMERA_NAME,
            SID,
            PASSWORD,
            TOKEN,
            ADDRESS,
            "https://",
        ):
            self.assertNotIn(secret, json.dumps(report))

    async def test_manual_validation_reports_cache_and_failed_reads(self):
        await self.setup_camera()
        await self.refresh()
        self.cloud.results[TEMPERATURE] = ("500", "value_temperature: 0")
        self.mapping.replies["get_brightness"] = (200, "")
        report = await self.validate_camera()
        self.assertEqual(report["readings"]["temperature"]["read"], "cached")
        self.assertEqual(report["readings"]["temperature"]["value"], 20.0)
        self.assertEqual(report["readings"]["brightness"]["read"], "failed")
        self.assertEqual(report["readings"]["brightness"]["entity"], "unavailable")
        self.assertEqual(self.mapping.writes, [])

    async def test_manual_validation_requires_both_write_flags(self):
        await self.setup_camera()
        report = await self.validate_camera(allow_writes=True)
        for item in report["writes"].values():
            self.assertEqual(item["reason"], "live_not_confirmed_closed")
        self.assertEqual(self.mapping.writes, [])

    async def test_manual_validation_selects_only_one_7101(self):
        from homeassistant.helpers import device_registry as dr

        from custom_components.hubble_connected.identity import device_identifier

        second_id = "AA7101-second-fixture-camera"
        second_sid = "fixture-second-sid"
        self.cloud.extra_records.append(
            {
                **self.cloud.record,
                "registration_id": second_id,
                "name": "Second fixture camera",
                "orbweb": {"sid": second_sid, "password": "second-fixture-password"},
            }
        )
        second_mapping = SyntheticMapping()
        await second_mapping.async_start()
        self.addAsyncCleanup(second_mapping.async_close)
        self.open_mapping.side_effect = lambda *args, **kwargs: (
            second_mapping if kwargs["target_id"] == second_sid else self.mapping
        )
        await self.setup_camera()
        self.assertEqual(len(self.coordinator.cameras), 2)
        prefix = self.entry.runtime_data.identity.prefix(f"cloud:{second_id}")
        device = next(
            device
            for device in dr.async_entries_for_config_entry(
                dr.async_get(self.hass), self.entry.entry_id
            )
            if (self.integration.DOMAIN, device_identifier(prefix))
            in device.identifiers
        )
        report = await self.validate_camera(
            device.id, allow_writes=True, live_closed=True
        )
        self.assertEqual(self.cloud.published_targets, [second_id, second_id])
        self.assertEqual(self.mapping.commands, [])
        self.assertEqual(len(second_mapping.writes), 6)
        self.assertEqual(report["writes"]["brightness"]["restoration"], "confirmed")

    async def test_manual_validation_reports_absent_or_unavailable_entities(self):
        from homeassistant.helpers.entity_registry import RegistryEntryDisabler

        await self.setup_camera()
        brightness = self.sensor_state("brightness")
        self.registry.async_remove(brightness.entity_id)
        entity = self.sensor_state("image_flip_code")
        self.registry.async_update_entity(
            entity.entity_id, disabled_by=RegistryEntryDisabler.USER
        )
        await self.hass.async_block_till_done()
        report = await self.validate_camera()
        self.assertEqual(report["readings"]["brightness"]["read"], "fresh")
        self.assertEqual(report["readings"]["brightness"]["entity"], "absent")
        self.assertEqual(report["readings"]["image_flip_code"]["read"], "fresh")
        self.assertEqual(report["readings"]["image_flip_code"]["entity"], "unavailable")

    async def test_manual_validation_applies_and_restores_all_three(self):
        await self.setup_camera()
        report = await self.validate_camera(allow_writes=True, live_closed=True)
        self.assertEqual(
            self.mapping.writes,
            [
                ("set_brightness", 6),
                ("set_brightness", 5),
                ("set_night_vision", 1),
                ("set_night_vision", 0),
                ("set_flipup", 1),
                ("set_flipup", 0),
            ],
        )
        for item in report["writes"].values():
            self.assertEqual(item["result"], "applied")
            self.assertEqual(item["restoration"], "confirmed")
        self.assertEqual(self.cloud.published, [TEMPERATURE, BITRATE])

    async def test_manual_validation_ignored_writes_are_not_success(self):
        self.mapping.write_behavior = "ignore"
        await self.setup_camera()
        report = await self.validate_camera(allow_writes=True, live_closed=True)
        for item in report["writes"].values():
            self.assertEqual(item["reason"], "value_unchanged")
            self.assertEqual(item["restoration"], "confirmed")
        self.assertEqual(len(self.mapping.writes), 6)

    async def test_manual_validation_stops_when_restore_fails(self):
        self.mapping.write_behavior = "fail_restore"
        await self.setup_camera()
        report = await self.validate_camera(allow_writes=True, live_closed=True)
        self.assertEqual(report["writes"]["brightness"]["restoration"], "unconfirmed")
        self.assertEqual(report["writes"]["brightness"]["initial"], 5)
        self.assertEqual(
            report["writes"]["night_vision_code"]["reason"],
            "previous_restoration_unconfirmed",
        )
        self.assertEqual(
            report["writes"]["image_flip_code"]["reason"],
            "previous_restoration_unconfirmed",
        )
        self.assertEqual(
            self.mapping.writes, [("set_brightness", 6), ("set_brightness", 5)]
        )

    async def test_manual_validation_live_connection_prevents_writes(self):
        await self.setup_camera()
        pool = self.entry.runtime_data.orbweb_mappings
        key = self.entry.runtime_data.orbweb_streams[0].key
        stable = await pool.async_get_stable_mapping(key)
        reader, writer = await asyncio.open_connection(stable.host, stable.port)
        try:
            writer.write(b"live\n")
            await writer.drain()
            self.assertEqual(await reader.readline(), b"live\n")
            report = await self.validate_camera(allow_writes=True, live_closed=True)
            for item in report["writes"].values():
                self.assertEqual(item["reason"], "initial_media_busy")
            self.assertEqual(self.mapping.writes, [])
            writer.write(b"still live\n")
            await writer.drain()
            self.assertEqual(await reader.readline(), b"still live\n")
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_manual_validation_rejects_unsupported_device(self):
        from homeassistant.exceptions import HomeAssistantError

        self.cloud.record["firmware_version"] = "03.60.33"
        await self.setup_camera()
        with self.assertRaises(HomeAssistantError):
            await self.validate_camera(allow_writes=True, live_closed=True)
        self.assertEqual(self.mapping.writes, [])
        self.assertEqual(self.cloud.published, [])

    async def test_validation_cancellation_restores_and_skips_remaining_writes(self):
        await self.setup_camera()
        client = self.coordinator._orbweb_clients[REGISTRATION_ID]
        original = client.async_write_idle_setting
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(field, value):
            await original(field, value)
            if field == "brightness" and value == 6:
                started.set()
                await release.wait()

        with patch.object(client, "async_write_idle_setting", side_effect=delayed):
            task = asyncio.create_task(
                self.coordinator.async_validate(
                    REGISTRATION_ID, allow_writes=True, live_closed=True
                )
            )
            async with asyncio.timeout(5):
                await started.wait()
                task.cancel()
                await asyncio.sleep(0)
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(
            self.mapping.writes, [("set_brightness", 6), ("set_brightness", 5)]
        )
        report = self.coordinator.validation_report
        self.assertEqual(report["writes"]["brightness"]["restoration"], "confirmed")
        self.assertEqual(
            report["writes"]["night_vision_code"]["reason"], "validation_cancelled"
        )

    async def test_video_preempts_write_and_unconfirmed_restore_stops_test(self):
        self.mapping.block_after_first_write = True
        await self.setup_camera()
        task = asyncio.create_task(
            self.validate_camera(allow_writes=True, live_closed=True)
        )
        async with asyncio.timeout(5):
            await self.mapping.write_applied.wait()
            pool = self.entry.runtime_data.orbweb_mappings
            key = self.entry.runtime_data.orbweb_streams[0].key
            stable = await pool.async_get_stable_mapping(key)
            reader, writer = await asyncio.open_connection(stable.host, stable.port)
            try:
                writer.write(b"live\n")
                await writer.drain()
                self.assertEqual(await reader.readline(), b"live\n")
                report = await task
                self.assertEqual(
                    report["writes"]["brightness"]["restoration"], "unconfirmed"
                )
                self.assertEqual(
                    report["writes"]["brightness"]["restore_setter_reason"],
                    "media_busy",
                )
                self.assertEqual(
                    report["writes"]["night_vision_code"]["reason"],
                    "previous_restoration_unconfirmed",
                )
                self.assertEqual(self.mapping.writes, [("set_brightness", 6)])
                writer.write(b"still live\n")
                await writer.drain()
                self.assertEqual(await reader.readline(), b"still live\n")
            finally:
                writer.close()
                await writer.wait_closed()

    async def test_subscription_loads_exactly_five_read_only_sensors(self):
        from custom_components.hubble_connected.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        await self.setup_camera()
        self.assertEqual(self.cloud.published, [])
        self.assertEqual(self.mapping.ports_requested, [])
        self.assertEqual(self.sensor_state("temperature").state, "unavailable")
        await self.read_all()

        self.assertEqual(self.cloud.published, [TEMPERATURE, BITRATE])
        self.assertEqual(len(self.cloud.polls), 2)
        self.assertEqual(
            self.mapping.commands,
            ["get_brightness", "get_night_vision", "value_flipup"],
        )
        self.assertEqual(self.mapping.ports_requested, [80, 80, 80])
        self.assertEqual(self.open_mapping.await_count, 1)
        self.assertEqual(self.open_mapping.call_args.kwargs["auth_password"], PASSWORD)
        expected = {
            "temperature": ("20.0", "°C", self.readings.CLOUD_SOURCE),
            "video_bitrate": ("300", "kbit/s", self.readings.CLOUD_SOURCE),
            "brightness": ("5", None, self.readings.ORBWEB_SOURCE),
            "night_vision_code": ("0", None, self.readings.ORBWEB_SOURCE),
            "image_flip_code": ("0", None, self.readings.ORBWEB_SOURCE),
        }
        for field, (value, unit, source) in expected.items():
            state = self.sensor_state(field)
            self.assertEqual(state.state, value)
            self.assertEqual(state.attributes.get("unit_of_measurement"), unit)
            self.assertEqual(state.attributes["source"], source)
        self.assertNotIn("state_class", self.sensor_state("video_bitrate").attributes)
        states = self.hass.states.async_all()
        self.assertCountEqual(
            [
                state.domain
                for state in states
                if state.domain
                in {"camera", "sensor", "binary_sensor", "number", "select", "switch"}
            ],
            ["camera", *["sensor"] * 5],
        )
        report = await async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertEqual(report["verified_controls"], {})
        readings = report["experimental_7101_readings"][0]["readings"]
        self.assertEqual(readings["night_vision_code"]["value"], 0)
        self.assertEqual(readings["image_flip_code"]["value"], 0)
        diagnostic_json = json.dumps(report) + (
            self.directory / "hubble_cloud_structure.json"
        ).read_text(encoding="utf-8")
        for value in (
            REGISTRATION_ID,
            CAMERA_NAME,
            SID,
            PASSWORD,
            TOKEN,
            ADDRESS,
            "https://",
        ):
            self.assertNotIn(value, diagnostic_json)

    async def test_bad_results_and_expired_values_are_unavailable_individually(self):
        self.cloud.results[TEMPERATURE] = ("500", "value_temperature: 0")
        self.mapping.replies["get_brightness"] = (200, "")
        self.mapping.replies["get_night_vision"] = (200, "get_night_vision: invalid")
        await self.setup_camera()
        await self.read_all()
        for field in ("temperature", "brightness", "night_vision_code"):
            self.assertEqual(self.sensor_state(field).state, "unavailable")
        self.assertEqual(self.sensor_state("video_bitrate").state, "300")
        self.assertEqual(self.sensor_state("image_flip_code").state, "0")
        self.assertNotEqual(
            self.hass.states.async_all("camera")[0].state, "unavailable"
        )
        await self.refresh(100)
        self.assertEqual(self.cloud.published, [TEMPERATURE, BITRATE])
        self.assertEqual(len(self.mapping.commands), 3)

        self.cloud.results[TEMPERATURE] = ("200", "value_temperature: 0.0")
        await self.refresh(self.readings.VALUE_LIFETIME)
        self.assertEqual(self.sensor_state("temperature").state, "0.0")
        self.assertEqual(self.sensor_state("image_flip_code").state, "unavailable")
        self.assertEqual(self.sensor_state("video_bitrate").state, "unavailable")

    async def test_manual_entry_does_not_duplicate_legacy_entities(self):
        await self.setup_camera(manual=True, host=ADDRESS, legacy_temperature=True)
        await self.refresh()
        self.assertEqual(
            self.hass.states.get(self.old_temperature.entity_id).state, "20.0"
        )
        self.assertEqual(
            self.registry.async_get(self.old_temperature.entity_id).unique_id,
            f"{ADDRESS}:temperature",
        )
        self.assertIsNone(self.entry.runtime_data.local_coordinator)
        self.assertIsNone(self.entry.runtime_data.cloud_coordinator)
        self.assertEqual(len(self.hass.states.async_all("sensor")), 5)
        self.assertFalse(self.hass.states.async_all("number"))
        self.assertFalse(self.hass.states.async_all("select"))
        self.assertFalse(self.hass.states.async_all("switch"))

    async def test_7101_other_firmware_keeps_existing_video_without_new_sensors(self):
        self.cloud.record["firmware_version"] = "03.60.33"
        await self.setup_camera()
        self.assertIsNone(self.coordinator)
        self.assertEqual(len(self.hass.states.async_all("camera")), 1)
        self.assertFalse(self.hass.states.async_all("sensor"))
        self.assertFalse(self.cloud.published)
        self.open_mapping.assert_not_awaited()

    async def test_7101_other_model_id_has_no_experimental_sensors(self):
        self.cloud.record["device_model_id"] = 15102
        await self.setup_camera()
        self.assertIsNone(self.coordinator)
        self.assertFalse(self.hass.states.async_all("sensor"))

    async def test_7101_partner_profile_has_no_experimental_sensors(self):
        self.cloud.profile = "hubble_partner"
        await self.setup_camera()
        self.assertIsNone(self.coordinator)
        self.assertFalse(self.hass.states.async_all("sensor"))

    async def test_existing_3667_cloud_getters_still_load(self):
        self.cloud.record["registration_id"] = "AA3667-synthetic-camera"
        self.cloud.record.pop("orbweb")
        self.cloud.results["GET_WIFI_STRENGTH"] = ("200", "get_wifi_strength: 55")
        await self.setup_camera()
        self.assertIsNone(self.coordinator)
        self.assertEqual(len(self.hass.states.async_all("sensor")), 3)
        self.assertEqual(
            self.cloud.published, [TEMPERATURE, "GET_WIFI_STRENGTH", BITRATE]
        )

    async def test_home_assistant_schedules_reads_after_setup(self):
        with patch.object(self.readings, "REFRESH_INTERVAL", 1):
            await self.setup_camera()
        async with asyncio.timeout(4):
            while self.sensor_state("temperature").state == "unavailable":
                await asyncio.sleep(0.05)
        self.assertEqual(self.sensor_state("temperature").state, "20.0")
        self.assertEqual(self.cloud.published, [TEMPERATURE])

    async def test_direct_video_does_not_gain_an_unconfirmed_http_route(self):
        from custom_components.hubble_connected.rtsp import HubbleRtspEndpoint

        self.direct.return_value = (
            HubbleRtspEndpoint(host=ADDRESS, port=6667, path="/live"),
        )
        await self.setup_camera(manual=True, host=ADDRESS)
        await self.read_all()
        self.assertEqual(self.cloud.published, [TEMPERATURE, BITRATE])
        self.assertEqual(len(self.hass.states.async_all("sensor")), 2)
        self.assertEqual(len(self.hass.states.async_all("camera")), 1)
        self.assertFalse(self.mapping.commands)
        self.open_mapping.assert_not_awaited()

    async def test_live_video_preempts_pending_orbweb_read_and_defers_more_reads(self):
        await self.setup_camera()
        await self.refresh()
        await self.refresh()
        self.mapping.block_command = True
        refresh = asyncio.create_task(self.refresh())
        async with asyncio.timeout(3):
            await self.mapping.command_started.wait()
            # A simultaneous refresh cannot submit another getter.
            second_refresh = asyncio.create_task(self.refresh())
            await asyncio.sleep(0)
            self.assertEqual(self.mapping.commands, ["get_brightness"])
            pool = self.entry.runtime_data.orbweb_mappings
            key = self.entry.runtime_data.orbweb_streams[0].key
            stable = await pool.async_get_stable_mapping(key)
            reader, writer = await asyncio.open_connection(stable.host, stable.port)
            try:
                writer.write(b"live\n")
                await writer.drain()
                self.assertEqual(await reader.readline(), b"live\n")
                await refresh
                await second_refresh
                await self.mapping.command_closed.wait()
                await self.refresh()
                await self.refresh()
                self.assertEqual(self.mapping.commands, ["get_brightness"])
                writer.write(b"still live\n")
                await writer.drain()
                self.assertEqual(await reader.readline(), b"still live\n")
            finally:
                writer.close()
                await writer.wait_closed()
            await self.mapping.media_closed.wait()
        self.assertFalse(self.mapping.is_closed)
        self.open_mapping.assert_awaited_once()

    async def test_config_entry_unload_cancels_inflight_orbweb_read(self):
        await self.setup_camera()
        await self.refresh()
        await self.refresh()
        self.mapping.block_command = True
        refresh = asyncio.create_task(self.refresh())
        async with asyncio.timeout(3):
            await self.mapping.command_started.wait()
            await self.unload()
            await self.mapping.command_closed.wait()
        self.assertTrue(refresh.cancelled())
        self.assertTrue(self.mapping.is_closed)
        await self.refresh(self.readings.MAX_BACKOFF)
        self.assertEqual(self.mapping.commands, ["get_brightness"])

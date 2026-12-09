"""Tests for cloud/LAN camera stream binding selection."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from dataclasses import replace
from pathlib import Path

PACKAGE = "hubble_stream_bindings_test"
package = types.ModuleType(PACKAGE)
package.__path__ = []
sys.modules[PACKAGE] = package


def load(name: str):
    path = (
        Path(__file__).parents[1]
        / "custom_components"
        / "hubble_connected"
        / f"{name}.py"
    )
    spec = importlib.util.spec_from_file_location(f"{PACKAGE}.{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


load("const")
cloud = load("cloud")
local = load("local")
identity = load("identity")
migration = load("migration")
load("discovery")
manual = load("manual_orbweb")
rtsp = load("rtsp")
bindings = load("stream_bindings")


def camera(
    *,
    registration_id: str = "registration-1",
    name: str = "Basement",
    mac_address: str | None = None,
    orbweb_sid: str | None = "orbweb-target",
    orbweb_password: str | None = "orbweb-secret",
):
    return cloud.HubbleCloudCamera(
        cloud_id=42,
        name=name,
        registration_id=registration_id,
        mac_address=mac_address,
        device_model_id=167,
        firmware_version="1.2.3",
        status="online",
        is_available=True,
        time_zone=-4,
        updated_at="2026-08-10T20:00:00Z",
        snapshot_url=None,
        network_strength="90",
        remote_ip=None,
        cloud_temperature=22.0,
        settings={},
        orbweb_sid=orbweb_sid,
        orbweb_password=orbweb_password,
    )


class HubbleStreamBindingTests(unittest.TestCase):
    """Keep Orbweb video independent from optional LAN metadata."""

    def test_4855_identity_review_keeps_verified_video_and_cloud_telemetry(self):
        owned = camera(
            registration_id="AA4855-synthetic", mac_address="02:00:00:00:00:01"
        )
        route = f"cloud:{owned.registration_id}"
        host = "192.0.2.10"
        spec = local.HubbleLocalCameraSpec(
            "Camera",
            host,
            source="cloud_manual",
            cloud_mac=owned.mac_address,
            cloud_registration_id=owned.registration_id,
        )
        rows = (
            migration.RegistryRow("camera.primary", f"{host}:camera", "local"),
            migration.RegistryRow("camera.previous", f"{route}:camera", "cloud"),
            *(
                migration.RegistryRow(f"sensor.{suffix}", f"{route}:{suffix}", "cloud")
                for suffix in ("temperature", "wifi_strength", "video_bitrate")
            ),
        )
        devices = {
            "local": migration.RegistryDevice(
                "local", frozenset({route, "mac:020000000001"})
            ),
            "cloud": migration.RegistryDevice("cloud", frozenset({route})),
        }
        anchors = migration.registry_anchors(rows, devices)
        saved = {}
        for _ in range(2):
            observations = identity.observations_for_cameras((owned,), (spec,), {})
            resolved = identity.resolve(observations, saved, anchors)
            (video,) = bindings.build_orbweb_stream_bindings(
                (owned,), (spec,), {}, {host}, resolved
            )
            self.assertEqual(resolved.blocked, {host})
            self.assertEqual(
                resolved.blocked_reasons, {host: "manual_lan_hardware_unverified"}
            )
            self.assertEqual(resolved.conflicts, 1)
            self.assertFalse(migration.plan_migration(resolved, rows, devices).actions)
            self.assertEqual(video.unique_id, rows[0].unique_id)
            self.assertEqual(video.device_identifier, f"camera:{host}")
            self.assertEqual(video.key, route)
            self.assertIsNone(video.route_host)
            review = migration.review_counts(
                types.SimpleNamespace(
                    identity=resolved,
                    identity_migration=migration.plan_migration(
                        resolved, rows, devices
                    ),
                    direct_rtsp_endpoints={},
                    orbweb_streams=(video,),
                ),
                rows,
            )
            self.assertEqual(review["historical_camera_entries"], 1)
            self.assertEqual(review["proposed_registry_updates"], 0)
            for sensor in rows[2:]:
                self.assertEqual(
                    resolved.entity_id(route, sensor.suffix), sensor.unique_id
                )
            saved = resolved.aliases

        for hardware_key in ("mac:020000000002", "cloud:AA4855-other"):
            with self.subTest(hardware_key=hardware_key):
                conflicted = {
                    **devices,
                    "local": migration.RegistryDevice(
                        "local", devices["local"].keys | {hardware_key}
                    ),
                }
                resolved = identity.resolve(
                    identity.observations_for_cameras((owned,), (spec,), {}),
                    {},
                    migration.registry_anchors(rows, conflicted),
                )
                self.assertEqual(resolved.blocked, {host, route})
                self.assertEqual(
                    bindings.build_orbweb_stream_bindings(
                        (owned,), (spec,), {}, {host}, resolved
                    ),
                    (),
                )

    def test_two_same_name_and_model_cameras_have_distinct_bindings(self) -> None:
        first = camera(registration_id="AA0864-first", orbweb_sid="sid-first")
        second = camera(registration_id="AA0864-second", orbweb_sid="sid-second")

        streams = bindings.build_orbweb_stream_bindings((first, second), (), {}, ())
        self.assertEqual(
            [binding.name for binding in streams], [first.name, first.name]
        )
        self.assertEqual(
            [binding.registration_id for binding in streams],
            [first.registration_id, second.registration_id],
        )
        for attribute in ("key", "target_id", "unique_id", "device_identifier"):
            self.assertEqual(
                len({getattr(binding, attribute) for binding in streams}), 2
            )

    def test_command_collision_cannot_overwrite_video_binding(self) -> None:
        device = camera(registration_id="AA3667-first")
        streams = bindings.build_orbweb_stream_bindings((device,), (), {}, ())
        (command,) = bindings.build_orbweb_command_bindings((device,), ())
        self.assertEqual(
            bindings.reconcile_orbweb_command_bindings(streams, (command,)),
            ((command,), frozenset()),
        )
        for change in (
            {"registration_id": "AA3667-second"},
            {"target_id": "other-target"},
            {"auth_password": "other-secret"},
            {"route_host": "192.0.2.77"},
        ):
            with self.subTest(field=tuple(change)):
                self.assertEqual(
                    bindings.reconcile_orbweb_command_bindings(
                        streams, (replace(command, **change),)
                    ),
                    ((), frozenset({command.key})),
                )

    def test_explicit_video_association_takes_priority_over_shared_mac(self) -> None:
        mac = "02:00:00:00:00:01"
        video = camera(registration_id="AA0864-first", mac_address=mac)
        command = camera(registration_id="AA3667-second", mac_address=mac)
        lan = local.HubbleLocalCameraSpec(
            name=video.name,
            host="192.0.2.10",
            cloud_mac=mac,
            cloud_registration_id=video.registration_id,
        )
        (binding,) = bindings.build_orbweb_command_bindings((command,), (lan,))
        self.assertIsNone(binding.route_host)
        self.assertEqual(binding.key, f"cloud:{command.registration_id}")

    def test_manual_vm85_uses_separate_credentials_without_exposing_them(self) -> None:
        camera = manual.build_manual_orbweb_camera(
            name="Nursery VM85",
            host="192.168.50.20",
            target_id="synthetic-vm85-sid",
            auth_account="vm85-account",
            auth_password="orbweb-secret",
            rtsp_username="rtsp-user",
            rtsp_password=" stream@secret ",
        )
        binding = bindings.build_manual_orbweb_stream_binding(camera)
        endpoint = rtsp.HubbleRtspEndpoint(
            "127.0.0.1",
            31000,
            binding.rtsp_path,
            binding.rtsp_username,
            binding.rtsp_password,
        )
        self.assertEqual(binding.route_host, camera.host)
        self.assertEqual(binding.auth_account, "vm85-account")
        self.assertEqual(binding.auth_password, "orbweb-secret")
        self.assertEqual(binding.rtsp_port, 6667)
        self.assertEqual(
            endpoint.url,
            "rtsp://rtsp-user:%20stream%40secret%20@127.0.0.1:31000/blinkhd",
        )
        self.assertEqual(binding.unique_id, f"{camera.key}:camera")
        for private_value in (
            camera.name,
            camera.host,
            camera.target_id,
            camera.auth_account,
            camera.auth_password,
            camera.rtsp_username,
            camera.rtsp_password,
        ):
            self.assertNotIn(private_value, repr(camera))
            self.assertNotIn(private_value, repr(binding))
            self.assertNotIn(private_value, repr(endpoint))

    def test_manual_vm85_rejects_hosts_outside_private_lan_ranges(self) -> None:
        for host in ("127.0.0.1", "169.254.1.1", "192.0.2.10", "0.0.0.0", "::1"):
            with (
                self.subTest(host=host),
                self.assertRaises(manual.ManualOrbwebConfigError),
            ):
                manual.build_manual_orbweb_camera(
                    name="Nursery VM85",
                    host=host,
                    target_id="synthetic-vm85-sid",
                    auth_account="vm85-account",
                    auth_password="orbweb-secret",
                    rtsp_username="rtsp-user",
                    rtsp_password="rtsp-secret",
                )

    def test_cloud_7101_with_credentials_needs_no_mac_for_orbweb_binding(self) -> None:
        owned = camera(registration_id="AA7101-synthetic-camera", mac_address=None)
        result = bindings.build_orbweb_stream_bindings(
            (owned,),
            (),
            {},
            (),
        )

        self.assertEqual(len(result), 1)
        binding = result[0]
        self.assertEqual(binding.key, f"cloud:{owned.registration_id}")
        self.assertEqual(binding.name, "Basement")
        self.assertIsNone(binding.route_host)
        self.assertEqual(binding.unique_id, f"cloud:{owned.registration_id}:camera")
        self.assertEqual(binding.device_identifier, f"cloud:{owned.registration_id}")
        self.assertNotIn("orbweb-target", repr(binding))
        self.assertNotIn("orbweb-secret", repr(binding))

    def test_mac_matched_local_camera_keeps_existing_identity(self) -> None:
        spec = local.HubbleLocalCameraSpec(
            name="Nursery",
            host="192.168.50.12",
            source="cloud_arp",
            cloud_mac="020000000003",
        )
        result = bindings.build_orbweb_stream_bindings(
            (camera(mac_address="02:00:00:00:00:03"),),
            (spec,),
            {spec.host: None},
            (),
        )

        self.assertEqual(len(result), 1)
        binding = result[0]
        self.assertEqual(binding.key, spec.host)
        self.assertEqual(binding.route_host, spec.host)
        self.assertEqual(binding.unique_id, "cloud:registration-1:camera")
        self.assertEqual(binding.device_identifier, "cloud:registration-1")

    def test_direct_rtsp_camera_does_not_get_duplicate_cloud_binding(self) -> None:
        spec = local.HubbleLocalCameraSpec(
            name="Nursery",
            host="192.168.50.12",
            source="cloud_arp",
            cloud_mac="020000000003",
        )
        result = bindings.build_orbweb_stream_bindings(
            (camera(mac_address="02:00:00:00:00:03"),),
            (spec,),
            {spec.host: "02:00:00:00:00:03"},
            {spec.host},
        )

        self.assertEqual(result, ())

    def test_discovered_camera_without_video_route_is_logged_without_identifiers(
        self,
    ) -> None:
        owned = camera(
            registration_id="AA7101-synthetic-camera",
            name="Private camera name",
            mac_address="02:00:00:00:00:01",
            orbweb_sid="private-orbweb-sid",
            orbweb_password=None,
        )
        with self.assertLogs(bindings.__name__, level="WARNING") as logs:
            result = bindings.build_orbweb_stream_bindings((owned,), (), {}, ())

        self.assertEqual(result, ())
        self.assertIn("found 1 camera(s) with no supported video route", logs.output[0])
        self.assertIn("missing Orbweb credentials", logs.output[0])
        for value in (
            owned.registration_id,
            owned.name,
            owned.mac_address,
            owned.orbweb_sid,
        ):
            self.assertNotIn(value, logs.output[0])

    def test_direct_rtsp_without_orbweb_credentials_does_not_log_missing_video(
        self,
    ) -> None:
        owned = camera(
            mac_address="02:00:00:00:00:01",
            orbweb_sid=None,
            orbweb_password=None,
        )
        for registration_id in (owned.registration_id, None):
            spec = local.HubbleLocalCameraSpec(
                name="Local camera",
                host="192.0.2.12",
                cloud_registration_id=registration_id,
            )
            with (
                self.subTest(match_by_registration_id=registration_id is not None),
                self.assertNoLogs(bindings.__name__, level="WARNING"),
            ):
                self.assertEqual(
                    bindings.build_orbweb_stream_bindings(
                        (owned,), (spec,), {spec.host: owned.mac_address}, {spec.host}
                    ),
                    (),
                )

    def test_linked_3667_shares_identity_and_video_and_command_routes(self) -> None:
        owned = camera(registration_id="XX3667-test-camera", mac_address=None)
        spec = local.HubbleLocalCameraSpec(
            name="Local camera",
            host="192.168.50.12",
            cloud_registration_id=owned.registration_id,
        )
        (video,) = bindings.build_orbweb_stream_bindings((owned,), (spec,), {}, ())
        (commands,) = bindings.build_orbweb_command_bindings((owned,), (spec,))

        self.assertEqual(video.device_identifier, f"cloud:{owned.registration_id}")
        self.assertEqual(video.unique_id, f"cloud:{owned.registration_id}:camera")
        self.assertEqual(video.key, commands.key)
        self.assertEqual(video.route_host, commands.route_host)
        self.assertEqual(commands.route_host, spec.host)
        self.assertEqual(
            bindings.build_orbweb_stream_bindings((owned,), (spec,), {}, {spec.host}),
            (),
        )


if __name__ == "__main__":
    unittest.main()
